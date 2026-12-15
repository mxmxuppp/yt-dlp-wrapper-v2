# -*- coding: utf-8 -*-
"""
auth/cookhook.py
Safe, seamless YouTube / YouTube Music cookie subsystem:
1. Primary mode: Built-in isolated Edge WebView2 session (%LOCALAPPDATA%\\yt-dlp-wrapper\\yt_session)
   - One-click login routed through ProxyManager, silent background auto-refresh, zero browser impact.
2. Browser import mode (zero shortcut patching, zero NTFS junctions, zero UAC):
   - Firefox / Gecko: shadow copy of cookies.sqlite (+ WAL/SHM) with SQLITE_BUSY retries.
   - Chromium (Chrome, Edge, Brave, Helium, Yandex, Opera, Vivaldi, etc.):
     copies ONLY Local State + Network/Cookies into a temporary directory and runs
     --headless=new on a free localhost port (WITHOUT --remote-allow-origins=*).
     Works cleanly with both v10 DPAPI and Chrome 127+ v20 App-Bound Encryption.
     If the browser is open and locks Cookies, supports graceful WM_CLOSE + instant copy +
     automatic relaunch with --restore-last-session (preserving all tabs).
3. Legacy cleanup: safely reverts any old v2.1/v2.2 patched shortcuts / registry handlers /
   reverse 'User Data Real' junctions once the browser is closed.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

if sys.platform.startswith("win"):
    import ctypes
    from ctypes import wintypes
    import winreg

from auth.cookie_manager import (
    COOKIES_SECTION,
    store_encrypted_netscape,
)
from auth.webview_session import (
    clear_webview_session,
    has_webview_session,
    run_webview_auth_subprocess,
)
from core.process_utils import register_pid, unregister_pid, terminate_process_tree
from core.registry_store import RegistryStore, get_registry_store

PINNED_SECTION = r"Cookies\PinnedBrowser"
SHORTCUT_BACKUPS_SECTION = r"CookHook\ShortcutBackups"
CDP_JUNCTIONS_SECTION = r"CookHook\CdpJunctions"

CDP_DEFAULT_PORT = 9222
CDP_PORT_RANGE = range(9222, 9231)

ALLOWED_BASE_DOMAINS = (
    "youtube.com",
    "google.com",
)
# Kept for backwards compatibility with existing imports/tests
ALLOWED_DOMAINS = [
    "youtube.com",
    ".youtube.com",
    "music.youtube.com",
    ".music.youtube.com",
    "www.youtube.com",
    "google.com",
    ".google.com",
]

BLOCKED_COOKIE_NAMES = {
    "ACCOUNT_CHOOSER",
    "LSID",
}

GOOGLE_AUTH_COOKIE_NAMES = {
    "SID",
    "HSID",
    "SSID",
    "APISID",
    "SAPISID",
    "__Secure-1PSID",
    "__Secure-3PSID",
    "__Secure-1PAPISID",
    "__Secure-3PAPISID",
    "__Secure-1PSIDTS",
    "__Secure-3PSIDTS",
    "__Secure-1PSIDRTS",
    "__Secure-3PSIDRTS",
    "__Secure-1PSIDCC",
    "__Secure-3PSIDCC",
    "LOGIN_INFO",
}

CHROMIUM_EXE_NAMES = {
    "chrome.exe",
    "msedge.exe",
    "brave.exe",
    "browser.exe",
    "opera.exe",
    "vivaldi.exe",
    "chromium.exe",
    "helium.exe",
    "thorium.exe",
    "sidekick.exe",
    "supermium.exe",
    "centbrowser.exe",
}

GECKO_EXE_NAMES = {
    "firefox.exe",
    "waterfox.exe",
    "floorp.exe",
    "librewolf.exe",
    "palemoon.exe",
    "zen.exe",
}

CHROMIUM_DIR_MARKERS = {"resources.pak", "icudtl.dat", "chrome.dll", "v8_context_snapshot.bin"}
GECKO_DIR_MARKERS = {"xul.dll", "omni.ja", "nss3.dll", "application.ini"}


class CookhookEventType:
    STEP_START = "step_start"
    STEP_SUCCESS = "step_success"
    STEP_WARNING = "step_warning"
    STEP_ERROR = "step_error"
    PROGRESS = "progress"
    ACCOUNT_INFO = "account_info"


@dataclass
class CookhookEvent:
    event_type: str
    message: str
    data: Optional[Dict[str, Any]] = None


@dataclass
class AccountProfile:
    platform: str = "youtube"
    authenticated: bool = False
    name: Optional[str] = None
    handle: Optional[str] = None
    email: Optional[str] = None
    is_premium: bool = False
    avatar_url: Optional[str] = None
    extra_info: Dict[str, Any] = field(default_factory=dict)

    def to_summary_str(self) -> str:
        if not self.authenticated:
            reason = (self.extra_info or {}).get("reason")
            if reason == "network_error":
                return "Не удалось проверить (ошибка сети)"
            return "Не авторизован / сессия истекла"
        parts = []
        if self.name:
            parts.append(self.name)
        if self.handle:
            parts.append(f"({self.handle})")
        if self.is_premium:
            parts.append("[Premium]")
        return " ".join(parts) if parts else "Авторизован"


@dataclass
class BrowserProfileEntry:
    browser_name: str
    engine: str
    exe_path: Path
    is_portable: bool
    is_running: bool
    profile_name: str
    profile_path: Path
    profile_dir_name: str = ""
    profile_display_name: str = ""
    cdp_port: Optional[int] = None
    pids: List[int] = field(default_factory=list)

    def __post_init__(self):
        if not self.profile_dir_name:
            self.profile_dir_name = self.profile_name
        if not self.profile_display_name:
            self.profile_display_name = self.profile_name

    @property
    def display_title(self) -> str:
        label = self.profile_display_name or self.profile_name
        run_info = " [открыт]" if self.is_running else ""
        portab = " [Portable]" if self.is_portable else ""
        return f"{self.browser_name} ({label}){portab}{run_info}"


@dataclass
class CookhookResult:
    success: bool
    status: str
    total_cookies: int = 0
    youtube_cookies: int = 0
    raw_netscape: str = ""
    browser_used: Optional[str] = None
    auth_source: str = "browser"
    account_yt: Optional[AccountProfile] = None
    error: Optional[str] = None
    error_code: Optional[str] = None


# ==============================================================================
# Process, Window & Browser Scanner
# ==============================================================================

if sys.platform.startswith("win"):
    class PROCESSENTRY32W(ctypes.Structure):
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
            ("szExeFile", ctypes.c_wchar * 260),
        ]


def get_pids_with_windows() -> Set[int]:
    if sys.platform != "win32":
        return set()
    user32 = ctypes.windll.user32
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    pids: Set[int] = set()

    def check_window_exists(hwnd):
        if user32.GetParent(hwnd) != 0 or user32.GetWindow(hwnd, 4) != 0:
            return False
        if user32.IsIconic(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        return ((rect.right - rect.left) > 100 and (rect.bottom - rect.top) > 100) or length > 0

    def enum_cb(hwnd, lparam):
        if check_window_exists(hwnd):
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value:
                pids.add(pid.value)
        return True

    cb = WNDENUMPROC(enum_cb)
    hdesk = user32.OpenDesktopW("default", 0, False, 0x0100)
    if hdesk:
        try:
            user32.EnumDesktopWindows(hdesk, cb, 0)
        finally:
            user32.CloseDesktop(hdesk)
    else:
        user32.EnumWindows(cb, 0)
    return pids


def get_browser_display_name(path_str: str, exe_name: str) -> str:
    lower_p = path_str.lower()
    lower_exe = exe_name.lower()
    if "helium" in lower_p or "helium" in lower_exe:
        return "Helium Browser"
    if "opera gx" in lower_p:
        return "Opera GX"
    if "opera" in lower_p:
        return "Opera"
    if "brave" in lower_p or lower_exe == "brave.exe":
        return "Brave Browser"
    if "edge" in lower_p or lower_exe == "msedge.exe":
        return "Microsoft Edge"
    if "yandex" in lower_p or "browser.exe" in lower_exe:
        return "Yandex Browser"
    if "vivaldi" in lower_p:
        return "Vivaldi"
    if "chrome" in lower_p and "chrome" in lower_exe:
        return "Google Chrome"
    if "zen" in lower_p or lower_exe == "zen.exe":
        return "Zen Browser"
    if "waterfox" in lower_p:
        return "Waterfox"
    if "floorp" in lower_p:
        return "Floorp"
    if "librewolf" in lower_p:
        return "LibreWolf"
    if "firefox" in lower_p:
        return "Mozilla Firefox"
    if "supermium" in lower_p:
        return "Supermium"
    if "thorium" in lower_p:
        return "Thorium"
    if "chromium" in lower_p:
        return "Chromium"
    return exe_name.replace(".exe", "").capitalize()


def detect_engine_by_directory(exe_dir: Path) -> Optional[str]:
    if not exe_dir.is_dir():
        return None
    try:
        files = {f.name.lower() for f in exe_dir.iterdir() if f.is_file()}
        if files & CHROMIUM_DIR_MARKERS:
            return "chromium"
        if files & GECKO_DIR_MARKERS:
            return "gecko"
        for sub in ("App/Firefox64", "App/Firefox", "App/Default/profile"):
            sub_p = exe_dir / sub
            if sub_p.is_dir():
                sub_files = {f.name.lower() for f in sub_p.iterdir() if f.is_file()}
                if sub_files & GECKO_DIR_MARKERS:
                    return "gecko"
    except Exception:
        pass
    return None


def _is_gecko_exe(exe_path: Path) -> bool:
    exe_lower = exe_path.name.lower()
    if exe_lower in GECKO_EXE_NAMES:
        return True
    if any(k in exe_lower for k in ("firefox", "waterfox", "floorp", "librewolf", "palemoon", "zen")):
        return True
    return detect_engine_by_directory(exe_path.parent) == "gecko"


def get_available_windows_drives() -> List[str]:
    if sys.platform != "win32":
        return ["/"]
    drives = []
    k32 = ctypes.windll.kernel32
    bitmask = k32.GetLogicalDrives()
    for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        if bitmask & 1:
            drive_str = f"{letter}:\\"
            try:
                dtype = k32.GetDriveTypeW(drive_str)
                if dtype in (2, 3) and os.path.exists(drive_str):
                    drives.append(drive_str)
            except Exception:
                pass
        bitmask >>= 1
    return drives


def find_chromium_profiles(user_data_dir: Path) -> List[Tuple[str, str, Path]]:
    profiles: List[Tuple[str, str, Path]] = []
    if not user_data_dir.is_dir():
        return profiles
    local_state_file = user_data_dir / "Local State"
    profile_names_map: Dict[str, str] = {}
    if local_state_file.is_file():
        try:
            state_data = json.loads(local_state_file.read_text(encoding="utf-8", errors="ignore"))
            info_cache = state_data.get("profile", {}).get("info_cache", {})
            for prof_dir, prof_info in info_cache.items():
                label = prof_info.get("name") or prof_info.get("user_name") or prof_dir
                profile_names_map[prof_dir] = label
        except Exception:
            pass
    try:
        for child in user_data_dir.iterdir():
            if child.is_dir() and (child.name == "Default" or child.name.startswith("Profile ")):
                profiles.append((profile_names_map.get(child.name, child.name), child.name, child))
    except Exception:
        pass
    # Opera / Opera GX store Network/Cookies directly inside Opera Stable / Opera GX Stable
    if not profiles and ((user_data_dir / "Network" / "Cookies").exists() or (user_data_dir / "Cookies").exists()):
        profiles.append(("Default", "Default", user_data_dir))
    return profiles


def find_gecko_profiles(gecko_app_dir: Path) -> List[Tuple[str, str, Path]]:
    profiles: List[Tuple[str, str, Path]] = []
    if not gecko_app_dir.is_dir():
        return profiles
    if (gecko_app_dir / "cookies.sqlite").is_file():
        profiles.append(("Default (Portable)", "profile", gecko_app_dir))
        return profiles
    ini_file = gecko_app_dir / "profiles.ini"
    if not ini_file.is_file():
        return profiles
    try:
        import configparser
        cfg = configparser.RawConfigParser()
        cfg.read(str(ini_file), encoding="utf-8")
        for sec in cfg.sections():
            if sec.lower().startswith("profile") or sec.lower().startswith("install"):
                p_name = cfg.get(sec, "Name", fallback=sec)
                is_rel = cfg.get(sec, "IsRelative", fallback="1") == "1"
                p_path = cfg.get(sec, "Path", fallback=None)
                if p_path:
                    full_p = (gecko_app_dir / p_path) if is_rel else Path(p_path)
                    if full_p.is_dir() and (full_p / "cookies.sqlite").is_file():
                        profiles.append((p_name, full_p.name, full_p))
    except Exception:
        pass
    return profiles


def scan_running_processes_info() -> Dict[Path, Dict[str, Any]]:
    if sys.platform != "win32":
        return {}
    k32 = ctypes.windll.kernel32
    pids_with_windows = get_pids_with_windows()
    h = k32.CreateToolhelp32Snapshot(2, 0)
    if h == -1:
        return {}
    pe = PROCESSENTRY32W()
    pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
    found_map: Dict[Path, Dict[str, Any]] = {}
    target_exes = CHROMIUM_EXE_NAMES | GECKO_EXE_NAMES
    try:
        if k32.Process32FirstW(h, ctypes.byref(pe)):
            while True:
                exe = pe.szExeFile.lower()
                if exe in target_exes:
                    pid = pe.th32ProcessID
                    h_proc = k32.OpenProcess(0x1000, False, pid)
                    if h_proc:
                        try:
                            buf = ctypes.create_unicode_buffer(1024)
                            size = wintypes.DWORD(1024)
                            if k32.QueryFullProcessImageNameW(h_proc, 0, buf, ctypes.byref(size)):
                                full_path = Path(buf.value).resolve()
                                if full_path not in found_map:
                                    found_map[full_path] = {"exe": exe, "pids": set(), "has_window": False}
                                found_map[full_path]["pids"].add(pid)
                                if pid in pids_with_windows:
                                    found_map[full_path]["has_window"] = True
                        finally:
                            k32.CloseHandle(h_proc)
                if not k32.Process32NextW(h, ctypes.byref(pe)):
                    break
    finally:
        k32.CloseHandle(h)
    return found_map


def is_browser_exe_running(exe_path: Path) -> bool:
    try:
        resolved = exe_path.resolve()
    except Exception:
        resolved = exe_path
    running = scan_running_processes_info()
    return resolved in running


def graceful_close_browser_windows(exe_path: Path, wait_s: float = 6.0) -> bool:
    """
    Sends WM_CLOSE to all top-level windows belonging to exe_path so the browser saves
    open tabs and cleanly releases Network/Cookies without triggering a crash dialog.
    Never calls TerminateProcess on the user's real browser.
    """
    if sys.platform != "win32":
        return not is_browser_exe_running(exe_path)
    try:
        resolved = exe_path.resolve()
    except Exception:
        resolved = exe_path
    running = scan_running_processes_info()
    info = running.get(resolved)
    if not info:
        return True

    target_pids = set(info.get("pids", []))
    user32 = ctypes.windll.user32
    WM_CLOSE = 0x0010
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _close_cb(hwnd, lparam):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in target_pids and user32.GetParent(hwnd) == 0:
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        return True

    cb = WNDENUMPROC(_close_cb)
    user32.EnumWindows(cb, 0)

    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if not is_browser_exe_running(resolved):
            time.sleep(0.25)
            return True
        time.sleep(0.15)
    return not is_browser_exe_running(resolved)


def relaunch_browser_restore_session(exe_path: Path) -> bool:
    """Relaunches the user's browser detached with --restore-last-session after a brief cookie snapshot."""
    if not exe_path.is_file():
        return False
    try:
        flags = (0x00000200 | 0x00000008) if sys.platform == "win32" else 0  # CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS
        subprocess.Popen(
            [str(exe_path), "--restore-last-session"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=flags,
        )
        return True
    except Exception:
        return False


def get_listening_tcp_ports() -> Optional[Set[int]]:
    """Returns all TCP ports currently in LISTEN state via Win32 iphlpapi (~0.5ms)."""
    if sys.platform != "win32":
        return None
    try:
        class MIB_TCPROW_OWNER_PID(ctypes.Structure):
            _fields_ = [
                ("dwState", wintypes.DWORD),
                ("dwLocalAddr", wintypes.DWORD),
                ("dwLocalPort", wintypes.DWORD),
                ("dwRemoteAddr", wintypes.DWORD),
                ("dwRemotePort", wintypes.DWORD),
                ("dwOwningPid", wintypes.DWORD),
            ]
        iphlpapi = ctypes.windll.iphlpapi
        size = wintypes.DWORD(0)
        iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, 2, 5, 0)
        if size.value <= 0:
            return set()
        buf = ctypes.create_string_buffer(size.value)
        if iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False, 2, 5, 0) != 0:
            return None
        num_entries = ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD)).contents.value
        row_size = ctypes.sizeof(MIB_TCPROW_OWNER_PID)
        offset = ctypes.sizeof(wintypes.DWORD)
        ports: Set[int] = set()
        for _ in range(num_entries):
            row = MIB_TCPROW_OWNER_PID.from_buffer_copy(buf[offset:offset + row_size])
            offset += row_size
            if row.dwState == 2:
                local_port = ((row.dwLocalPort & 0xFF) << 8) | ((row.dwLocalPort >> 8) & 0xFF)
                ports.add(local_port)
        return ports
    except Exception:
        return None


