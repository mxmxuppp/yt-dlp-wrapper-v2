# -*- coding: utf-8 -*-
"""
downloader/ffmpeg_worker.py
Изолированный запуск встроенного C-расширения _ffmpeg в дочернем рабочем процессе:
- Теплый постоянный дочерний процесс (--ffmpeg-worker --persistent):
  Python и _ffmpeg.pyd загружаются 1 раз, последующие вызовы занимают ~2-5 мс
  вместо ~300 мс холодного старта Python на каждый шаг пост-процессинга.
- Полная защита родительского GUI-процесса (pythonw.exe) от любых сбоев уровня C
  (segfault, heap corruption): при краше воркера родитель остается жив, а следующий
  вызов автоматически поднимает свежий процесс.
- Сохранена обратная совместимость с одноразовым режимом (--ffmpeg-worker <req> <resp>).
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import List, Optional, Tuple

logger = logging.getLogger("downloader.ffmpeg_worker")

_READY_MARKER = "__FFW_READY__"
_DONE_PREFIX = "__FFW_DONE__:"


def is_ffmpeg_available() -> bool:
    """Проверяет доступность C-расширения _ffmpeg."""
    try:
        from downloader import _ffmpeg
        return True
    except ImportError:
        try:
            import _ffmpeg
            return True
        except ImportError:
            return False


def _import_ffmpeg():
    try:
        from downloader import _ffmpeg
        return _ffmpeg
    except ImportError:
        import _ffmpeg
        return _ffmpeg


def _sanitize_utf8(s: object) -> str:
    if s is None:
        return ""
    return str(s).encode("utf-8", errors="replace").decode("utf-8")


def _run_persistent_worker() -> int:
    """
    Постоянный цикл рабочего процесса (--ffmpeg-worker --persistent).
    Читает JSON-строки из stdin, исполняет _ffmpeg.run(cmd), пишет ответ в resp_path
    и сигнализирует маркер __FFW_DONE__:<id> в stdout.
    """
    try:
        if hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    try:
        ff = _import_ffmpeg()
    except Exception as e:
        sys.stderr.write(f"Failed to import _ffmpeg: {e}\n")
        sys.stderr.flush()
        return 2

    sys.stdout.write(f"{_READY_MARKER}\n")
    sys.stdout.flush()

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue

        if req.get("quit"):
            break

        call_id = str(req.get("id") or "")
        resp_path = Path(req.get("resp") or "")
        cmd = [_sanitize_utf8(a) for a in (req.get("cmd") or [])]
        cwd = req.get("cwd")

        result = {
            "returncode": -1,
            "stdout": "",
            "stderr": "Unknown worker error",
            "success": False,
        }
        try:
            if cwd and Path(cwd).is_dir():
                try:
                    os.chdir(cwd)
                except Exception:
                    pass
            rc, stdout, stderr = ff.run(cmd)
            result = {
                "returncode": int(rc),
                "stdout": _sanitize_utf8(stdout),
                "stderr": _sanitize_utf8(stderr),
                "success": True,
            }
        except Exception as e:
            result = {
                "returncode": -1,
                "stdout": "",
                "stderr": f"FFmpeg worker internal exception: {_sanitize_utf8(e)}",
                "success": False,
            }

        try:
            with open(resp_path, "w", encoding="utf-8", errors="replace") as f:
                json.dump(result, f, ensure_ascii=False)
        except Exception as e:
            sys.stderr.write(f"Failed to write ffmpeg worker response: {e}\n")
            sys.stderr.flush()

        sys.stdout.write(f"{_DONE_PREFIX}{call_id}\n")
        sys.stdout.flush()

    return 0


def run_worker_cli(cli_args: List[str]) -> int:
    """
    Точка входа CLI рабочего процесса:
    - python main.py --ffmpeg-worker --persistent
    - python main.py --ffmpeg-worker <req_json_path> <resp_json_path>
    """
    if cli_args and cli_args[0] == "--persistent":
        return _run_persistent_worker()

    if len(cli_args) < 2:
        return 2

    req_path = Path(cli_args[0])
    resp_path = Path(cli_args[1])

    result = {
        "returncode": -1,
        "stdout": "",
        "stderr": "Unknown worker error",
        "success": False,
    }

    try:
        with open(req_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        cmd = data.get("cmd", [])
        cwd = data.get("cwd")
        if cwd and Path(cwd).is_dir():
            try:
                os.chdir(cwd)
            except Exception:
                pass

        ff = _import_ffmpeg()
        rc, stdout, stderr = ff.run(cmd)
        result = {
            "returncode": rc,
            "stdout": stdout,
            "stderr": stderr,
            "success": True,
        }
    except Exception as e:
        result = {
            "returncode": -1,
            "stdout": "",
            "stderr": f"FFmpeg worker internal exception: {e}",
            "success": False,
        }

    try:
        with open(resp_path, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False)
    except Exception as e:
        logger.error("Failed to write ffmpeg worker response: %s", e)

    rc = result.get("returncode", 0)
    return 0 if rc == 0 else (rc if isinstance(rc, int) and 0 < rc < 256 else 1)


def _build_worker_cmd(extra_args: List[str]) -> Optional[List[str]]:
    from core.paths import get_project_root, is_frozen

    if is_frozen():
        return [sys.executable, "--ffmpeg-worker", *extra_args]

    root_dir = get_project_root()
    main_py = root_dir / "main.py"
    if not main_py.is_file():
        main_py = Path("main.py").resolve()
    if not main_py.is_file():
        return None
    return [sys.executable, str(main_py), "--ffmpeg-worker", *extra_args]


class _PersistentFFmpegWorker:
    """Thread-safe warm isolated FFmpeg worker manager."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._line_q: "queue.Queue[Optional[str]]" = queue.Queue()
        self._reader_thread: Optional[threading.Thread] = None

    def _stdout_reader(self, proc: subprocess.Popen, q: "queue.Queue[Optional[str]]") -> None:
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                q.put(line.rstrip("\r\n"))
        except Exception:
            pass
        finally:
            q.put(None)

    def _kill_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.poll() is None:
                    if proc.stdin:
                        try:
                            proc.stdin.write(json.dumps({"quit": True}) + "\n")
                            proc.stdin.flush()
                            proc.stdin.close()
                        except Exception:
                            pass
                    try:
                        proc.wait(timeout=0.5)
                    except Exception:
                        proc.kill()
                        proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _ensure_started_locked(self, startup_timeout: float = 10.0) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True

        self._kill_locked()
        worker_cmd = _build_worker_cmd(["--persistent"])
        if not worker_cmd:
            return False

        creationflags = (0x08000000 | 0x00004000) if sys.platform == "win32" else 0  # CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS
        try:
            proc = subprocess.Popen(
                worker_cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creationflags,
            )
        except Exception as e:
            logger.warning("Не удалось запустить теплый FFmpeg воркер: %s", e)
            return False

        q: "queue.Queue[Optional[str]]" = queue.Queue()
        t = threading.Thread(target=self._stdout_reader, args=(proc, q), name="FFmpegWorkerStdout", daemon=True)
        t.start()

        # Wait for __FFW_READY__ marker
        try:
            while True:
                line = q.get(timeout=startup_timeout)
                if line is None:
                    self._proc = proc
                    self._kill_locked()
                    return False
                if line == _READY_MARKER:
                    self._proc = proc
                    self._line_q = q
                    self._reader_thread = t
                    return True
        except queue.Empty:
            self._proc = proc
            self._kill_locked()
            return False

    def prewarm(self) -> bool:
        with self._lock:
            return self._ensure_started_locked()

    def shutdown(self) -> None:
        with self._lock:
            self._kill_locked()

    def run(self, cmd_args: List[str], timeout: Optional[float] = 600.0) -> Optional[Tuple[int, str, str]]:
        """
        Выполняет команду в теплом изолированном воркере.
        Возвращает None только если воркер не удалось стартовать (тогда вызывающий делает fallback).
        """
        from core.paths import get_app_tmp_dir

        tmp_dir = get_app_tmp_dir()
        call_id = uuid.uuid4().hex
        resp_file = tmp_dir / f"ff_resp_{call_id}.json"

        with self._lock:
            if not self._ensure_started_locked():
                return None

            proc = self._proc
            assert proc is not None and proc.stdin is not None

            # Drain any stale lines before sending request
            while True:
                try:
                    self._line_q.get_nowait()
                except queue.Empty:
                    break

            req_payload = {
                "id": call_id,
                "cmd": [_sanitize_utf8(a) for a in cmd_args],
                "cwd": os.getcwd(),
                "resp": str(resp_file),
            }
            req_line = json.dumps(req_payload, ensure_ascii=True) + "\n"
            try:
                proc.stdin.write(req_line)
                proc.stdin.flush()
            except Exception:
                # Pipe broken (worker died between calls) -> respawn once and retry
                self._kill_locked()
                if not self._ensure_started_locked():
                    return None
                proc = self._proc
                assert proc is not None and proc.stdin is not None
                proc.stdin.write(req_line)
                proc.stdin.flush()

            expected_marker = f"{_DONE_PREFIX}{call_id}"
            try:
                while True:
                    line = self._line_q.get(timeout=timeout)
                    if line is None:
                        # Worker crashed mid-execution! Parent GUI remains completely safe.
                        rc = proc.poll()
                        self._kill_locked()
                        code_repr = hex(rc & 0xFFFFFFFF) if isinstance(rc, int) and rc < 0 else str(rc)
                        return (-1 if rc is None else rc, "", f"FFmpeg worker crashed (exit code {code_repr})")
                    if line == expected_marker:
                        break
            except queue.Empty:
                self._kill_locked()
                return (-1, "", f"FFmpeg worker timed out after {timeout} seconds")
            finally:
                resp_data = None
                if resp_file.is_file() and resp_file.stat().st_size > 0:
                    try:
                        with open(resp_file, "r", encoding="utf-8") as f:
                            resp_data = json.load(f)
                    except Exception as e:
                        logger.error("Ошибка парсинга ответа FFmpeg воркера: %s", e)
                _cleanup_files(resp_file)

            if isinstance(resp_data, dict):
                return (
                    int(resp_data.get("returncode", 0)),
                    str(resp_data.get("stdout", "")),
                    str(resp_data.get("stderr", "")),
                )
            return (-1, "", "FFmpeg worker returned empty response")


