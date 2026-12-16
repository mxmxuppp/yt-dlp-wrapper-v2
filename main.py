# -*- coding: utf-8 -*-
"""
main.py
Single pure-Python 3.14 entrypoint for yt-dlp-wrapper v2:
- --ffmpeg-worker <req> <resp>  : Isolated _ffmpeg.pyd worker (intercepted first before all imports)
- --daemon / --autostart        : Resident Win32 Tray + Proxy + Cookie + Event Clipboard daemon
- --ui / default                : Edge WebView2 TUI window (wakes cached window in 0-15ms via Named Pipe)
- --url <URL>, --open-dir <DIR>, --settings, --mode <audio|video>, --shift
- --verbose / -v                : Verbose call tracing & debug logging
- --install-menu / --uninstall-menu / --install-autostart / --uninstall-autostart
  --install-all / --uninstall-all / --create-shortcut / --status-integration
"""

from __future__ import annotations

import os
import sys
import logging
from pathlib import Path

# 0. Instant isolated worker intercepts BEFORE any heavy imports
if len(sys.argv) > 1 and sys.argv[1] == "--ffmpeg-worker":
    _proj = Path(__file__).resolve().parent
    if str(_proj) not in sys.path:
        sys.path.insert(0, str(_proj))
    from downloader.ffmpeg_worker import run_worker_cli
    sys.exit(run_worker_cli(sys.argv[2:]))

if len(sys.argv) > 1 and sys.argv[1] == "--proxy-sync-worker":
    _proj = Path(__file__).resolve().parent
    if str(_proj) not in sys.path:
        sys.path.insert(0, str(_proj))
    from network.sync_worker import run_sync_worker_cli
    sys.exit(run_sync_worker_cli())

_PROJECT_ROOT = Path(__file__).resolve().parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

# 1. Fast-path wake of cached UI window (0-15ms) + pythonw.exe delegation for GUI launches
if sys.platform == "win32":
    _raw_args = sys.argv[1:]
    _CLI_ONLY_FLAGS = {
        "--ffmpeg-worker",
        "--proxy-sync-worker",
        "--daemon",
        "--autostart",
        "--install-menu",
        "--uninstall-menu",
        "--install-autostart",
        "--uninstall-autostart",
        "--install-start-menu",
        "--uninstall-start-menu",
        "--install-all",
        "--uninstall-all",
        "--install-local",
        "--refresh-integrations",
        "--status-integration",
        "--create-shortcut",
        "-h",
        "--help",
        "--version",
    }
    if not any(a in _CLI_ONLY_FLAGS for a in _raw_args):
        _url = None
        _dir = None
        _mode = None
        _open_settings = "--settings" in _raw_args
        _shift = "--shift" in _raw_args
        for _i, _a in enumerate(_raw_args):
            if _a == "--url" and _i + 1 < len(_raw_args):
                _url = _raw_args[_i + 1]
            elif _a == "--open-dir" and _i + 1 < len(_raw_args):
                _dir = _raw_args[_i + 1]
            elif _a.startswith("--open-dir="):
                _dir = _a.split("=", 1)[1].strip("\"'")
            elif _a == "--mode" and _i + 1 < len(_raw_args):
                _mode = _raw_args[_i + 1].strip().lower()

        from daemon.pipe_ipc import try_show_existing_ui
        if try_show_existing_ui(
            url=_url,
            current_dir=_dir,
            open_settings=_open_settings,
            mode=_mode,
            auto_download=bool(_mode or _shift),
            shift=_shift,
        ):
            sys.exit(0)

        # Re-launch detached via pythonw.exe so no console window flashes
        if sys.executable.lower().endswith("python.exe") and "--no-relaunch" not in _raw_args:
            _pythonw = Path(sys.executable).parent / "pythonw.exe"
            if _pythonw.is_file():
                import subprocess
                subprocess.Popen(
                    [str(_pythonw), str(Path(__file__).resolve())] + _raw_args,
                    cwd=str(_PROJECT_ROOT),
                    creationflags=0x08000000 | 0x00000008,
                )
                sys.exit(0)

# Safe stdout/stderr streams under pythonw.exe
_HAS_CONSOLE = sys.stderr is not None
if sys.stdout is None:
    class _NullStream:
        def write(self, *a, **k): pass
        def flush(self): pass
        def isatty(self): return False
    sys.stdout = _NullStream()  # type: ignore