def get_pid_for_port(port: int) -> Optional[int]:
    if sys.platform != "win32":
        return None
    try:
        class MIB_TCPROW_OWNER_PID(ctypes.Structure):
            _fields_ = [
                ("dwState", wintypes.DWORD),
                ("dwLocalAddr", wintypes.DWORD),
                ("dwLocalPort", wintypes.DWORD),
                ("dwRemoteAddr", wintypes.DWORD),
                ("dwRemotePort", wintypes.DWORD),
                ("dwOwningPid", wintypes.DWORD),
            ]
        iphlpapi = ctypes.windll.iphlpapi
        size = wintypes.DWORD(0)
        iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, 2, 5, 0)
        buf = ctypes.create_string_buffer(size.value)
        if iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False, 2, 5, 0) != 0:
            return None
        num_entries = ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD)).contents.value
        row_size = ctypes.sizeof(MIB_TCPROW_OWNER_PID)
        offset = ctypes.sizeof(wintypes.DWORD)
        for _ in range(num_entries):
            row = MIB_TCPROW_OWNER_PID.from_buffer_copy(buf[offset:offset + row_size])
            offset += row_size
            local_port = ((row.dwLocalPort & 0xFF) << 8) | ((row.dwLocalPort >> 8) & 0xFF)
            if local_port == port and row.dwState == 2:
                return row.dwOwningPid
    except Exception:
        pass
    return None


def get_exe_for_pid(pid: int) -> Optional[Path]:
    if sys.platform != "win32" or not pid:
        return None
    k32 = ctypes.windll.kernel32
    h_proc = k32.OpenProcess(0x1000, False, pid)
    if not h_proc:
        return None
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        if k32.QueryFullProcessImageNameW(h_proc, 0, buf, ctypes.byref(size)):
            return Path(buf.value).resolve()
    finally:
        k32.CloseHandle(h_proc)
    return None


