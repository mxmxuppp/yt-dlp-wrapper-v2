# -*- coding: utf-8 -*-
"""
core/paths.py
Centralized path management for yt-dlp-wrapper v2.
All ephemeral runtime files (temp, staging, logs) live under %LOCALAPPDATA%\\yt-dlp-wrapper.
User data (settings, cookies, proxies) lives strictly in Windows Registry.
"""

import json
import os
import sys
import tempfile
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


def get_local_install_dir() -> Path:
    """Returns %LOCALAPPDATA%\\yt-dlp-wrapper\\app where the program installs itself (does not create it)."""
    return get_local_appdata_dir() / "app"


def init_secure_temp_env() -> None:
    """Redirects TEMP/TMP and tempfile.tempdir to %LOCALAPPDATA%\\yt-dlp-wrapper\\tmp."""
    app_tmp = str(get_app_tmp_dir().resolve())
    os.environ["TEMP"] = app_tmp
    os.environ["TMP"] = app_tmp
    tempfile.tempdir = app_tmp
