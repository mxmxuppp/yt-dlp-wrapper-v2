# -*- coding: utf-8 -*-
"""
core/diagnostics.py
Pure-stdlib advanced logging helpers and compressed diagnostic bundle builder:
- Installs threading.excepthook and sys.unraisablehook so background thread crashes
  always land in daemon.log / ui.log with full tracebacks.
- Emits a concise 1-line startup session header (version, OS, mode, Python, paths).
- Collects comprehensive system diagnostics (keeping real Windows usernames and paths
  intact for debugging encoding/path issues, while never exporting cookie values or
  raw proxy credentials), enumerates PATH entries and executables, and packs all logs
  into a maximally compressed ZIP archive (LZMA with DEFLATE-9 fallback).
"""

from __future__ import annotations

import ctypes
import datetime
import json
import locale
import logging
import os
import platform
import shutil
import socket
import sys
import threading
import time
import traceback
import zipfile
from ctypes import wintypes
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.paths import get_app_tmp_dir, get_local_appdata_dir, get_project_root, is_frozen
from core.version import APP_VERSION

_HOOKS_INSTALLED = False

_EXECUTABLE_EXTS = frozenset({".exe", ".cmd", ".bat", ".ps1", ".com"})

_KEY_CLI_TOOLS = (
    "python",
    "pythonw",
    "py",
    "ffmpeg",
    "ffprobe",
    "yt-dlp",
    "node",
    "npm",
    "deno",
    "git",
    "curl",
    "powershell",
    "pwsh",
    "winget",
    "choco",
    "scoop",
)

_RELEVANT_PROC_PREFIXES = (
    "python",
    "yt-dlp",
    "msedgewebview2",
    "ffmpeg",
    "ffprobe",
    "sing-box",
    "v2ray",
    "xray",
    "clash",
    "nekoray",
    "nekobox",
    "hiddify",
    "amnezia",
    "wireguard",
    "openvpn",
    "zapret",
    "winws",
    "goodbyedpi",
    "proxifier",
    "fiddler",
    "throne",
    "flclash",
    "v2rayn",
)