def find_free_port(start_port: int = 9231, max_port: int = 9280) -> int:
    import socket
    for p in range(start_port, max_port):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.1)
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    return start_port


def check_cdp_port(host: str = "127.0.0.1", port: int = CDP_DEFAULT_PORT, timeout: float = 0.5) -> Tuple[bool, Optional[dict]]:
    url = f"http://{host}:{port}/json/version"
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(urllib.request.Request(url), timeout=timeout) as resp:
            if resp.status == 200:
                return True, json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        pass
    return False, None


def ping_cdp_port(port: int = CDP_DEFAULT_PORT, host: str = "127.0.0.1", timeout: float = 0.5) -> bool:
    opened, _ = check_cdp_port(host=host, port=port, timeout=timeout)
    return opened


def check_cdp_status(host: str = "127.0.0.1", port_range=CDP_PORT_RANGE) -> Tuple[bool, Optional[int], Optional[dict]]:
    listening: Optional[Set[int]] = None
    if host in ("127.0.0.1", "localhost"):
        listening = get_listening_tcp_ports()
    for p in port_range:
        if listening is not None and p not in listening:
            continue
        opened, data = check_cdp_port(host=host, port=p)
        if opened and data:
            return True, p, data
    return False, None, None


def find_cdp_port_for_exe(exe_path: Path, pids: Optional[List[int]] = None) -> Tuple[Optional[int], Optional[dict]]:
    """Checks ALL listening ports in CDP_PORT_RANGE for one specifically owned by exe_path."""
    listening = get_listening_tcp_ports()
    try:
        resolved = exe_path.resolve()
    except Exception:
        resolved = exe_path
    pid_set = set(pids or [])
    for p in CDP_PORT_RANGE:
        if listening is not None and p not in listening:
            continue
        owner_pid = get_pid_for_port(p)
        if owner_pid and (owner_pid in pid_set or get_exe_for_pid(owner_pid) == resolved):
            opened, data = check_cdp_port(port=p)
            if opened and data:
                return p, data
    return None, None


def resolve_chromium_user_data_dir(exe_path: Path) -> Optional[Path]:
    """Resolves the primary Chromium User Data directory for a given browser executable."""
    if _is_gecko_exe(exe_path):
        return None
    exe_dir = exe_path.parent
    exe_name = exe_path.name.lower()
    lower_full = str(exe_path).lower()
    local_app = os.environ.get("LOCALAPPDATA", "")
    roaming_app = os.environ.get("APPDATA", "")

    candidates: List[Path] = [
        exe_dir.parent / "Data" / "profile",
        exe_dir / "Data" / "profile",
        exe_dir.parent / "User Data",
        exe_dir / "User Data",
    ]
    if "helium" in lower_full and local_app:
        candidates.append(Path(local_app) / "imput" / "Helium" / "User Data")
    elif "brave" in lower_full or exe_name == "brave.exe":
        if local_app:
            candidates.append(Path(local_app) / "BraveSoftware" / "Brave-Browser" / "User Data")
    elif "edge" in lower_full or exe_name == "msedge.exe":
        if local_app:
            candidates.append(Path(local_app) / "Microsoft" / "Edge" / "User Data")
    elif "vivaldi" in lower_full or exe_name == "vivaldi.exe":
        if local_app:
            candidates.append(Path(local_app) / "Vivaldi" / "User Data")
    elif "yandex" in lower_full or exe_name == "browser.exe":
        if local_app:
            candidates.append(Path(local_app) / "Yandex" / "YandexBrowser" / "User Data")
    elif "opera gx" in lower_full and roaming_app:
        candidates.append(Path(roaming_app) / "Opera Software" / "Opera GX Stable")
    elif "opera" in lower_full and roaming_app:
        candidates.append(Path(roaming_app) / "Opera Software" / "Opera Stable")
    elif "thorium" in lower_full and local_app:
        candidates.append(Path(local_app) / "Thorium" / "User Data")
    elif "supermium" in lower_full and local_app:
        candidates.append(Path(local_app) / "Supermium" / "User Data")
    elif "chromium" in lower_full and local_app:
        candidates.append(Path(local_app) / "Chromium" / "User Data")
    elif "chrome" in exe_name and local_app:
        candidates.append(Path(local_app) / "Google" / "Chrome" / "User Data")

    for cand in candidates:
        real_cand = cand.with_name(f"{cand.name} Real")
        if cand.exists() or _is_reparse_point(cand) or real_cand.is_dir():
            return cand
    return None


