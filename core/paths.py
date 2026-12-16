# -*- coding: utf-8 -*-
"""
core/paths.py
Centralized path management for yt-dlp-wrapper v2.
All ephemeral runtime files (temp, staging, logs) live under %LOCALAPPDATA%\\yt-dlp-wrapper.
User data (settings, cookies, proxies) lives strictly in Windows Registry.
"""

import os
import sys
from pathlib import Path
from typing import Optional


def is_frozen() -> bool:
    """Always False in pure-Python v2 unless executed from a frozen binary."""
    return bool(getattr(sys, "frozen", False) or hasattr(sys, "_MEIPASS"))


def get_project_root() -> Path:
    """Returns project root directory."""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def get_ytdlp_overlay_root() -> Path:
    """Returns %LOCALAPPDATA%\\yt-dlp-wrapper\\ytdlp_overlay for self-updated yt-dlp wheels."""
    d = get_local_appdata_dir() / "ytdlp_overlay"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_active_ytdlp_overlay_dir() -> Optional[Path]:
    """Returns the validated active overlay directory if one is installed, else None."""
    try:
        overlay_root = get_local_appdata_dir() / "ytdlp_overlay"
        active_file = overlay_root / "active.json"
        if not active_file.is_file():
            return None
        import json
        data = json.loads(active_file.read_text(encoding="utf-8"))
        rel_dir = str(data.get("dir") or "").strip()
        if not rel_dir:
            return None
        cand = (overlay_root / rel_dir).resolve()
        # Ensure path stays inside overlay_root
        if overlay_root.resolve() not in cand.parents:
            return None
        if (cand / "yt_dlp" / "YoutubeDL.py").is_file():
            return cand
    except Exception:
        pass
    return None


def ensure_local_ytdlp_in_path() -> Optional[Path]:
    """Ensures active yt-dlp overlay (if valid), bundled slim yt-dlp, and vendor/py (quickjs) are at the front of sys.path."""
    root = get_project_root()
    vendor_dir = root / "vendor" / "py"
    if vendor_dir.is_dir():
        str_v = str(vendor_dir.resolve())
        if str_v not in sys.path:
            sys.path.insert(0, str_v)

    chosen: Optional[Path] = None
    local_dir = root / "yt-dlp"
    if local_dir.is_dir() and (local_dir / "yt_dlp").is_dir():
        str_p = str(local_dir.resolve())
        if str_p not in sys.path:
            sys.path.insert(0, str_p)
        chosen = local_dir.resolve()

    overlay_dir = get_active_ytdlp_overlay_dir()
    if overlay_dir is not None:
        str_o = str(overlay_dir)
        if str_o in sys.path:
            sys.path.remove(str_o)
        sys.path.insert(0, str_o)
        chosen = overlay_dir

    return chosen