def get_worker_pool_size() -> int:
    """Adaptive isolated worker pool size based on host CPU cores (safe for 2..16+ core machines)."""
    logical = os.cpu_count() or 2
    if logical <= 2:
        return 1
    return max(2, min(logical // 2, 6))


WORKER_IDLE_TIMEOUT_SEC = 45.0


class _FFmpegWorkerPool:
    """
    Thread-safe lazy pool of warm isolated _PersistentFFmpegWorker processes.
    - Spawns workers lazily on demand up to max_workers so idle/lightweight runs keep 1 worker.
    - Supports concurrent parallel FFmpeg calls (e.g. multi-core MP3 chunk encoding or playlist overlap).
    - Automatically shuts down idle workers after WORKER_IDLE_TIMEOUT_SEC so background RAM drops to 0.
    """

    def __init__(
        self,
        max_workers: Optional[int] = None,
        idle_timeout: float = WORKER_IDLE_TIMEOUT_SEC,
    ) -> None:
        self._max_workers = max(1, int(max_workers or get_worker_pool_size()))
        self._idle_timeout = max(0.0, float(idle_timeout))
        self._guard = threading.Lock()
        self._all_workers: List[_PersistentFFmpegWorker] = []
        self._idle: "queue.LifoQueue[_PersistentFFmpegWorker]" = queue.LifoQueue()
        self._closing = False
        self._in_flight: int = 0
        self._last_activity_mono: float = 0.0
        self._idle_timer: Optional[threading.Timer] = None

    def _cancel_idle_timer_locked(self) -> None:
        t = self._idle_timer
        self._idle_timer = None
        if t is not None:
            try:
                t.cancel()
            except Exception:
                pass

    def _schedule_idle_reap_locked(self) -> None:
        self._cancel_idle_timer_locked()
        if self._idle_timeout <= 0.0 or self._closing or self._in_flight > 0 or not self._all_workers:
            return
        self._last_activity_mono = time.monotonic()

        def _reap() -> None:
            with self._guard:
                self._idle_timer = None
                if self._closing or self._in_flight > 0 or not self._all_workers:
                    return
                if (time.monotonic() - self._last_activity_mono) < (self._idle_timeout - 0.1):
                    self._schedule_idle_reap_locked()
                    return
            self.shutdown()

        t = threading.Timer(self._idle_timeout, _reap)
        t.daemon = True
        t.name = "FFmpegPoolIdleReaper"
        self._idle_timer = t
        t.start()

    @property
    def max_workers(self) -> int:
        return self._max_workers

    def _acquire(self) -> _PersistentFFmpegWorker:
        with self._guard:
            self._in_flight += 1
            self._cancel_idle_timer_locked()
        try:
            return self._idle.get_nowait()
        except queue.Empty:
            pass

        with self._guard:
            self._closing = False
            if len(self._all_workers) < self._max_workers:
                w = _PersistentFFmpegWorker()
                self._all_workers.append(w)
                return w

        return self._idle.get()

    def _release(self, worker: _PersistentFFmpegWorker) -> None:
        with self._guard:
            self._in_flight = max(0, self._in_flight - 1)
            if self._closing:
                try:
                    worker.shutdown()
                except Exception:
                    pass
                return
            self._idle.put(worker)
            if self._in_flight == 0:
                self._schedule_idle_reap_locked()

    def prewarm(self, count: int = 1) -> bool:
        target = max(1, min(int(count), self._max_workers))
        to_warm: List[_PersistentFFmpegWorker] = []
        with self._guard:
            self._closing = False
            self._cancel_idle_timer_locked()
            while len(self._all_workers) < target:
                w = _PersistentFFmpegWorker()
                self._all_workers.append(w)
                self._idle.put(w)
            to_warm = list(self._all_workers[:target])

        if len(to_warm) <= 1:
            ok = all(w.prewarm() for w in to_warm)
        else:
            results: List[bool] = [False] * len(to_warm)

            def _warm_one(idx: int, worker: _PersistentFFmpegWorker) -> None:
                results[idx] = worker.prewarm()

            threads = [
                threading.Thread(target=_warm_one, args=(i, w), name=f"FFmpegWarm_{i}", daemon=True)
                for i, w in enumerate(to_warm)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=12.0)
            ok = all(results)

        with self._guard:
            if self._in_flight == 0 and self._all_workers:
                self._schedule_idle_reap_locked()
        return ok

    def shutdown(self) -> None:
        with self._guard:
            self._closing = True
            self._cancel_idle_timer_locked()
            workers = list(self._all_workers)
            self._all_workers.clear()
        while True:
            try:
                self._idle.get_nowait()
            except queue.Empty:
                break
        for w in workers:
            try:
                w.shutdown()
            except Exception:
                pass

    def run(self, cmd_args: List[str], timeout: Optional[float] = 600.0) -> Optional[Tuple[int, str, str]]:
        worker = self._acquire()
        try:
            return worker.run(cmd_args, timeout=timeout)
        finally:
            self._release(worker)


_WORKER_POOL = _FFmpegWorkerPool()
_PERSISTENT_WORKER = _WORKER_POOL  # backward-compatible alias
atexit.register(_WORKER_POOL.shutdown)


def prewarm_ffmpeg_worker() -> None:
    """Асинхронно прогревает 1 теплый FFmpeg воркер в фоне (пока идет скачивание)."""
    threading.Thread(target=_WORKER_POOL.prewarm, args=(1,), name="FFmpegPrewarm", daemon=True).start()


def prewarm_ffmpeg_pool(count: Optional[int] = None) -> None:
    """Асинхронно прогревает пул воркеров (для параллельного кодирования аудио)."""
    n = count if count is not None else get_worker_pool_size()
    threading.Thread(target=_WORKER_POOL.prewarm, args=(n,), name="FFmpegPoolPrewarm", daemon=True).start()


def shutdown_persistent_worker() -> None:
    """Корректно завершает все теплые FFmpeg воркеры в пуле."""
    _WORKER_POOL.shutdown()


def run_ffmpeg_isolated(
    cmd_args: List[str],
    timeout: Optional[float] = 600.0,
) -> Tuple[int, str, str]:
    """
    Выполняет команду FFmpeg в изолированном дочернем процессе (через пул теплых воркеров).
    Возвращает кортеж (returncode, stdout, stderr) аналогично _ffmpeg.run().
    """
    res = _WORKER_POOL.run(cmd_args, timeout=timeout)
    if res is not None:
        return res
    logger.warning("Теплый FFmpeg воркер недоступен, fallback in-process")
    return _direct_ffmpeg_run(cmd_args)


def _cleanup_files(*paths: Path) -> None:
    for p in paths:
        try:
            if p.is_file():
                p.unlink()
        except Exception:
            pass


def _direct_ffmpeg_run(cmd_args: List[str]) -> Tuple[int, str, str]:
    """Прямой вызов C-расширения _ffmpeg в текущем процессе при недоступности воркера."""
    ff = _import_ffmpeg()
    return ff.run(cmd_args)