def scan_all_browser_profiles() -> List[BrowserProfileEntry]:
    results: List[BrowserProfileEntry] = []
    seen_combinations: Set[Tuple[str, str]] = set()
    running_info = scan_running_processes_info()

    registered_exes: Set[Path] = set()
    if sys.platform == "win32":
        for hkey in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for exe_cand in CHROMIUM_EXE_NAMES | GECKO_EXE_NAMES:
                try:
                    with winreg.OpenKey(hkey, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_cand}") as k:
                        val, _ = winreg.QueryValueEx(k, "")
                        if val:
                            p = Path(val.strip().strip('"')).resolve()
                            if p.is_file():
                                registered_exes.add(p)
                except OSError:
                    pass

    local_app = os.environ.get("LOCALAPPDATA", "")
    prog_files = os.environ.get("PROGRAMFILES", "")
    prog_x86 = os.environ.get("PROGRAMFILES(X86)", "")
    standard_candidates = [
        Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(prog_files) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(prog_x86) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(local_app) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
        Path(prog_files) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
        Path(prog_x86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(prog_files) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(local_app) / "imput" / "Helium" / "Application" / "chrome.exe",
        Path(local_app) / "Yandex" / "YandexBrowser" / "Application" / "browser.exe",
        Path(prog_files) / "Mozilla Firefox" / "firefox.exe",
        Path(prog_x86) / "Mozilla Firefox" / "firefox.exe",
        Path(prog_files) / "Zen Browser" / "zen.exe",
        Path(local_app) / "Programs" / "Opera" / "opera.exe",
        Path(local_app) / "Programs" / "Opera GX" / "opera.exe",
        Path(local_app) / "Vivaldi" / "Application" / "vivaldi.exe",
    ]
    for sc in standard_candidates:
        if sc.is_file():
            registered_exes.add(sc.resolve())

    # Scan only dedicated portable browser roots (avoid Downloads/Desktop installers)
    portable_roots = []
    for d in get_available_windows_drives():
        portable_roots.extend([Path(d) / "PortableApps", Path(d) / "Browsers"])
    portable_roots.append(Path.home() / "PortableApps")
    for root_p in portable_roots:
        if not root_p.is_dir():
            continue
        try:
            for item in root_p.iterdir():
                if not item.is_dir():
                    continue
                for sub_exe in item.glob("*.exe"):
                    if sub_exe.name.lower() in (CHROMIUM_EXE_NAMES | GECKO_EXE_NAMES) and detect_engine_by_directory(sub_exe.parent):
                        registered_exes.add(sub_exe.resolve())
        except Exception:
            pass

    all_target_exes = set(registered_exes) | set(running_info.keys())
    roaming_app = os.environ.get("APPDATA", "")

    for exe_path in all_target_exes:
        if not exe_path.is_file():
            continue
        exe_name = exe_path.name.lower()
        exe_dir = exe_path.parent
        engine = detect_engine_by_directory(exe_dir)
        if not engine:
            if _is_gecko_exe(exe_path):
                engine = "gecko"
            elif exe_name in CHROMIUM_EXE_NAMES:
                engine = "chromium"
            else:
                continue

        disp_name = get_browser_display_name(str(exe_path), exe_name)
        is_portab = "portable" in str(exe_path).lower() or (exe_dir.parent / "Data").is_dir() or (exe_dir / "Data").is_dir()
        run_state = running_info.get(exe_path, {})
        is_run = bool(run_state.get("has_window", False) or run_state.get("pids"))
        pids = list(run_state.get("pids", []))

        browser_cdp: Optional[int] = None
        if engine == "chromium" and is_run:
            browser_cdp, _ = find_cdp_port_for_exe(exe_path, pids=pids)

        profiles: List[Tuple[str, str, Path]] = []
        if engine == "chromium":
            ud = resolve_chromium_user_data_dir(exe_path)
            if ud is not None and ud.is_dir():
                profiles.extend(find_chromium_profiles(ud))
            if not profiles:
                continue
        else:
            gecko_candidates = [
                exe_dir / "Data" / "profile",
                exe_dir.parent / "Data" / "profile",
                exe_dir.parent.parent / "Data" / "profile",
                Path(roaming_app) / "Mozilla" / "Firefox",
                Path(roaming_app) / "zen",
                Path(roaming_app) / "Waterfox",
                Path(roaming_app) / "Floorp",
                Path(roaming_app) / "LibreWolf",
            ]
            for gd in gecko_candidates:
                if gd.is_dir():
                    profs = find_gecko_profiles(gd)
                    if profs:
                        profiles.extend(profs)
                        break
            if not profiles:
                continue

        for p_disp, p_dir, p_path in profiles:
            comb = (str(exe_path).lower(), p_dir.lower())
            if comb in seen_combinations:
                continue
            seen_combinations.add(comb)
            results.append(
                BrowserProfileEntry(
                    browser_name=disp_name,
                    engine=engine,
                    exe_path=exe_path,
                    is_portable=is_portab,
                    is_running=is_run,
                    profile_name=p_dir,
                    profile_dir_name=p_dir,
                    profile_display_name=p_disp,
                    profile_path=p_path,
                    cdp_port=browser_cdp,
                    pids=pids,
                )
            )

    results.sort(key=lambda b: (b.engine != "gecko", b.is_running, b.browser_name.lower()))
    return results


# ==============================================================================
# Safe Temp-Copy CDP (Zero Junctions, Zero --remote-allow-origins=*) & Gecko
# ==============================================================================

def fetch_cookies_via_cdp(ws_url: str, timeout: float = 7.0) -> List[dict]:
    try:
        import websocket
    except ImportError as exc:
        raise RuntimeError("Модуль websocket-client не установлен") from exc
    ws = websocket.create_connection(ws_url, timeout=timeout, suppress_origin=True)
    try:
        ws.send(json.dumps({"id": 1, "method": "Storage.getCookies"}))
        cookies: List[dict] = []
        t0 = time.time()
        while time.time() - t0 < timeout:
            msg = ws.recv()
            if not msg:
                continue
            res = json.loads(msg)
            if res.get("id") == 1:
                cookies = res.get("result", {}).get("cookies", [])
                break
        if not cookies:
            ws.send(json.dumps({"id": 2, "method": "Network.getAllCookies"}))
            t0 = time.time()
            while time.time() - t0 < timeout:
                msg = ws.recv()
                if not msg:
                    continue
                res = json.loads(msg)
                if res.get("id") == 2:
                    cookies = res.get("result", {}).get("cookies", [])
                    break
        return cookies
    finally:
        try:
            ws.close()
        except Exception:
            pass


def _copy_chromium_cookies_to_temp(
    profile_path: Path,
    profile_name: Optional[str] = None,
) -> Tuple[Optional[Path], Optional[str], Optional[str]]:
    """
    Copies ONLY Local State + Network/Cookies (+ journal/wal/shm) into a clean temp dir.
    Zero NTFS junctions, zero modification to the live browser profile.
    Returns (temp_user_data_dir, prof_dir_name, error_code).
    error_code == 'BROWSER_LOCKED' when the Cookies file is held open by a running browser.
    """
    p_path = Path(profile_path)
    if not p_path.is_dir():
        return None, None, "PROFILE_NOT_FOUND"

    # Opera stores Network/Cookies directly inside user_data (no Default subdir)
    has_direct_local_state = (p_path / "Local State").is_file()
    if has_direct_local_state and not (p_path.parent / "Local State").is_file():
        real_ud = p_path
        prof_dir = "Default"
    else:
        real_ud = p_path.parent
        prof_dir = profile_name or p_path.name

    src_net = p_path / "Network"
    src_cookies = (src_net / "Cookies") if (src_net / "Cookies").is_file() else (p_path / "Cookies")
    if not src_cookies.is_file():
        return None, None, "COOKIES_DB_MISSING"

    tmp_ud = Path(tempfile.mkdtemp(prefix="cookhook_copy_"))
    try:
        ls = real_ud / "Local State"
        if ls.is_file():
            shutil.copy2(ls, tmp_ud / "Local State")

        use_net_sub = (src_cookies.parent.name.lower() == "network")
        dst_dir = (tmp_ud / prof_dir / "Network") if use_net_sub else (tmp_ud / prof_dir)
        dst_dir.mkdir(parents=True, exist_ok=True)

        for fn in ("Cookies", "Cookies-journal", "Cookies-wal", "Cookies-shm"):
            sf = src_cookies.parent / fn
            if sf.is_file():
                try:
                    shutil.copy2(sf, dst_dir / fn)
                except PermissionError:
                    shutil.rmtree(tmp_ud, ignore_errors=True)
                    return None, None, "BROWSER_LOCKED"
                except OSError as e:
                    if getattr(e, "winerror", None) in (32, 33, 5):
                        shutil.rmtree(tmp_ud, ignore_errors=True)
                        return None, None, "BROWSER_LOCKED"
                    if fn == "Cookies":
                        shutil.rmtree(tmp_ud, ignore_errors=True)
                        return None, None, "COPY_FAILED"
        return tmp_ud, prof_dir, None
    except Exception:
        shutil.rmtree(tmp_ud, ignore_errors=True)
        return None, None, "COPY_FAILED"


def _extract_chromium_from_temp_copy(
    exe_path: Path,
    temp_ud: Path,
    prof_dir: str,
    timeout_s: float = 10.0,
) -> Tuple[List[dict], Optional[str]]:
    """Launches browser --headless=new against the isolated temp copy WITHOUT --remote-allow-origins=*."""
    free_port = find_free_port(9231)
    cmd = [
        str(exe_path),
        "--headless=new",
        f"--remote-debugging-port={free_port}",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={temp_ud}",
        f"--profile-directory={prof_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-sync",
        "--disable-features=Translate,OptimizationHints,MediaRouter",
    ]
    creationflags = (0x08000000 | 0x00000200) if sys.platform == "win32" else 0
    proc: Optional[subprocess.Popen] = None
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        register_pid(proc.pid)

        ver_data = None
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            opened, vdata = check_cdp_port(port=free_port, timeout=0.4)
            if opened and vdata and vdata.get("webSocketDebuggerUrl"):
                ver_data = vdata
                break
            if proc.poll() is not None:
                break
            time.sleep(0.08)

        if not ver_data:
            return [], "CDP_TIMEOUT"
        ws_url = ver_data.get("webSocketDebuggerUrl")
        if not ws_url:
            return [], "NO_WS_URL"
        cookies = fetch_cookies_via_cdp(ws_url, timeout=7.0)
        return cookies, None
    except Exception:
        return [], "CDP_ERROR"
    finally:
        if proc is not None:
            pid = proc.pid
            unregister_pid(pid)
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=0.5)
                except Exception:
                    pass
            terminate_process_tree(pid, timeout=1.0)
        time.sleep(0.1)
        shutil.rmtree(temp_ud, ignore_errors=True)


def read_firefox_cookies(profile_path: Path) -> List[dict]:
    """Reads YouTube/Google cookies from a shadow copy of Firefox cookies.sqlite with busy retries."""
    import sqlite3

    db_path = profile_path / "cookies.sqlite"
    if not db_path.is_file():
        return []
    for attempt in range(3):
        cookies: List[dict] = []
        with tempfile.TemporaryDirectory(prefix="cookhook_ff_") as tmp_dir:
            tmp_db = Path(tmp_dir) / "shadow_cookies.sqlite"
            for suffix in ("", "-wal", "-shm"):
                src_f = profile_path / f"cookies.sqlite{suffix}"
                if src_f.exists():
                    try:
                        shutil.copyfile(src_f, Path(tmp_dir) / f"shadow_cookies.sqlite{suffix}")
                    except Exception:
                        pass
            conn = None
            try:
                conn = sqlite3.connect(str(tmp_db), timeout=2.0)
                cursor = conn.cursor()
                cursor.execute(
                    """
                    SELECT host, isSecure, path, expiry, name, value
                    FROM moz_cookies
                    WHERE host LIKE '%youtube.com' OR host LIKE '%google.com'
                    """
                )
                for host, is_sec, path, exp, name, val in cursor.fetchall():
                    cookies.append({
                        "domain": host,
                        "name": name,
                        "value": val,
                        "path": path,
                        "expires": exp,
                        "secure": bool(is_sec),
                    })
                return cookies
            except sqlite3.Error:
                if attempt < 2:
                    time.sleep(0.15)
            except Exception:
                break
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
    return []


# ==============================================================================
# Strict Netscape Conversion & Registry Persistence
# ==============================================================================

def _domain_matches_allowed(domain: str) -> bool:
    clean = str(domain or "").strip().lower().lstrip(".")
    if not clean:
        return False
    return any(clean == base or clean.endswith("." + base) for base in ALLOWED_BASE_DOMAINS)


def convert_to_netscape(cookies: List[dict]) -> Tuple[str, int]:
    """Filters and converts cookies to Netscape format (strictly YouTube & Google Auth only)."""
    lines = [
        "# Netscape HTTP Cookie File",
        "# Generated via CookHook (YouTube & Google Auth only)",
        "",
    ]
    yt_count = 0
    seen: Set[Tuple[str, str, str]] = set()
    for c in cookies:
        domain = str(c.get("domain") or "").strip()
        name = str(c.get("name") or "").strip()
        if not domain or not name:
            continue
        if not _domain_matches_allowed(domain):
            continue
        if name in BLOCKED_COOKIE_NAMES:
            continue
        clean_dom = domain.lower().lstrip(".")
        if (clean_dom == "google.com" or clean_dom.endswith(".google.com")) and name not in GOOGLE_AUTH_COOKIE_NAMES:
            continue
        path = str(c.get("path") or "/")
        dedup_key = (domain.lower(), path, name)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        include_sub = "TRUE" if domain.startswith(".") else "FALSE"
        secure = "TRUE" if c.get("secure", False) else "FALSE"
        raw_exp = c.get("expires", 0)
        try:
            expires = int(float(raw_exp)) if raw_exp is not None and float(raw_exp) > 0 else 0
        except (ValueError, TypeError):
            expires = 0
        value = str(c.get("value", "")).replace("\r", "").replace("\n", "").replace("\t", " ")
        clean_name = name.replace("\r", "").replace("\n", "").replace("\t", " ")
        lines.append(f"{domain}\t{include_sub}\t{path}\t{secure}\t{expires}\t{clean_name}\t{value}")
        yt_count += 1
    return "\n".join(lines), yt_count