def install_exception_hooks(logger_name: str = "app") -> None:
    """Routes unhandled background-thread exceptions and unraisable errors into the active log."""
    global _HOOKS_INSTALLED
    if _HOOKS_INSTALLED:
        return
    _HOOKS_INSTALLED = True

    log = logging.getLogger(logger_name)
    prev_thread_hook = getattr(threading, "excepthook", None)
    prev_unraisable_hook = getattr(sys, "unraisablehook", None)

    def _thread_excepthook(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is SystemExit:
            return
        t_name = args.thread.name if args.thread is not None else "unknown"
        tb = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
        log.error("Unhandled exception in thread %s:\n%s", t_name, tb.rstrip())
        if callable(prev_thread_hook):
            try:
                prev_thread_hook(args)
            except Exception:
                pass

    def _unraisable_hook(unraisable: Any) -> None:
        try:
            tb = "".join(
                traceback.format_exception(
                    unraisable.exc_type,
                    unraisable.exc_value,
                    unraisable.exc_traceback,
                )
            )
            log.warning(
                "Unraisable exception in %r (%s):\n%s",
                getattr(unraisable, "object", None),
                getattr(unraisable, "err_msg", "") or "no message",
                tb.rstrip(),
            )
        except Exception:
            pass
        if callable(prev_unraisable_hook):
            try:
                prev_unraisable_hook(unraisable)
            except Exception:
                pass

    threading.excepthook = _thread_excepthook
    if hasattr(sys, "unraisablehook"):
        sys.unraisablehook = _unraisable_hook


def detect_run_mode() -> str:
    """Classifies runtime layout: dev (.git), local_appdata, frozen, or portable."""
    root = get_project_root().resolve()
    if is_frozen():
        return "frozen"
    if (root / ".git").exists():
        return "dev"
    try:
        local_app = (get_local_appdata_dir() / "app").resolve()
        if root == local_app:
            return "local_appdata"
    except Exception:
        pass
    return "portable"


def log_session_header(role: str, extra: Optional[Dict[str, Any]] = None) -> None:
    """Writes a compact, high-signal session banner to the log on startup."""
    log = logging.getLogger("session")
    parts = [
        f"=== {role.upper()} START v{APP_VERSION}",
        f"mode={detect_run_mode()}",
        f"pid={os.getpid()}",
        f"py={platform.python_version()}",
        f"os={platform.system()} {platform.release()} ({platform.version()})",
        f"cpu={os.cpu_count() or '?'}",
        f"user={os.environ.get('USERNAME') or os.environ.get('USER') or '?'}",
        f"root={get_project_root()}",
    ]
    if extra:
        for k, v in extra.items():
            parts.append(f"{k}={v}")
    log.info(" | ".join(parts) + " ===")


def _read_win_registry_str(root_key: Any, subkey: str, value_name: str) -> str:
    if sys.platform != "win32":
        return ""
    try:
        import winreg
        with winreg.OpenKey(root_key, subkey, 0, winreg.KEY_READ) as k:
            val, _ = winreg.QueryValueEx(k, value_name)
            return str(val).strip()
    except Exception:
        return ""


def _get_windows_os_details() -> Dict[str, Any]:
    info: Dict[str, Any] = {
        "platform": platform.platform(),
        "system": platform.system(),
        "release": platform.release(),
        "version": platform.version(),
        "machine": platform.machine(),
        "arch": platform.architecture()[0],
    }
    if sys.platform != "win32":
        return info
    try:
        import winreg
        cv = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion"
        info["product_name"] = _read_win_registry_str(winreg.HKEY_LOCAL_MACHINE, cv, "ProductName")
        info["display_version"] = _read_win_registry_str(winreg.HKEY_LOCAL_MACHINE, cv, "DisplayVersion")
        info["current_build"] = _read_win_registry_str(winreg.HKEY_LOCAL_MACHINE, cv, "CurrentBuildNumber")
        info["ubr"] = _read_win_registry_str(winreg.HKEY_LOCAL_MACHINE, cv, "UBR")
        info["edition_id"] = _read_win_registry_str(winreg.HKEY_LOCAL_MACHINE, cv, "EditionID")
        info["cpu_name"] = _read_win_registry_str(
            winreg.HKEY_LOCAL_MACHINE,
            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
            "ProcessorNameString",
        )
    except Exception:
        pass
    return info


def _get_memory_info() -> Dict[str, Any]:
    if sys.platform != "win32":
        return {}
    try:
        class _MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", wintypes.DWORD),
                ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_uint64),
                ("ullAvailPhys", ctypes.c_uint64),
                ("ullTotalPageFile", ctypes.c_uint64),
                ("ullAvailPageFile", ctypes.c_uint64),
                ("ullTotalVirtual", ctypes.c_uint64),
                ("ullAvailVirtual", ctypes.c_uint64),
                ("ullAvailExtendedVirtual", ctypes.c_uint64),
            ]

        st = _MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(st)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return {
                "memory_load_pct": int(st.dwMemoryLoad),
                "total_ram_mb": round(st.ullTotalPhys / (1024 * 1024)),
                "avail_ram_mb": round(st.ullAvailPhys / (1024 * 1024)),
            }
    except Exception:
        pass
    return {}