if sys.stderr is None:
    sys.stderr = sys.stdout

from core.paths import (
    init_secure_temp_env,
    get_app_tmp_dir,
    ensure_local_ytdlp_in_path,
    unblock_motw_files,
    report_fatal_error,
)
init_secure_temp_env()


def _configure_logging(is_daemon: bool = False) -> None:
    from logging.handlers import RotatingFileHandler

    handlers: list[logging.Handler] = []
    if sys.stderr and hasattr(sys.stderr, "write"):
        handlers.append(logging.StreamHandler(sys.stderr))
    else:
        handlers.append(logging.NullHandler())
    try:
        log_name = "daemon.log" if is_daemon else "ui.log"
        log_path = get_app_tmp_dir() / log_name
        handlers.append(
            RotatingFileHandler(
                str(log_path),
                maxBytes=2_000_000,
                backupCount=2,
                encoding="utf-8",
            )
        )
    except Exception:
        pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s][%(process)d] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )
    try:
        from core.diagnostics import install_exception_hooks
        install_exception_hooks("daemon" if is_daemon else "ui")
    except Exception:
        pass


def _handle_integration_cli(args: list[str]) -> bool:
    integration_flags = {
        "--install-menu", "--uninstall-menu",
        "--install-autostart", "--uninstall-autostart",
        "--install-start-menu", "--uninstall-start-menu",
        "--install-all", "--uninstall-all",
        "--install-local", "--refresh-integrations",
        "--create-shortcut", "--status-integration",
    }
    if not any(a in integration_flags for a in args):
        return False

    from core.config import save_app_config
    from system.windows_integration import (
        set_context_menu,
        set_autostart,
        set_start_menu_shortcut,
        create_desktop_shortcut,
        install_to_local_appdata,
        refresh_existing_integrations,
        get_integration_info,
    )

    if "--install-local" in args:
        try:
            res = install_to_local_appdata()
            print(f"[Установка в LocalAppData] OK: {res['install_dir']}")
        except Exception as e:
            print(f"[Установка в LocalAppData] ОШИБКА: {e}")

    if "--refresh-integrations" in args:
        res = refresh_existing_integrations()
        print(f"[Обновление интеграций Windows] {res}")

    if "--install-menu" in args or "--install-all" in args:
        ok = set_context_menu(True)
        if ok:
            save_app_config({"context_menu_enabled": True})
        print(f"[Контекстное меню] Установка: {'OK' if ok else 'ОШИБКА'}")

    if "--uninstall-menu" in args or "--uninstall-all" in args:
        ok = set_context_menu(False)
        if ok:
            save_app_config({"context_menu_enabled": False})
        print(f"[Контекстное меню] Удаление: {'OK' if ok else 'ОШИБКА'}")

    if "--install-autostart" in args or "--install-all" in args:
        ok = set_autostart(True)
        if ok:
            save_app_config({"autostart_enabled": True})
        print(f"[Автозагрузка] Установка: {'OK' if ok else 'ОШИБКА'}")

    if "--uninstall-autostart" in args or "--uninstall-all" in args:
        ok = set_autostart(False)
        if ok:
            save_app_config({"autostart_enabled": False})
        print(f"[Автозагрузка] Удаление: {'OK' if ok else 'ОШИБКА'}")

    if "--install-start-menu" in args or "--install-all" in args:
        ok = set_start_menu_shortcut(True)
        print(f"[Меню Пуск / shell:programs] Регистрация: {'OK' if ok else 'ОШИБКА'}")

    if "--uninstall-start-menu" in args or "--uninstall-all" in args:
        ok = set_start_menu_shortcut(False)
        print(f"[Меню Пуск / shell:programs] Удаление: {'OK' if ok else 'ОШИБКА'}")

    if "--create-shortcut" in args:
        ok = create_desktop_shortcut()
        print(f"[Ярлык на Рабочем столе] {'OK' if ok else 'ОШИБКА'}")

    if "--status-integration" in args:
        info = get_integration_info()
        print("Статус интеграции с Windows:")
        print(f"  Режим:            {info['mode_label']}")
        print(f"  Автозагрузка:     {'ВКЛ' if info['autostart_enabled'] else 'ВЫКЛ'} ({info['autostart_command'] or 'нет'})")
        print(f"  Контекстное меню: {'ВКЛ' if info['context_menu_enabled'] else 'ВЫКЛ'} ({info['context_menu_command'] or 'нет'})")
        print(f"  Меню Пуск (Поиск): {'ВКЛ' if info['start_menu_enabled'] else 'ВЫКЛ'} ({info['start_menu_path']})")
        loc_lbl = "Установлена и запущена" if info.get("running_from_local_appdata") else ("Установлена" if info.get("installed_in_local_appdata") else "Не установлена")
        print(f"  LocalAppData:     {loc_lbl} ({info.get('local_install_dir')})")

    return True