def write_cookie_status(status: str, store: Optional[RegistryStore] = None, **kwargs: Any) -> None:
    reg = store or get_registry_store()
    reg.set_str(COOKIES_SECTION, "Status", status)
    reg.set_str(COOKIES_SECTION, "UpdatedAt", time.strftime("%Y-%m-%d %H:%M:%S"))
    reg.set_int(COOKIES_SECTION, "Timestamp", int(time.time()))
    mapping = {
        "browser": ("Browser", "str"),
        "browser_path": ("BrowserPath", "str"),
        "browser_exe": ("BrowserExe", "str"),
        "auth_source": ("AuthSource", "str"),
        "total_cookies": ("TotalCookies", "int"),
        "youtube_cookies": ("YoutubeCookies", "int"),
        "session_hash": ("SessionHash", "str"),
    }
    for k, (reg_name, kind) in mapping.items():
        if k in kwargs and kwargs[k] is not None:
            if kind == "int":
                reg.set_int(COOKIES_SECTION, reg_name, int(kwargs[k]))
            else:
                reg.set_str(COOKIES_SECTION, reg_name, str(kwargs[k]))
    if status == "ready":
        reg.delete_value(COOKIES_SECTION, "LastError")
        reg.delete_value(COOKIES_SECTION, "LastErrorAt")


def record_cookie_error(message: str, store: Optional[RegistryStore] = None) -> None:
    """Records last refresh error WITHOUT clobbering existing working cookies or ready status."""
    reg = store or get_registry_store()
    reg.set_str(COOKIES_SECTION, "LastError", str(message or "")[:240])
    reg.set_str(COOKIES_SECTION, "LastErrorAt", time.strftime("%Y-%m-%d %H:%M:%S"))


def pin_browser_profile(entry: BrowserProfileEntry, store: Optional[RegistryStore] = None) -> bool:
    reg = store or get_registry_store()
    reg.set_bool(PINNED_SECTION, "IsPinned", True)
    reg.set_str(PINNED_SECTION, "BrowserName", entry.browser_name)
    reg.set_str(PINNED_SECTION, "BrowserPath", str(entry.exe_path))
    reg.set_str(PINNED_SECTION, "BrowserExe", entry.exe_path.name.lower())
    reg.set_str(PINNED_SECTION, "Engine", entry.engine)
    reg.set_str(PINNED_SECTION, "ProfileName", entry.profile_name)
    reg.set_str(PINNED_SECTION, "ProfileDirName", entry.profile_dir_name)
    reg.set_str(PINNED_SECTION, "ProfileDisplayName", entry.profile_display_name)
    reg.set_str(PINNED_SECTION, "ProfilePath", str(entry.profile_path))
    reg.set_bool(PINNED_SECTION, "IsPortable", entry.is_portable)
    return True


def get_pinned_profile(store: Optional[RegistryStore] = None) -> Optional[Dict[str, Any]]:
    reg = store or get_registry_store()
    if not reg.get_bool(PINNED_SECTION, "IsPinned", False):
        return None
    return {
        "is_pinned": True,
        "browser_name": reg.get_str(PINNED_SECTION, "BrowserName", ""),
        "browser_path": reg.get_str(PINNED_SECTION, "BrowserPath", ""),
        "browser_exe": reg.get_str(PINNED_SECTION, "BrowserExe", ""),
        "engine": reg.get_str(PINNED_SECTION, "Engine", "chromium"),
        "profile_name": reg.get_str(PINNED_SECTION, "ProfileName", "Default"),
        "profile_dir_name": reg.get_str(PINNED_SECTION, "ProfileDirName", "Default"),
        "profile_display_name": reg.get_str(PINNED_SECTION, "ProfileDisplayName", "Default"),
        "profile_path": reg.get_str(PINNED_SECTION, "ProfilePath", ""),
        "is_portable": reg.get_bool(PINNED_SECTION, "IsPortable", False),
    }


def unpin_browser_profile(store: Optional[RegistryStore] = None) -> bool:
    reg = store or get_registry_store()
    reg.delete_section(PINNED_SECTION)
    return True


# ==============================================================================
# Honest YouTube Account Verification (Proxy-Aware)
# ==============================================================================

def verify_youtube_account(
    netscape_text: str,
    timeout: float = 4.0,
    proxy_url: Optional[str] = None,
) -> Optional[AccountProfile]:
    """
    Checks real YouTube session validity via InnerTube account_menu through ProxyManager.
    Never fakes authenticated=True when the network call fails or Google rejects the session.
    """
    sapisid = None
    cookies_dict: Dict[str, str] = {}
    for line in netscape_text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7:
            domain, name, val = parts[0], parts[5], parts[6]
            if not val:
                continue
            if _domain_matches_allowed(domain):
                clean_d = domain.lower().lstrip(".")
                if (clean_d == "youtube.com" or clean_d.endswith(".youtube.com")) or (
                    name in GOOGLE_AUTH_COOKIE_NAMES
                ):
                    cookies_dict[name] = val
                    if name in ("SAPISID", "__Secure-3PAPISID", "__Secure-1PAPISID"):
                        sapisid = val
    if not sapisid:
        return None

    now_ts = str(int(time.time()))
    origin = "https://www.youtube.com"
    digest = hashlib.sha1(f"{now_ts} {sapisid} {origin}".encode("utf-8")).hexdigest()
    auth_header = f"SAPISIDHASH {now_ts}_{digest}"
    cookie_header_val = "; ".join(f"{k}={v}" for k, v in cookies_dict.items())
    req_body = json.dumps({
        "context": {"client": {"clientName": "WEB", "clientVersion": "2.20250101.00.00"}}
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://www.youtube.com/youtubei/v1/account/account_menu",
        data=req_body,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36",
            "Authorization": auth_header,
            "X-Origin": origin,
            "Origin": origin,
            "Cookie": cookie_header_val,
            "Content-Type": "application/json",
        },
    )
    try:
        if proxy_url:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
            )
        else:
            opener = urllib.request.build_opener()
        with opener.open(req, timeout=timeout) as resp:
            if resp.status == 200:
                res_data = json.loads(resp.read().decode("utf-8", errors="replace"))
                for action in res_data.get("actions", []):
                    header = (
                        action.get("openPopupAction", {})
                        .get("popup", {})
                        .get("multiPageMenuRenderer", {})
                        .get("header", {})
                    )
                    user_header = header.get("activeAccountHeaderRenderer", {})
                    if user_header:
                        name = user_header.get("accountName", {}).get("simpleText")
                        handle = user_header.get("channelHandle", {}).get("simpleText")
                        email = user_header.get("email", {}).get("simpleText")
                        raw_str = json.dumps(res_data)
                        is_prem = "PREMIUM" in raw_str.upper() or "YOUTUBE PREMIUM" in raw_str.upper()
                        thumbs = (
                            user_header.get("accountPhoto", {}).get("thumbnails", [])
                            or user_header.get("avatar", {}).get("thumbnails", [])
                        )
                        avatar_url = thumbs[-1].get("url") if thumbs and isinstance(thumbs, list) else None
                        return AccountProfile(
                            platform="youtube",
                            authenticated=True,
                            name=name,
                            handle=handle,
                            email=email,
                            is_premium=is_prem,
                            avatar_url=avatar_url,
                        )
                return AccountProfile(
                    platform="youtube",
                    authenticated=False,
                    name="Сессия не подтверждена",
                    extra_info={"reason": "expired"},
                )
    except Exception as e:
        return AccountProfile(
            platform="youtube",
            authenticated=False,
            name="Ошибка проверки сети",
            extra_info={"reason": "network_error", "error": str(e)[:160]},
        )
    return AccountProfile(
        platform="youtube",
        authenticated=False,
        name="Сессия истекла",
        extra_info={"reason": "expired"},
    )


# ==============================================================================
# Safe Legacy Cleanup Only (Reverts old v2.1/v2.2 junctions & shortcut flags)
# ==============================================================================

def _shortcut_backup_key(identifier: Any) -> str:
    norm = str(identifier).strip().lower()
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()


def _is_reparse_point(path: Path) -> bool:
    """Reliably detects Windows NTFS junctions and symlinks via GetFileAttributesW."""
    if sys.platform != "win32":
        return path.is_symlink()
    try:
        FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
        attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
        if attrs == -1 or attrs == 0xFFFFFFFF:
            return False
        return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)
    except Exception:
        return False


def _split_win_args(args: str) -> List[str]:
    tokens: List[str] = []
    cur: List[str] = []
    in_quotes = False
    for ch in (args or ""):
        if ch == '"':
            in_quotes = not in_quotes
            cur.append(ch)
        elif ch.isspace() and not in_quotes:
            if cur:
                tokens.append("".join(cur))
                cur = []
        else:
            cur.append(ch)
    if cur:
        tokens.append("".join(cur))
    return tokens


def _strip_cdp_flags(args: str) -> str:
    tokens = _split_win_args(args)
    out: List[str] = []
    skip_next = False
    for tok in tokens:
        if skip_next:
            skip_next = False
            continue
        low = tok.lower()
        if low in ("--remote-debugging-port", "--remote-allow-origins"):
            skip_next = True
            continue
        if low.startswith("--remote-debugging-port=") or low.startswith("--remote-allow-origins="):
            continue
        if low.startswith("--user-data-dir="):
            val_low = low.split("=", 1)[1].strip('"').rstrip("\\/")
            if val_low.endswith("user data real") or val_low.endswith("user data cdp"):
                continue
        out.append(tok)
    return " ".join(out).strip()