def _get_webview2_version() -> str:
    if sys.platform != "win32":
        return ""
    try:
        import winreg
        guid = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
        candidates = (
            (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{guid}"),
            (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{guid}"),
            (winreg.HKEY_CURRENT_USER, rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{guid}"),
        )
        for root_k, sub in candidates:
            ver = _read_win_registry_str(root_k, sub, "pv")
            if ver:
                return ver
    except Exception:
        pass
    return "not detected"


def _get_windows_system_proxy() -> Dict[str, Any]:
    if sys.platform != "win32":
        return {}
    try:
        import winreg
        sub = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        out: Dict[str, Any] = {}
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub, 0, winreg.KEY_READ) as k:
            for name in ("ProxyEnable", "ProxyServer", "ProxyOverride", "AutoConfigURL"):
                try:
                    val, _ = winreg.QueryValueEx(k, name)
                    out[name] = val
                except FileNotFoundError:
                    pass
        return out
    except Exception:
        return {}


def _check_local_port(port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.1)
            return s.connect_ex(("127.0.0.1", int(port))) == 0
    except Exception:
        return False


def _get_relevant_running_processes() -> List[Dict[str, Any]]:
    """Fast Toolhelp32 snapshot of relevant processes (python, WebView2, proxy/VPN/DPI tools)."""
    if sys.platform != "win32":
        return []
    try:
        TH32CS_SNAPPROCESS = 0x00000002

        class _PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        k32 = ctypes.windll.kernel32
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32FirstW.restype = wintypes.BOOL
        k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32NextW.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]

        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == wintypes.HANDLE(-1).value:
            return []

        found: List[Dict[str, Any]] = []
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(entry)
            ok = k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                exe = str(entry.szExeFile or "")
                low = exe.lower()
                if any(low.startswith(pref) for pref in _RELEVANT_PROC_PREFIXES):
                    found.append({
                        "name": exe,
                        "pid": int(entry.th32ProcessID),
                        "ppid": int(entry.th32ParentProcessID),
                        "threads": int(entry.cntThreads),
                    })
                ok = k32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            k32.CloseHandle(snap)
        found.sort(key=lambda item: (item["name"].lower(), item["pid"]))
        return found
    except Exception:
        return []


def collect_path_programs() -> Dict[str, Any]:
    """
    Inspects PATH entries (preserving exact names/non-ASCII chars) and enumerates
    all executable programs found in each existing PATH directory.
    """
    raw_path = os.environ.get("PATH", "")
    raw_entries = [e.strip().strip('"') for e in raw_path.split(os.pathsep) if e.strip()]

    key_tools: Dict[str, Optional[str]] = {}
    for tool in _KEY_CLI_TOOLS:
        key_tools[tool] = shutil.which(tool)

    seen_norm: set[str] = set()
    directories: List[Dict[str, Any]] = []
    unique_programs: set[str] = set()

    for entry in raw_entries:
        norm = os.path.normcase(os.path.normpath(entry))
        is_dup = norm in seen_norm
        seen_norm.add(norm)
        p = Path(entry)
        exists = p.is_dir()
        has_non_ascii = any(ord(ch) > 127 for ch in entry)
        progs: List[str] = []
        err = ""
        if exists and not is_dup:
            try:
                for child in os.scandir(p):
                    try:
                        if not child.is_file():
                            continue
                        ext = os.path.splitext(child.name)[1].lower()
                        if ext in _EXECUTABLE_EXTS:
                            progs.append(child.name)
                            unique_programs.add(child.name.lower())
                    except OSError:
                        continue
                progs.sort(key=str.lower)
            except OSError as exc:
                err = str(exc)

        directories.append({
            "path": entry,
            "exists": exists,
            "duplicate": is_dup,
            "non_ascii": has_non_ascii,
            "count": len(progs),
            "programs": progs,
            "error": err,
        })

    return {
        "key_tools": key_tools,
        "path_entries_count": len(raw_entries),
        "unique_executable_names_count": len(unique_programs),
        "directories": directories,
    }


def _get_disk_free_gb(target: Path) -> Optional[float]:
    try:
        p = target
        while not p.exists() and p.parent != p:
            p = p.parent
        usage = shutil.disk_usage(p)
        return round(usage.free / (1024 ** 3), 2)
    except Exception:
        return None


def _get_encoding_info() -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "fs_encoding": sys.getfilesystemencoding(),
        "default_encoding": sys.getdefaultencoding(),
        "preferred_encoding": locale.getpreferredencoding(False),
        "utf8_mode": bool(getattr(sys.flags, "utf8_mode", 0)),
    }
    if sys.platform == "win32":
        try:
            k32 = ctypes.windll.kernel32
            out["win_acp"] = int(k32.GetACP())
            out["win_oemcp"] = int(k32.GetOEMCP())
        except Exception:
            pass
    return out