def get_local_appdata_dir() -> Path:
    """Returns %LOCALAPPDATA%\\yt-dlp-wrapper."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    base = Path(local_app_data) if local_app_data else (Path.home() / "AppData" / "Local")
    app_dir = base / "yt-dlp-wrapper"
    app_dir.mkdir(parents=True, exist_ok=True)
    return app_dir


def get_app_tmp_dir() -> Path:
    """Returns %LOCALAPPDATA%\\yt-dlp-wrapper\\tmp for ephemeral files and logs."""
    d = get_local_appdata_dir() / "tmp"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_staging_dir() -> Path:
    """Returns %LOCALAPPDATA%\\yt-dlp-wrapper\\staging for in-flight downloads."""
    d = get_local_appdata_dir() / "staging"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_singbox_dir() -> Path:
    """Returns %LOCALAPPDATA%\\yt-dlp-wrapper\\singbox for diagnostic dumps if needed."""
    d = get_local_appdata_dir() / "singbox"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_app_update_dir() -> Path:
    """Returns %LOCALAPPDATA%\\yt-dlp-wrapper\\app_update for staging full portable self-updates."""
    d = get_local_appdata_dir() / "app_update"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_yt_session_dir() -> Path:
    """Returns %LOCALAPPDATA%\\yt-dlp-wrapper\\yt_session for isolated WebView2 YouTube auth."""
    d = get_local_appdata_dir() / "yt_session"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_ui_profile_dir() -> Path:
    """Returns a single reusable WebView2 profile dir for the UI (fast cold-start, zero tmp leaks)."""
    d = get_local_appdata_dir() / "ui_profile"
    d.mkdir(parents=True, exist_ok=True)
    return d


def cleanup_orphaned_webview_tmp_dirs(min_age_seconds: float = 300.0) -> int:
    """Removes legacy orphaned pywebview tmp* WebView2 folders from %LOCALAPPDATA%\\yt-dlp-wrapper\\tmp."""
    import shutil
    import time

    removed = 0
    try:
        tmp_dir = get_app_tmp_dir()
        if not tmp_dir.is_dir():
            return 0
        now = time.time()
        for entry in tmp_dir.iterdir():
            if not entry.is_dir() or not entry.name.startswith("tmp"):
                continue
            if not (entry / "EBWebView").exists():
                continue
            try:
                if min_age_seconds > 0 and (now - entry.stat().st_mtime) < min_age_seconds:
                    continue
                shutil.rmtree(entry, ignore_errors=False)
                removed += 1
            except Exception:
                continue
    except Exception:
        pass
    return removed


def get_local_install_dir() -> Path:
    """Returns %LOCALAPPDATA%\\yt-dlp-wrapper\\app where the program installs itself (does not create it)."""
    return get_local_appdata_dir() / "app"


def init_secure_temp_env() -> None:
    """Redirects TEMP/TMP (and tempfile.tempdir if already imported) to %LOCALAPPDATA%\\yt-dlp-wrapper\\tmp."""
    app_tmp = str(get_app_tmp_dir().resolve())
    os.environ["TEMP"] = app_tmp
    os.environ["TMP"] = app_tmp
    tf = sys.modules.get("tempfile")
    if tf is not None:
        tf.tempdir = app_tmp


def unblock_motw_files(root: Path) -> int:
    """
    Removes Windows Mark of the Web (Zone.Identifier ADS) from extracted portable files
    so .NET Framework (pythonnet / pywebview WebView2) never fails with 0x80131515.
    Fast-exits in <1ms when no sentinel files carry Zone.Identifier.
    """
    if sys.platform != "win32":
        return 0
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.windll.kernel32
        k32.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
        k32.GetFileAttributesW.restype = wintypes.DWORD
        k32.DeleteFileW.argtypes = [wintypes.LPCWSTR]
        k32.DeleteFileW.restype = wintypes.BOOL
        invalid_attrs = 0xFFFFFFFF

        base = Path(root).resolve()
        sentinels = (
            base / "main.py",
            base / "yt-dlp-wrapper.exe",
            base / "runtime" / "pythonw.exe",
            base / "ui" / "_wv2host.dll",
            base / "ui" / "WebView2Loader.dll",
            base / "runtime" / "Lib" / "site-packages" / "pythonnet" / "runtime" / "Python.Runtime.dll",
            base / "runtime" / "Lib" / "site-packages" / "webview" / "lib" / "Microsoft.Web.WebView2.Core.dll",
        )
        has_motw = any(
            k32.GetFileAttributesW(f"{p}:Zone.Identifier") != invalid_attrs
            for p in sentinels
            if p.is_file()
        )
        if not has_motw:
            return 0

        skip_dirs = {".git", "__pycache__", ".pytest_cache"}
        removed = 0
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if d not in skip_dirs]
            for name in filenames:
                ads_path = os.path.join(dirpath, name) + ":Zone.Identifier"
                if k32.DeleteFileW(ads_path):
                    removed += 1
        return removed
    except Exception:
        return 0


def report_fatal_error(exc: BaseException, args: list[str], *, show_dialog: bool = True) -> Path:
    """Writes unhandled startup/runtime traceback to daemon.log and shows MessageBoxW on silent UI launches."""
    import traceback
    from datetime import datetime

    tb_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    try:
        log_path = get_app_tmp_dir() / "daemon.log"
    except Exception:
        log_path = get_project_root() / "crash.log"

    try:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"\n{ts} [CRITICAL] Unhandled fatal error (args={args!r}):\n{tb_text}\n")
    except Exception:
        pass

    is_bg = "--daemon" in args or "--autostart" in args or "--ffmpeg-worker" in args or "--proxy-sync-worker" in args
    if show_dialog and not is_bg and sys.platform == "win32":
        hint = ""
        low = tb_text.lower()
        if "0x80131515" in low or "loadfromremotesources" in low or "notsupportedexception" in low:
            hint = (
                "\n\nПричина: Windows заблокировала DLL из интернета (Mark of the Web).\n"
                "Открой PowerShell в папке программы и выполни:\n"
                "Get-ChildItem -Recurse | Unblock-File"
            )
        elif "webview2" in low or "edgewebview" in low:
            hint = (
                "\n\nПричина: в системе отсутствует или повреждён Microsoft Edge WebView2 Runtime.\n"
                "Установи Evergreen WebView2 Runtime с сайта Microsoft."
            )

        summary = f"{type(exc).__name__}: {exc}".strip()
        if len(summary) > 500:
            summary = summary[:497] + "..."
        msg = (
            f"Не удалось запустить yt-dlp-wrapper.\n\n"
            f"{summary}{hint}\n\n"
            f"Подробный лог:\n{log_path}"
        )
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, msg, "yt-dlp-wrapper — ошибка запуска", 0x10)
        except Exception:
            pass

    return log_path