def _parse_cdp_flags(args: str) -> Tuple[bool, Optional[int], bool]:
    tokens = _split_win_args(args)
    is_patched = False
    cdp_port: Optional[int] = None
    has_cdp_ud = False
    for tok in tokens:
        low = tok.lower()
        if low.startswith("--remote-debugging-port="):
            is_patched = True
            try:
                cdp_port = int(tok.split("=", 1)[1].strip('"'))
            except ValueError:
                cdp_port = CDP_DEFAULT_PORT
        elif low == "--remote-debugging-port":
            is_patched = True
            cdp_port = CDP_DEFAULT_PORT
        elif low.startswith("--user-data-dir="):
            val_low = low.split("=", 1)[1].strip('"').rstrip("\\/")
            if val_low.endswith("user data real") or val_low.endswith("user data cdp"):
                has_cdp_ud = True
    return is_patched, cdp_port, has_cdp_ud


def _split_reg_command(command: str) -> Tuple[str, str]:
    s = (command or "").strip()
    if not s:
        return "", ""
    if s.startswith('"'):
        end_q = s.find('"', 1)
        if end_q != -1:
            return s[1:end_q].strip(), s[end_q + 1:].strip()
    parts = s.split(None, 1)
    return parts[0].strip(), (parts[1].strip() if len(parts) > 1 else "")


def revert_reverse_cdp_junction(
    exe_path: Optional[Path] = None,
    user_data_override: Optional[Path] = None,
    store: Optional[RegistryStore] = None,
    allow_close_browser: bool = False,
    check_running: bool = True,
) -> Tuple[bool, str]:
    """Safely removes a legacy 'User Data' junction (rmdir only) and renames 'User Data Real' back."""
    if sys.platform != "win32":
        return True, ""

    reg = store or get_registry_store()
    user_data = user_data_override or (resolve_chromium_user_data_dir(exe_path) if exe_path else None)
    if user_data is None:
        return True, ""

    real_dir = user_data.with_name(f"{user_data.name} Real")
    jkey = _shortcut_backup_key(user_data)

    if not (_is_reparse_point(user_data) and real_dir.is_dir()):
        reg.delete_value(CDP_JUNCTIONS_SECTION, jkey)
        return True, ""

    if check_running and exe_path and is_browser_exe_running(exe_path):
        if not allow_close_browser:
            return False, "Браузер запущен — папка восстановится автоматически после его закрытия"
        if not graceful_close_browser_windows(exe_path):
            return False, "Закройте браузер вручную, чтобы вернуть папку User Data"

    if not _is_reparse_point(user_data):
        return False, "User Data не является junction — отмена"

    try:
        os.rmdir(str(user_data))
    except OSError as e:
        return False, f"Не удалось удалить junction User Data: {e}"

    try:
        os.rename(str(real_dir), str(user_data))
    except OSError as e:
        try:
            import _winapi
            _winapi.CreateJunction(str(real_dir), str(user_data))
        except Exception:
            pass
        return False, f"Не удалось вернуть User Data (junction восстановлен): {e}"

    reg.delete_value(CDP_JUNCTIONS_SECTION, jkey)
    return True, ""


def revert_all_cdp_junctions(store: Optional[RegistryStore] = None, allow_close_browser: bool = False) -> int:
    reg = store or get_registry_store()
    reverted = 0
    for k, raw in reg.list_values(CDP_JUNCTIONS_SECTION).items():
        try:
            data = json.loads(raw) if isinstance(raw, str) else {}
        except Exception:
            data = {}
        ud_str = data.get("user_data")
        exe_str = data.get("exe_path")
        if not ud_str:
            reg.delete_value(CDP_JUNCTIONS_SECTION, k)
            continue
        ok, _ = revert_reverse_cdp_junction(
            exe_path=Path(exe_str) if exe_str else None,
            user_data_override=Path(ud_str),
            store=reg,
            allow_close_browser=allow_close_browser,
        )
        if ok:
            reverted += 1
    return reverted