def _sanitize_proxy_state(state: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Keeps full proxy topology/metrics/filters while ensuring no raw credentials slip through."""
    if not isinstance(state, dict):
        return {}
    safe: Dict[str, Any] = {}
    allowed_scalar = (
        "enabled", "is_running", "status", "country", "node_tag", "working_nodes",
        "healthy_nodes", "active_profile_id", "active_profile_name",
        "shared_profile_id", "shared_profile_name", "shared_port_enabled",
        "shared_port", "shared_port_active", "shared_country", "shared_node_tag",
        "is_syncing", "sync_mode", "direct", "http_proxy_url", "shared_proxy_url",
        "last_error", "host_country",
    )
    for k in allowed_scalar:
        if k in state:
            safe[k] = state[k]
    if isinstance(state.get("profiles"), list):
        safe_profs = []
        for p in state["profiles"]:
            if not isinstance(p, dict):
                continue
            safe_profs.append({
                k: p.get(k)
                for k in (
                    "id", "name", "source_type", "working_nodes", "healthy_nodes",
                    "ytm_clean_nodes", "best_speed_kbps", "last_synced_at",
                    "auto_refresh", "refresh_interval_min", "is_active",
                    "is_download", "is_shared", "filters", "sources_count",
                )
                if k in p
            })
        safe["profiles"] = safe_profs
    return safe


def _sanitize_cookie_state(state: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Keeps cookie status/source/browser paths while excluding actual cookie values."""
    if not isinstance(state, dict):
        return {}
    return {
        k: state.get(k)
        for k in (
            "is_ready", "status", "youtube_status", "total_count", "youtube_count",
            "auth_source", "has_webview_session", "pinned_browser", "pinned_profile",
            "pinned_exe_path", "last_error",
        )
        if k in state
    }


def collect_system_diagnostics(
    *,
    current_dir: Optional[str] = None,
    proxy_state: Optional[Dict[str, Any]] = None,
    cookie_state: Optional[Dict[str, Any]] = None,
    daemon_alive: Optional[bool] = None,
    app_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Collects full system, runtime, network, app state, and PATH diagnostics."""
    now_local = datetime.datetime.now().astimezone()
    proj_root = get_project_root().resolve()
    local_app = get_local_appdata_dir().resolve()
    tmp_dir = get_app_tmp_dir().resolve()

    # Optional lazy queries (safe if modules unavailable)
    integration_info: Dict[str, Any] = {}
    try:
        from system.windows_integration import get_integration_info
        integration_info = get_integration_info()
    except Exception as exc:
        integration_info = {"error": str(exc)}

    ytdlp_state: Dict[str, Any] = {}
    try:
        from core.ytdlp_updater import get_ytdlp_state
        ytdlp_state = get_ytdlp_state()
    except Exception as exc:
        ytdlp_state = {"error": str(exc)}

    app_upd_state: Dict[str, Any] = {}
    try:
        from core.app_updater import get_app_update_state
        app_upd_state = get_app_update_state()
    except Exception as exc:
        app_upd_state = {"error": str(exc)}

    cfg = dict(app_config) if isinstance(app_config, dict) else {}
    if not cfg:
        try:
            from core.config import load_app_config
            cfg = load_app_config()
        except Exception:
            cfg = {}

    ports_to_check = [12211, 10808, 9090]
    if isinstance(proxy_state, dict):
        sp = proxy_state.get("shared_port")
        if isinstance(sp, int) and sp not in ports_to_check:
            ports_to_check.append(sp)

    env_proxy = {
        k: os.environ.get(k, "")
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy")
        if os.environ.get(k)
    }
    env_go = {
        k: os.environ.get(k, "")
        for k in ("GOGC", "GOMEMLIMIT", "GOMAXPROCS")
        if os.environ.get(k)
    }

    disk_targets: Dict[str, Optional[float]] = {
        "local_appdata_free_gb": _get_disk_free_gb(local_app),
        "project_root_free_gb": _get_disk_free_gb(proj_root),
    }
    if current_dir:
        disk_targets["current_dir_free_gb"] = _get_disk_free_gb(Path(current_dir))

    return {
        "generated_at_local": now_local.isoformat(),
        "generated_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "app": {
            "version": APP_VERSION,
            "run_mode": detect_run_mode(),
            "is_frozen": is_frozen(),
            "pid": os.getpid(),
            "daemon_alive": daemon_alive,
            "executable": sys.executable,
            "python_version": sys.version,
            "project_root": str(proj_root),
            "local_appdata_dir": str(local_app),
            "tmp_dir": str(tmp_dir),
            "current_download_dir": current_dir or "",
            "webview2_version": _get_webview2_version(),
            "ytdlp_state": ytdlp_state,
            "app_update_state": app_upd_state,
            "integration": integration_info,
            "config": cfg,
        },
        "system": {
            "os": _get_windows_os_details(),
            "cpu_count": os.cpu_count(),
            "memory": _get_memory_info(),
            "disks": disk_targets,
            "encoding": _get_encoding_info(),
            "identity_and_paths": {
                "USERNAME": os.environ.get("USERNAME", ""),
                "USERDOMAIN": os.environ.get("USERDOMAIN", ""),
                "COMPUTERNAME": os.environ.get("COMPUTERNAME", ""),
                "USERPROFILE": os.environ.get("USERPROFILE", ""),
                "LOCALAPPDATA": os.environ.get("LOCALAPPDATA", ""),
                "APPDATA": os.environ.get("APPDATA", ""),
                "TEMP": os.environ.get("TEMP", ""),
                "TMP": os.environ.get("TMP", ""),
                "SystemRoot": os.environ.get("SystemRoot", ""),
            },
            "go_env": env_go,
        },
        "network": {
            "windows_system_proxy": _get_windows_system_proxy(),
            "env_proxy": env_proxy,
            "local_ports_open": {str(p): _check_local_port(p) for p in ports_to_check},
            "proxy_state": _sanitize_proxy_state(proxy_state),
            "cookie_state": _sanitize_cookie_state(cookie_state),
        },
        "relevant_processes": _get_relevant_running_processes(),
        "path_programs": collect_path_programs(),
    }


def format_diagnostics_report(diag: Dict[str, Any]) -> str:
    """Renders collected diagnostics into a clean, readable plain-text report."""
    lines: List[str] = []
    app = diag.get("app") or {}
    sys_info = diag.get("system") or {}
    os_info = sys_info.get("os") or {}
    mem = sys_info.get("memory") or {}
    enc = sys_info.get("encoding") or {}
    ident = sys_info.get("identity_and_paths") or {}
    net = diag.get("network") or {}
    path_info = diag.get("path_programs") or {}

    lines.append("=" * 72)
    lines.append(f"yt-dlp-wrapper v{app.get('version', '?')} — DIAGNOSTICS REPORT")
    lines.append(f"Generated (local): {diag.get('generated_at_local', '')}")
    lines.append(f"Generated (UTC):   {diag.get('generated_at_utc', '')}")
    lines.append("=" * 72)

    lines.append("\n[1. APPLICATION & RUNTIME]")
    lines.append(f"Version:         {app.get('version')} (mode={app.get('run_mode')}, frozen={app.get('is_frozen')})")
    lines.append(f"PID / Daemon:    pid={app.get('pid')}, daemon_alive={app.get('daemon_alive')}")
    lines.append(f"Executable:      {app.get('executable')}")
    lines.append(f"Python:          {str(app.get('python_version') or '').splitlines()[0]}")
    lines.append(f"Project root:    {app.get('project_root')}")
    lines.append(f"LocalAppData:    {app.get('local_appdata_dir')}")
    lines.append(f"Temp/Logs dir:   {app.get('tmp_dir')}")
    lines.append(f"Download dir:    {app.get('current_download_dir')}")
    lines.append(f"WebView2:        {app.get('webview2_version')}")
    lines.append(f"Integration:     {json.dumps(app.get('integration'), ensure_ascii=False)}")
    lines.append(f"yt-dlp state:    {json.dumps(app.get('ytdlp_state'), ensure_ascii=False)}")
    lines.append(f"AppUpdate state: {json.dumps(app.get('app_update_state'), ensure_ascii=False)}")
    lines.append(f"App config:      {json.dumps(app.get('config'), ensure_ascii=False)}")

    lines.append("\n[2. SYSTEM, IDENTITY & HARDWARE]")
    lines.append(f"OS:              {os_info.get('product_name') or os_info.get('platform')} {os_info.get('display_version', '')} (build {os_info.get('current_build', '?')}.{os_info.get('ubr', '?')}, {os_info.get('arch', '?')})")
    lines.append(f"Platform:        {os_info.get('platform')}")
    lines.append(f"CPU:             {os_info.get('cpu_name') or '?'} (logical={sys_info.get('cpu_count')})")
    if mem:
        lines.append(f"RAM:             {mem.get('avail_ram_mb')} MB free / {mem.get('total_ram_mb')} MB total ({mem.get('memory_load_pct')}% used)")
    lines.append(f"Disks free (GB): {json.dumps(sys_info.get('disks'), ensure_ascii=False)}")
    lines.append(f"Encodings:       {json.dumps(enc, ensure_ascii=False)}")
    lines.append(f"Go env:          {json.dumps(sys_info.get('go_env'), ensure_ascii=False)}")
    for k, v in ident.items():
        non_ascii_mark = " [NON-ASCII]" if any(ord(ch) > 127 for ch in str(v)) else ""
        lines.append(f"  {k:14s}= {v}{non_ascii_mark}")

    lines.append("\n[3. NETWORK, PROXY & COOKIES]")
    lines.append(f"Win SystemProxy: {json.dumps(net.get('windows_system_proxy'), ensure_ascii=False)}")
    lines.append(f"Env Proxy:       {json.dumps(net.get('env_proxy'), ensure_ascii=False)}")
    lines.append(f"Local Ports:     {json.dumps(net.get('local_ports_open'), ensure_ascii=False)}")
    lines.append(f"Cookie State:    {json.dumps(net.get('cookie_state'), ensure_ascii=False)}")
    lines.append("Proxy State:")
    lines.append(json.dumps(net.get("proxy_state"), ensure_ascii=False, indent=2))

    procs = diag.get("relevant_processes") or []
    lines.append(f"\n[4. RELEVANT RUNNING PROCESSES ({len(procs)})]")
    for pr in procs:
        lines.append(f"  {pr.get('name'):28s} pid={pr.get('pid'):<7} ppid={pr.get('ppid'):<7} threads={pr.get('threads')}")

    lines.append("\n[5. KEY CLI TOOLS IN PATH]")
    for tool, resolved in (path_info.get("key_tools") or {}).items():
        lines.append(f"  {tool:12s}: {resolved or 'NOT FOUND'}")

    dirs = path_info.get("directories") or []
    lines.append(
        f"\n[6. PATH ENTRIES ({path_info.get('path_entries_count', 0)}) & "
        f"EXECUTABLES ({path_info.get('unique_executable_names_count', 0)} unique)]"
    )
    for d in dirs:
        flags: List[str] = []
        flags.append("OK" if d.get("exists") else "MISSING")
        if d.get("duplicate"):
            flags.append("DUP")
        if d.get("non_ascii"):
            flags.append("NON-ASCII")
        if d.get("error"):
            flags.append(f"ERR:{d['error']}")
        lines.append(f"\n  [{', '.join(flags)}] {d.get('path')} ({d.get('count', 0)} exe/cmd/bat/ps1)")
        progs = d.get("programs") or []
        if progs:
            # Wrap neatly at ~100 chars per line for compact readability
            row = "    "
            for name in progs:
                if len(row) + len(name) + 2 > 104 and row.strip():
                    lines.append(row.rstrip(", "))
                    row = "    "
                row += name + ", "
            if row.strip():
                lines.append(row.rstrip(", "))

    return "\n".join(lines) + "\n"


def _collect_log_files(tmp_dir: Path, project_root: Path) -> List[Tuple[Path, str]]:
    """Finds all existing runtime log files to include in the archive."""
    files: List[Tuple[Path, str]] = []
    seen: set[Path] = set()
    if tmp_dir.is_dir():
        for p in sorted(tmp_dir.iterdir(), key=lambda x: x.name.lower()):
            if not p.is_file():
                continue
            low = p.name.lower()
            if (
                low.endswith(".log")
                or ".log." in low
            ):
                rp = p.resolve()
                if rp not in seen:
                    seen.add(rp)
                    files.append((rp, f"logs/{p.name}"))

    crash_log = project_root / "crash.log"
    if crash_log.is_file():
        rp = crash_log.resolve()
        if rp not in seen:
            files.append((rp, "logs/crash.log"))
    return files


def _cleanup_old_diagnostic_zips(out_dir: Path, keep_name: str) -> None:
    try:
        for p in out_dir.glob("yt-dlp-wrapper-logs-*.zip"):
            if p.name != keep_name and p.is_file():
                try:
                    p.unlink()
                except OSError:
                    pass
    except Exception:
        pass


def build_diagnostics_bundle(
    *,
    output_dir: Optional[Path] = None,
    current_dir: Optional[str] = None,
    proxy_state: Optional[Dict[str, Any]] = None,
    cookie_state: Optional[Dict[str, Any]] = None,
    daemon_alive: Optional[bool] = None,
    app_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Collects all logs + full system & PATH diagnostics into a maximally compressed ZIP archive
    (ZIP_LZMA, falling back to ZIP_DEFLATED level 9 if lzma is unavailable).
    """
    tmp_dir = get_app_tmp_dir()
    target_dir = Path(output_dir) if output_dir is not None else tmp_dir
    target_dir.mkdir(parents=True, exist_ok=True)

    # Flush active logging handlers before snapshotting log files
    for h in logging.getLogger().handlers:
        try:
            h.flush()
        except Exception:
            pass

    diag = collect_system_diagnostics(
        current_dir=current_dir,
        proxy_state=proxy_state,
        cookie_state=cookie_state,
        daemon_alive=daemon_alive,
        app_config=app_config,
    )
    report_bytes = format_diagnostics_report(diag).encode("utf-8")
    diag_json_bytes = json.dumps(diag, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    log_files = _collect_log_files(tmp_dir, get_project_root())

    ts_tag = time.strftime("%Y%m%d-%H%M%S")
    zip_name = f"yt-dlp-wrapper-logs-v{APP_VERSION}-{ts_tag}.zip"
    zip_path = (target_dir / zip_name).resolve()

    # Prefer LZMA for maximum compression of repetitive text logs; fall back to DEFLATE level 9
    try:
        import lzma  # noqa: F401
        zip_kw: Dict[str, Any] = {"compression": zipfile.ZIP_LZMA}
        method_name = "LZMA"
    except Exception:
        zip_kw = {"compression": zipfile.ZIP_DEFLATED, "compresslevel": 9}
        method_name = "DEFLATE-9"

    raw_bytes = len(report_bytes) + len(diag_json_bytes)
    included: List[str] = ["system_info.txt", "system_info.json"]

    with zipfile.ZipFile(zip_path, "w", **zip_kw) as zf:
        zf.writestr("system_info.txt", report_bytes)
        zf.writestr("system_info.json", diag_json_bytes)
        for src_path, arc_name in log_files:
            try:
                data = src_path.read_bytes()
                raw_bytes += len(data)
                zf.writestr(arc_name, data)
                included.append(arc_name)
            except OSError:
                continue

    _cleanup_old_diagnostic_zips(target_dir, keep_name=zip_name)

    size_bytes = zip_path.stat().st_size if zip_path.is_file() else 0
    return {
        "success": True,
        "filepath": str(zip_path),
        "filename": zip_name,
        "size_bytes": int(size_bytes),
        "raw_bytes": int(raw_bytes),
        "compression": method_name,
        "file_count": len(included),
        "files": included,
    }