def main() -> None:
    args = sys.argv[1:]
    is_daemon_mode = ("--daemon" in args or "--autostart" in args)
    _configure_logging(is_daemon=is_daemon_mode)

    if "--version" in args:
        from core.version import APP_VERSION
        print(f"yt-dlp-wrapper v{APP_VERSION}")
        return

    if "-h" in args or "--help" in args:
        print(
            "yt-dlp-wrapper v2 (YouTube & YouTube Music)\n"
            "Flags:\n"
            "  --daemon / --autostart      Run resident tray daemon\n"
            "  --url <URL>                 Pre-fill / scrape URL\n"
            "  --open-dir <PATH>           Set working download directory\n"
            "  --settings                  Open UI directly on Settings screen\n"
            "  --mode <audio|video>        Quick auto-download mode\n"
            "  --shift                     Auto-download recommended format\n"
            "  --verbose / -v              Enable verbose tracing\n"
            "  --install-menu / --uninstall-menu\n"
            "  --install-autostart / --uninstall-autostart\n"
            "  --install-start-menu / --uninstall-start-menu\n"
            "  --install-all / --uninstall-all / --install-local\n"
            "  --create-shortcut / --status-integration\n"
        )
        return

    if is_daemon_mode:
        unblocked = unblock_motw_files(_PROJECT_ROOT)
        if unblocked:
            logging.getLogger("main").info("Снята метка Zone.Identifier с %d файлов", unblocked)
    else:
        import threading
        threading.Thread(
            target=unblock_motw_files,
            args=(_PROJECT_ROOT,),
            name="UnblockMotwBg",
            daemon=True,
        ).start()

    from core.tracer import check_and_apply_verbose_args, is_verbose
    check_and_apply_verbose_args(args)
    verbose_mode = is_verbose()

    if _handle_integration_cli(args):
        return

    try:
        from core.diagnostics import log_session_header
        log_session_header(
            "daemon" if is_daemon_mode else "ui",
            extra={"args": " ".join(args) if args else "(none)"},
        )
    except Exception:
        pass

    # Resident Daemon mode (NEVER loads yt-dlp, quickjs, pywebview, PIL, mutagen, tkinter)
    if is_daemon_mode:
        # Keep in-process Go (_libbox.pyd) GC memory-bounded & thread-capped in background
        os.environ.setdefault("GOGC", "20")
        os.environ.setdefault("GOMEMLIMIT", "24MiB")
        os.environ.setdefault("GOMAXPROCS", "2")
        if sys.platform == "win32":
            try:
                import ctypes
                hwnd = ctypes.windll.kernel32.GetConsoleWindow()
                if hwnd:
                    ctypes.windll.user32.ShowWindow(hwnd, 0)
                    ctypes.windll.kernel32.FreeConsole()
            except Exception:
                pass

        from daemon.app_daemon import AppDaemon
        daemon = AppDaemon(verbose=verbose_mode)
        if daemon.start():
            try:
                daemon.wait()
            except (KeyboardInterrupt, SystemExit):
                pass
            finally:
                daemon.stop()
        os._exit(0)

    # UI process: add local yt-dlp & quickjs paths, then launch native Edge WebView2 TUI
    ensure_local_ytdlp_in_path()
    from ui.window import run_web_app
    run_web_app(args, skip_ipc_wake=(sys.platform == "win32"))


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except KeyboardInterrupt:
        pass
    except BaseException as _fatal_exc:
        _is_silent = (not _HAS_CONSOLE) or sys.executable.lower().endswith("pythonw.exe")
        if not _is_silent:
            import traceback
            traceback.print_exc()
        report_fatal_error(_fatal_exc, sys.argv[1:], show_dialog=_is_silent)
        raise SystemExit(1)
