# -*- coding: utf-8 -*-
"""
core/process_utils.py
Утилиты безопасного управления процессами, предотвращения зомби-процессов и утечек дескрипторов.

Обеспечивает:
- Гарантированное убийство дерева процессов (Process Tree Kill) на Windows через taskkill /F /T
- Защиту от взаимных блокировок буферов каналов (Pipe Deadlock) при чтении stdout/stderr
- Запуск без мелькания консольных окон (CREATE_NO_WINDOW)
- Поддержку мягкой отмены (threading.Event) и таймаутов
- Автоматическую зачистку всех порожденных дочерних процессов при выходе из Python (atexit)
- Потокобезопасность и совместимость с multiprocessing / asyncio
"""

import os
import sys
import time
import atexit
import signal
import threading
import subprocess
from typing import Optional, List, Dict, Callable


# Множество активных дочерних процессов для гарантированной зачистки при atexit
_active_pids: set = set()
_pids_lock = threading.Lock()


def register_pid(pid: int) -> None:
    """Регистрирует активный PID дочернего процесса."""
    with _pids_lock:
        _active_pids.add(pid)


def unregister_pid(pid: int) -> None:
    """Удаляет завершенный PID из реестра."""
    with _pids_lock:
        _active_pids.discard(pid)


def terminate_process_tree(pid: int, timeout: float = 3.0) -> bool:
    """
    Принудительно и рекурсивно завершает процесс и всех его потомков.
    На Windows использует 'taskkill /F /T /PID <pid>' для исключения зомби-процессов
    (ffmpeg, yt-dlp).
    """
    if not pid or pid <= 0:
        return False

    unregister_pid(pid)

    if sys.platform.startswith("win"):
        try:
            # CREATE_NO_WINDOW = 0x08000000
            flags = 0x08000000
            cmd = ["taskkill", "/F", "/T", "/PID", str(pid)]
            subprocess.run(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
                timeout=timeout,
            )
            return True
        except Exception:
            try:
                os.kill(pid, signal.SIGTERM)
                return True
            except Exception:
                return False
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
            return True
        except Exception:
            try:
                os.kill(pid, signal.SIGKILL)
                return True
            except Exception:
                return False


def _cleanup_all_active_pids() -> None:
    """Хук atexit для зачистки всех незавершенных подпроцессов при аварийном или штатном выходе."""
    with _pids_lock:
        pids = list(_active_pids)
        _active_pids.clear()

    for pid in pids:
        try:
            terminate_process_tree(pid, timeout=1.0)
        except Exception:
            pass


atexit.register(_cleanup_all_active_pids)


class SafeProcessResult:
    """Результат выполнения процесса."""
    def __init__(
        self,
        returncode: int,
        stdout: str,
        stderr: str,
        duration_ms: int,
        timed_out: bool = False,
        cancelled: bool = False,
    ):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.duration_ms = duration_ms
        self.timed_out = timed_out
        self.cancelled = cancelled

    @property
    def success(self) -> bool:
        return self.returncode == 0 and not self.timed_out and not self.cancelled


class SafeProcessRunner:
    """
    Безопасный исполнитель подпроцессов без риска зависаний и зомби.
    """

    @classmethod
    def run(
        cls,
        cmd: List[str],
        timeout: Optional[float] = None,
        cwd: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        cancel_event: Optional[threading.Event] = None,
        on_stdout_line: Optional[Callable[[str], None]] = None,
        on_stderr_line: Optional[Callable[[str], None]] = None,
    ) -> SafeProcessResult:
        """
        Синхронно запускает команду с асинхронным считыванием вывода в отдельных потоках.
        Исключает переполнение буфера пайпа (pipe deadlock) и гарантированно убивает
        дерево процессов при таймауте или cancel_event.
        """
        t0 = time.time()
        creationflags = 0
        if sys.platform.startswith("win"):
            # CREATE_NO_WINDOW = 0x08000000
            # CREATE_NEW_PROCESS_GROUP = 0x00000200
            creationflags = 0x08000000 | 0x00000200

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            cwd=cwd,
            env=env or os.environ.copy(),
            creationflags=creationflags,
            bufsize=1,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

        register_pid(proc.pid)

        stdout_lines: List[str] = []
        stderr_lines: List[str] = []

        def _reader(pipe, line_list, callback):
            try:
                for line in iter(pipe.readline, ""):
                    clean = line.rstrip("\r\n")
                    line_list.append(clean)
                    if callback:
                        try:
                            callback(clean)
                        except Exception:
                            pass
            except Exception:
                pass
            finally:
                try:
                    pipe.close()
                except Exception:
                    pass

        t_out = threading.Thread(target=_reader, args=(proc.stdout, stdout_lines, on_stdout_line), daemon=True)
        t_err = threading.Thread(target=_reader, args=(proc.stderr, stderr_lines, on_stderr_line), daemon=True)
        t_out.start()
        t_err.start()

        timed_out = False
        cancelled = False

        try:
            # Ожидание завершения с проверкой таймаута и сигнала отмены
            start_time = time.time()
            while True:
                code = proc.poll()
                if code is not None:
                    break

                if cancel_event and cancel_event.is_set():
                    cancelled = True
                    terminate_process_tree(proc.pid)
                    try:
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
                    break

                if timeout and (time.time() - start_time) > timeout:
                    timed_out = True
                    terminate_process_tree(proc.pid)
                    try:
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
                    break

                time.sleep(0.05)

            try:
                proc.wait(timeout=0.5)
            except Exception:
                pass

            t_out.join(timeout=1.0)
            t_err.join(timeout=1.0)
        finally:
            unregister_pid(proc.pid)

        elapsed_ms = round((time.time() - t0) * 1000)

        return SafeProcessResult(
            returncode=proc.returncode if proc.returncode is not None else (-1 if (timed_out or cancelled) else 0),
            stdout="\n".join(stdout_lines),
            stderr="\n".join(stderr_lines),
            duration_ms=elapsed_ms,
            timed_out=timed_out,
            cancelled=cancelled,
        )