def _save_legacy_shortcuts_uac(updates: List[Tuple[Path, str]]) -> Tuple[bool, str]:
    """Only invoked when the user explicitly clicks 'fix browsers' and protected ProgramData .lnk needs UAC."""
    if sys.platform != "win32" or not updates:
        return False, ""
    tmp_dir = Path(tempfile.mkdtemp(prefix="cookhook_fix_"))
    data_file = tmp_dir / "updates.json"
    ps_file = tmp_dir / "restore.ps1"
    try:
        payload = [{"path": str(p), "args": str(a)} for p, a in updates]
        data_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        escaped_path = str(data_file).replace("'", "''")
        ps_script = (
            "$ErrorActionPreference = 'Stop'\n"
            f"$items = Get-Content -LiteralPath '{escaped_path}' -Raw -Encoding UTF8 | ConvertFrom-Json\n"
            "$ws = New-Object -ComObject WScript.Shell\n"
            "foreach ($it in @($items)) {\n"
            "  $sc = $ws.CreateShortcut($it.path)\n"
            "  $sc.Arguments = [string]$it.args\n"
            "  $sc.Save()\n"
            "}\n"
        )
        ps_file.write_text(ps_script, encoding="utf-8-sig")

        class _SHELLEXECUTEINFOW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("fMask", ctypes.c_ulong),
                ("hwnd", wintypes.HWND),
                ("lpVerb", wintypes.LPCWSTR),
                ("lpFile", wintypes.LPCWSTR),
                ("lpParameters", wintypes.LPCWSTR),
                ("lpDirectory", wintypes.LPCWSTR),
                ("nShow", ctypes.c_int),
                ("hInstApp", wintypes.HINSTANCE),
                ("lpIDList", wintypes.LPVOID),
                ("lpClass", wintypes.LPCWSTR),
                ("hkeyClass", wintypes.HKEY),
                ("dwHotKey", wintypes.DWORD),
                ("hIcon", wintypes.HANDLE),
                ("hProcess", wintypes.HANDLE),
            ]

        sei = _SHELLEXECUTEINFOW()
        sei.cbSize = ctypes.sizeof(_SHELLEXECUTEINFOW)
        sei.fMask = 0x00000040  # SEE_MASK_NOCLOSEPROCESS
        sei.lpVerb = "runas"
        sei.lpFile = "powershell.exe"
        sei.lpParameters = f'-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{ps_file}"'
        sei.nShow = 0
        if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(sei)):
            return False, "Запрос прав администратора отменён"
        if sei.hProcess:
            try:
                ctypes.windll.kernel32.WaitForSingleObject(sei.hProcess, 15000)
                ec = wintypes.DWORD(1)
                ctypes.windll.kernel32.GetExitCodeProcess(sei.hProcess, ctypes.byref(ec))
                if ec.value != 0:
                    return False, f"Ошибка восстановления системного ярлыка (код {ec.value})"
            finally:
                ctypes.windll.kernel32.CloseHandle(sei.hProcess)
        return True, ""
    except Exception as e:
        return False, str(e)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def cleanup_legacy_cdp_artifacts(
    store: Optional[RegistryStore] = None,
    allow_uac: bool = False,
    scan_system: bool = False,
) -> Dict[str, Any]:
    """
    Reverts any leftover v2.1/v2.2 shortcut patches, HKCU URL handlers, and 'User Data Real' junctions.
    When scan_system=True (triggered by the user's hidden 'fix browsers' button), also scans standard
    shortcut folders, HKCU\\Software\\Classes URL handlers, and standard browser User Data dirs even if
    registry backups were already cleared.
    """
    reg = store or get_registry_store()
    reverted_shortcuts = 0
    remaining_shortcuts: List[str] = []
    uac_pending: List[Tuple[Path, str, Optional[str]]] = []

    if sys.platform == "win32":
        did_com = False
        sh = None
        try:
            import pythoncom
            pythoncom.CoInitialize()
            did_com = True
            import win32com.client
            sh = win32com.client.Dispatch("WScript.Shell")
        except Exception:
            sh = None

        try:
            # 1) Restore tracked backups from registry
            backups = reg.list_values(SHORTCUT_BACKUPS_SECTION)
            for bkey, raw in backups.items():
                try:
                    b = json.loads(raw) if isinstance(raw, str) else {}
                except Exception:
                    reg.delete_value(SHORTCUT_BACKUPS_SECTION, bkey)
                    continue
                kind = b.get("kind", "lnk")
                orig_args = str(b.get("original_arguments") or "")
                target_path = str(b.get("target_path") or "")
                if kind == "registry" and b.get("reg_subkey"):
                    try:
                        full_cmd = f'"{target_path}" {orig_args}'.strip()
                        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, b["reg_subkey"], 0, winreg.KEY_SET_VALUE) as k:
                            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, full_cmd)
                        reg.delete_value(SHORTCUT_BACKUPS_SECTION, bkey)
                        reverted_shortcuts += 1
                    except OSError:
                        remaining_shortcuts.append(f"HKCU\\{b['reg_subkey']}")
                else:
                    lnk_path = Path(str(b.get("path") or ""))
                    if not lnk_path.is_file():
                        reg.delete_value(SHORTCUT_BACKUPS_SECTION, bkey)
                        continue
                    if sh is not None:
                        try:
                            sc = sh.CreateShortcut(str(lnk_path))
                            cur_args = str(sc.Arguments or "")
                            is_p, _, has_ud = _parse_cdp_flags(cur_args)
                            if not is_p and not has_ud:
                                reg.delete_value(SHORTCUT_BACKUPS_SECTION, bkey)
                                continue
                            sc.Arguments = orig_args
                            sc.Save()
                            reg.delete_value(SHORTCUT_BACKUPS_SECTION, bkey)
                            reverted_shortcuts += 1
                        except Exception:
                            if allow_uac:
                                uac_pending.append((lnk_path, orig_args, bkey))
                            else:
                                remaining_shortcuts.append(str(lnk_path))

            # 2) On explicit 'fix browsers', also scan real .lnk files & HKCU URL handlers for untracked legacy flags
            if scan_system:
                if sh is not None:
                    containers = [
                        Path.home() / "Desktop",
                        Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / "Desktop",
                        Path(os.environ.get("APPDATA", "")) / r"Microsoft\Internet Explorer\Quick Launch\User Pinned\TaskBar",
                        Path(os.environ.get("APPDATA", "")) / r"Microsoft\Internet Explorer\Quick Launch",
                        Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs",
                        Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / r"Microsoft\Windows\Start Menu\Programs",
                    ]
                    seen_lnk: Set[str] = {str(p).lower() for p, _, _ in uac_pending}
                    for c_dir in containers:
                        if not c_dir.is_dir():
                            continue
                        try:
                            for lnk in c_dir.rglob("*.lnk"):
                                lk = str(lnk).lower()
                                if lk in seen_lnk:
                                    continue
                                seen_lnk.add(lk)
                                try:
                                    sc = sh.CreateShortcut(str(lnk))
                                    cur_args = str(sc.Arguments or "")
                                    is_p, _, has_ud = _parse_cdp_flags(cur_args)
                                    if not (is_p or has_ud):
                                        continue
                                    cleaned = _strip_cdp_flags(cur_args)
                                    try:
                                        sc.Arguments = cleaned
                                        sc.Save()
                                        reverted_shortcuts += 1
                                    except Exception:
                                        if allow_uac:
                                            uac_pending.append((lnk, cleaned, None))
                                        else:
                                            remaining_shortcuts.append(str(lnk))
                                except Exception:
                                    pass
                        except Exception:
                            pass

                # Scan HKCU\Software\Classes\*\shell\open\command for leftover CDP flags
                try:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Classes") as root:
                        idx = 0
                        while True:
                            try:
                                cls_name = winreg.EnumKey(root, idx)
                                idx += 1
                            except OSError:
                                break
                            if cls_name.startswith("."):
                                continue
                            subkey = rf"Software\Classes\{cls_name}\shell\open\command"
                            try:
                                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as ck:
                                    raw_cmd, _ = winreg.QueryValueEx(ck, "")
                            except OSError:
                                continue
                            exe_s, args_s = _split_reg_command(str(raw_cmd or ""))
                            is_p, _, has_ud = _parse_cdp_flags(args_s)
                            if not (is_p or has_ud):
                                continue
                            cleaned = _strip_cdp_flags(args_s)
                            try:
                                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) as wk:
                                    winreg.SetValueEx(wk, "", 0, winreg.REG_SZ, f'"{exe_s}" {cleaned}'.strip())
                                reverted_shortcuts += 1
                            except OSError:
                                remaining_shortcuts.append(f"HKCU\\{subkey}")
                except OSError:
                    pass

            if uac_pending and allow_uac:
                u_ok, _ = _save_legacy_shortcuts_uac([(p, a) for p, a, _ in uac_pending])
                if u_ok:
                    for _, _, bk in uac_pending:
                        if bk:
                            reg.delete_value(SHORTCUT_BACKUPS_SECTION, bk)
                        reverted_shortcuts += 1
                else:
                    remaining_shortcuts.extend(str(p) for p, _, _ in uac_pending)
        finally:
            if did_com:
                try:
                    import pythoncom
                    pythoncom.CoUninitialize()
                except Exception:
                    pass

    reverted_junctions = revert_all_cdp_junctions(store=reg, allow_close_browser=False)

    # On explicit 'fix browsers', also check standard Chromium User Data dirs for untracked reverse junctions
    if scan_system and sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "")
        roaming_app = os.environ.get("APPDATA", "")
        std_ud_pairs = [
            (Path(local_app) / "Google" / "Chrome" / "User Data", Path(os.environ.get("PROGRAMFILES", "")) / "Google" / "Chrome" / "Application" / "chrome.exe"),
            (Path(local_app) / "imput" / "Helium" / "User Data", Path(local_app) / "imput" / "Helium" / "Application" / "chrome.exe"),
            (Path(local_app) / "Microsoft" / "Edge" / "User Data", Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
            (Path(local_app) / "BraveSoftware" / "Brave-Browser" / "User Data", Path(os.environ.get("PROGRAMFILES", "")) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe"),
            (Path(local_app) / "Yandex" / "YandexBrowser" / "User Data", Path(local_app) / "Yandex" / "YandexBrowser" / "Application" / "browser.exe"),
            (Path(local_app) / "Vivaldi" / "User Data", Path(local_app) / "Vivaldi" / "Application" / "vivaldi.exe"),
            (Path(roaming_app) / "Opera Software" / "Opera Stable", Path(local_app) / "Programs" / "Opera" / "opera.exe"),
            (Path(roaming_app) / "Opera Software" / "Opera GX Stable", Path(local_app) / "Programs" / "Opera GX" / "opera.exe"),
        ]
        for ud_p, exe_p in std_ud_pairs:
            real_p = ud_p.with_name(f"{ud_p.name} Real")
            if _is_reparse_point(ud_p) and real_p.is_dir():
                ok_r, _ = revert_reverse_cdp_junction(
                    exe_path=exe_p if exe_p.is_file() else None,
                    user_data_override=ud_p,
                    store=reg,
                    allow_close_browser=False,
                )
                if ok_r:
                    reverted_junctions += 1

    remaining_junctions = len(reg.list_values(CDP_JUNCTIONS_SECTION))
    return {
        "reverted_shortcuts": reverted_shortcuts,
        "reverted_junctions": reverted_junctions,
        "remaining_shortcuts": remaining_shortcuts,
        "remaining_junctions": remaining_junctions,
    }


def get_legacy_artifacts_status(store: Optional[RegistryStore] = None) -> Dict[str, Any]:
    reg = store or get_registry_store()
    sc_cnt = len(reg.list_values(SHORTCUT_BACKUPS_SECTION))
    jn_cnt = len(reg.list_values(CDP_JUNCTIONS_SECTION))
    return {
        "has_legacy": (sc_cnt > 0 or jn_cnt > 0),
        "shortcuts_count": sc_cnt,
        "junctions_count": jn_cnt,
    }


# ==============================================================================
# High-Level Extraction & WebView2 Login Orchestrators
# ==============================================================================

def _persist_and_verify_cookies(
    raw_cookies: List[dict],
    browser_label: str,
    auth_source: str,
    reg: RegistryStore,
    emit: Callable[[str, str, Optional[Dict[str, Any]]], None],
    browser_path: str = "",
    browser_exe: str = "",
    proxy_url: Optional[str] = None,
) -> CookhookResult:
    emit(CookhookEventType.STEP_START, "Фильтрация токенов YouTube...")
    netscape_str, yt_count = convert_to_netscape(raw_cookies)
    if yt_count == 0:
        msg = "Куки YouTube не найдены (войдите в аккаунт)"
        emit(CookhookEventType.STEP_WARNING, msg)
        record_cookie_error(msg, store=reg)
        return CookhookResult(
            success=False,
            status="no_cookies",
            auth_source=auth_source,
            error=msg,
            error_code="NO_COOKIES",
        )

    session_hash = hashlib.sha256(netscape_str.encode("utf-8")).hexdigest()
    store_encrypted_netscape(reg, netscape_str)
    write_cookie_status(
        "ready",
        store=reg,
        browser=browser_label,
        browser_path=browser_path,
        browser_exe=browser_exe,
        auth_source=auth_source,
        total_cookies=yt_count,
        youtube_cookies=yt_count,
        session_hash=session_hash,
    )

    emit(CookhookEventType.STEP_START, "Проверка аккаунта через InnerTube API...")
    account_yt = verify_youtube_account(netscape_str, timeout=4.0, proxy_url=proxy_url)
    if account_yt and account_yt.authenticated:
        emit(CookhookEventType.ACCOUNT_INFO, f"Аккаунт YouTube: {account_yt.to_summary_str()}")
    elif account_yt:
        emit(CookhookEventType.STEP_WARNING, f"Проверка аккаунта: {account_yt.to_summary_str()}")

    emit(CookhookEventType.STEP_SUCCESS, f"Сохранено кук YouTube (DPAPI): {yt_count}")
    return CookhookResult(
        success=True,
        status="ready",
        total_cookies=yt_count,
        youtube_cookies=yt_count,
        raw_netscape=netscape_str,
        browser_used=browser_label,
        auth_source=auth_source,
        account_yt=account_yt,
    )


def login_youtube_webview(
    proxy_url: Optional[str] = None,
    event_cb: Optional[Callable[[CookhookEvent], None]] = None,
    store: Optional[RegistryStore] = None,
) -> CookhookResult:
    """
    Ensures an active WebView2 YouTube session:
    - If a session already exists on disk, tries a completely invisible background refresh FIRST
      (zero visible windows!).
    - Opens the visible sign-in window ONLY when no valid session exists or it has expired.
    """
    reg = store or get_registry_store()

    def emit(ev_type: str, msg: str, data: Optional[Dict[str, Any]] = None) -> None:
        if event_cb:
            try:
                event_cb(CookhookEvent(event_type=ev_type, message=msg, data=data))
            except Exception:
                pass

    if has_webview_session():
        emit(CookhookEventType.STEP_START, "Скрытое обновление активной сессии YouTube...")
        silent_res = run_webview_auth_subprocess(mode="refresh", proxy_url=proxy_url, timeout_s=16.0)
        if silent_res.get("ok"):
            return _persist_and_verify_cookies(
                raw_cookies=silent_res.get("cookies") or [],
                browser_label="Встроенная сессия (WebView2)",
                auth_source="webview",
                reg=reg,
                emit=emit,
                proxy_url=proxy_url,
            )

    emit(CookhookEventType.STEP_START, "Открытие окна входа YouTube...")
    res = run_webview_auth_subprocess(mode="login", proxy_url=proxy_url, timeout_s=240.0)
    if not res.get("ok"):
        err = res.get("error") or "Авторизация не завершена"
        code = res.get("error_code") or "LOGIN_FAILED"
        if res.get("cancelled"):
            emit(CookhookEventType.STEP_WARNING, err)
        else:
            emit(CookhookEventType.STEP_ERROR, err)
            record_cookie_error(err, store=reg)
        return CookhookResult(
            success=False,
            status="cancelled" if res.get("cancelled") else "error",
            auth_source="webview",
            error=err,
            error_code=code,
        )

    return _persist_and_verify_cookies(
        raw_cookies=res.get("cookies") or [],
        browser_label="Встроенная сессия (WebView2)",
        auth_source="webview",
        reg=reg,
        emit=emit,
        proxy_url=proxy_url,
    )


def logout_youtube_session(store: Optional[RegistryStore] = None) -> bool:
    """Clears both DPAPI-stored cookies in Registry and the isolated WebView2 session profile."""
    from auth.cookie_manager import CookieManager
    reg = store or get_registry_store()
    cm = CookieManager(store=reg)
    cm.clear_cookies()
    clear_webview_session()
    return True


def extract_cookies(
    target: Optional[Any] = None,
    allow_restart: bool = False,
    headless: bool = True,
    event_cb: Optional[Callable[[CookhookEvent], None]] = None,
    store: Optional[RegistryStore] = None,
    proxy_url: Optional[str] = None,
    source_mode: str = "auto",
) -> CookhookResult:
    """
    Extracts YouTube cookies cleanly without touching shortcuts or live browser folders:
    - source_mode == 'webview' (or 'auto' when WebView2 session exists & no browser target passed):
      silently refreshes the isolated WebView2 YouTube session.
    - source_mode == 'browser' (or fallback):
      Firefox via shadow SQLite copy, Chromium via isolated temp-copy + --headless=new.
      Never overwrites existing valid cookies on transient errors.
    """
    reg = store or get_registry_store()

    def emit(ev_type: str, msg: str, data: Optional[Dict[str, Any]] = None) -> None:
        if event_cb:
            try:
                event_cb(CookhookEvent(event_type=ev_type, message=msg, data=data))
            except Exception:
                pass

    # 1. Built-in WebView2 silent refresh path
    cur_auth_source = reg.get_str(COOKIES_SECTION, "AuthSource", "")
    use_webview = (
        source_mode == "webview"
        or (source_mode == "auto" and target is None and cur_auth_source == "webview" and has_webview_session())
    )
    if use_webview:
        if not has_webview_session():
            msg = "Встроенная сессия WebView2 не создана — нажмите «Войти в YouTube»"
            emit(CookhookEventType.STEP_WARNING, msg)
            return CookhookResult(success=False, status="none", auth_source="webview", error=msg, error_code="NO_WEBVIEW_SESSION")

        emit(CookhookEventType.STEP_START, "Тихое обновление встроенной сессии YouTube (WebView2)...")
        wres = run_webview_auth_subprocess(mode="refresh", proxy_url=proxy_url, timeout_s=18.0)
        if not wres.get("ok"):
            err = wres.get("error") or "Не удалось обновить встроенную сессию"
            code = wres.get("error_code") or "REFRESH_FAILED"
            emit(CookhookEventType.STEP_WARNING, err)
            record_cookie_error(err, store=reg)
            return CookhookResult(success=False, status="error", auth_source="webview", error=err, error_code=code)

        return _persist_and_verify_cookies(
            raw_cookies=wres.get("cookies") or [],
            browser_label="Встроенная сессия (WebView2)",
            auth_source="webview",
            reg=reg,
            emit=emit,
            proxy_url=proxy_url,
        )

    # 2. Safe browser extraction path (Firefox shadow copy / Chromium temp-copy)
    emit(CookhookEventType.STEP_START, "Поиск профиля браузера...")
    browser_entry: Optional[BrowserProfileEntry] = target if isinstance(target, BrowserProfileEntry) else None
    if not browser_entry:
        pinned = target if isinstance(target, dict) else get_pinned_profile(store=reg)
        all_browsers = scan_all_browser_profiles()
        if pinned:
            p_path = str(pinned.get("browser_path", "")).lower()
            p_name = str(pinned.get("profile_name", "")).lower()
            p_dir = str(pinned.get("profile_dir_name", "")).lower()
            for b in all_browsers:
                if str(b.exe_path).lower() == p_path and (
                    b.profile_name.lower() == p_name
                    or b.profile_dir_name.lower() == p_dir
                    or b.profile_dir_name.lower() == p_name
                ):
                    browser_entry = b
                    break
            if not browser_entry:
                for b in all_browsers:
                    if str(b.exe_path).lower() == p_path:
                        browser_entry = b
                        break
            if not browser_entry:
                b_lbl = pinned.get("browser_name", "Закрепленный браузер")
                msg = f"Закрепленный браузер ({b_lbl}) не найден на диске"
                emit(CookhookEventType.STEP_ERROR, msg)
                record_cookie_error(msg, store=reg)
                return CookhookResult(success=False, status="error", error=msg, error_code="PINNED_NOT_FOUND")
        elif all_browsers:
            browser_entry = all_browsers[0]

    if not browser_entry:
        msg = "Поддерживаемых браузеров не обнаружено"
        emit(CookhookEventType.STEP_ERROR, msg)
        record_cookie_error(msg, store=reg)
        return CookhookResult(success=False, status="error", error=msg, error_code="NO_BROWSERS")

    emit(CookhookEventType.STEP_START, f"Выбран браузер: {browser_entry.display_title}")
    raw_cookies: List[dict] = []

    if browser_entry.engine == "gecko":
        emit(CookhookEventType.STEP_START, "Чтение профиля Firefox/Gecko через теневую копию...")
        raw_cookies = read_firefox_cookies(browser_entry.profile_path)
    else:
        # First check if user already happens to have CDP open for this exact browser
        cdp_port, ver_data = find_cdp_port_for_exe(browser_entry.exe_path, pids=browser_entry.pids)
        if cdp_port and ver_data and ver_data.get("webSocketDebuggerUrl"):
            emit(CookhookEventType.STEP_START, f"Чтение активной сессии через CDP (порт {cdp_port})...")
            try:
                raw_cookies = fetch_cookies_via_cdp(ver_data["webSocketDebuggerUrl"], timeout=7.0)
            except Exception:
                raw_cookies = []

        if not raw_cookies:
            emit(CookhookEventType.STEP_START, "Безопасное копирование базы Cookies во временную папку...")
            prof_name = browser_entry.profile_dir_name or browser_entry.profile_name
            tmp_ud, prof_dir, copy_err = _copy_chromium_cookies_to_temp(browser_entry.profile_path, prof_name)

            relaunch_needed = False
            if copy_err == "BROWSER_LOCKED":
                if not allow_restart:
                    msg = (
                        f"{browser_entry.browser_name} открыт и блокирует файл Cookies. "
                        "Закройте браузер (или нажмите «Перезапустить браузер» — вкладки сохранятся) "
                        "либо используйте встроенный «Войти в YouTube»."
                    )
                    emit(CookhookEventType.STEP_WARNING, msg)
                    record_cookie_error(msg, store=reg)
                    return CookhookResult(
                        success=False,
                        status="locked",
                        error=msg,
                        error_code="BROWSER_LOCKED",
                    )

                emit(CookhookEventType.STEP_START, f"Мягкое закрытие {browser_entry.browser_name} (WM_CLOSE, вкладки сохраняются)...")
                closed = graceful_close_browser_windows(browser_entry.exe_path, wait_s=6.0)
                if not closed:
                    msg = f"Не удалось мягко закрыть {browser_entry.browser_name}. Закройте его вручную и повторите."
                    emit(CookhookEventType.STEP_ERROR, msg)
                    record_cookie_error(msg, store=reg)
                    return CookhookResult(success=False, status="error", error=msg, error_code="CLOSE_FAILED")

                relaunch_needed = True
                tmp_ud, prof_dir, copy_err = _copy_chromium_cookies_to_temp(browser_entry.profile_path, prof_name)
                # Relaunch the user's browser immediately after the 2ms file copy so tabs come right back!
                emit(CookhookEventType.STEP_START, f"Возвращаем {browser_entry.browser_name} с восстановлением вкладок...")
                relaunch_browser_restore_session(browser_entry.exe_path)

            if copy_err or tmp_ud is None or prof_dir is None:
                msg = f"Не удалось прочитать базу Cookies ({copy_err or 'ошибка копирования'})"
                emit(CookhookEventType.STEP_ERROR, msg)
                record_cookie_error(msg, store=reg)
                return CookhookResult(success=False, status="error", error=msg, error_code=copy_err or "COPY_FAILED")

            emit(CookhookEventType.STEP_START, "Извлечение кук из изолированной копии (--headless=new)...")
            raw_cookies, cdp_err = _extract_chromium_from_temp_copy(browser_entry.exe_path, tmp_ud, prof_dir)
            if cdp_err:
                msg = f"Не удалось расшифровать копию Cookies ({cdp_err})"
                emit(CookhookEventType.STEP_ERROR, msg)
                record_cookie_error(msg, store=reg)
                return CookhookResult(success=False, status="error", error=msg, error_code=cdp_err)
            if relaunch_needed:
                emit(CookhookEventType.STEP_SUCCESS, f"{browser_entry.browser_name} возвращён в работу")

    return _persist_and_verify_cookies(
        raw_cookies=raw_cookies,
        browser_label=browser_entry.browser_name,
        auth_source="browser",
        reg=reg,
        emit=emit,
        browser_path=str(browser_entry.exe_path),
        browser_exe=browser_entry.exe_path.name.lower(),
        proxy_url=proxy_url,
    )
