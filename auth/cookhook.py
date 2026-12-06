# -*- coding: utf-8 -*-
"""
auth/cookhook.py
Browser cookie extractor (YouTube / YouTube Music / Google Auth only).
All metadata, compressed cookies, pinned browser profile, and .lnk shortcut backups
are stored strictly in Windows Registry via RegistryStore.
"""

from __future__ import annotations

import os
import sys
import json
import time
import hashlib
import tempfile
import shutil
import sqlite3
import subprocess
import urllib.request
import urllib.error
from pathlib import Path
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple, Set, Any, Callable

if sys.platform.startswith("win"):
    import ctypes
    from ctypes import wintypes
    import winreg

try:
    import websocket
except ImportError:
    websocket = None

from core.process_utils import register_pid, unregister_pid, terminate_process_tree
from core.registry_store import RegistryStore, get_registry_store

COOKIES_SECTION = "Cookies"
PINNED_SECTION = r"Cookies\PinnedBrowser"
SHORTCUT_BACKUPS_SECTION = r"CookHook\ShortcutBackups"
CDP_JUNCTIONS_SECTION = r"CookHook\CdpJunctions"

CDP_DEFAULT_PORT = 9222
CDP_PORT_RANGE = range(9222, 9231)

ALLOWED_DOMAINS = [
    "youtube.com",
    ".youtube.com",
    "music.youtube.com",
    ".music.youtube.com",
    "www.youtube.com",
    "google.com",
    ".google.com",
]

BLOCKED_COOKIE_NAMES = [
    "ACCOUNT_CHOOSER",
    "LSID",
]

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
        port_info = f" [CDP {self.cdp_port}]" if self.cdp_port else ""
        run_info = " [running]" if self.is_running else ""
        portab = " [Portable]" if self.is_portable else ""
        return f"{self.browser_name} ({label}){portab}{run_info}{port_info}"


@dataclass
class ShortcutItem:
    shortcut_path: Path
    target_exe: Path
    browser_name: str
    container: str
    arguments: str
    is_patched: bool
    cdp_port: Optional[int] = None
    kind: str = "lnk"  # "lnk" | "registry"
    reg_subkey: Optional[str] = None
    has_cdp_user_data: bool = False

    @property
    def item_id(self) -> str:
        if self.kind == "registry" and self.reg_subkey:
            return f"reg://{self.reg_subkey}"
        return str(self.shortcut_path)

    @property
    def display_path(self) -> str:
        if self.kind == "registry" and self.reg_subkey:
            return f"HKCU\\{self.reg_subkey}"
        return str(self.shortcut_path)

    @property
    def path(self) -> Path:
        return self.shortcut_path

    @property
    def location_label(self) -> str:
        return self.container


@dataclass
class CookhookResult:
    success: bool
    status: str
    total_cookies: int = 0
    youtube_cookies: int = 0
    raw_netscape: str = ""
    browser_used: Optional[str] = None
    account_yt: Optional[AccountProfile] = None
    error: Optional[str] = None
    error_code: Optional[str] = None


# ==============================================================================
# Process & Browser Scanner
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
        return "Helium Browser (Chrome)"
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
                # Only scan local fixed (3) and removable (2) drives; skip slow cloud/network mounts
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
    for child in user_data_dir.iterdir():
        if child.is_dir() and (child.name == "Default" or child.name.startswith("Profile ")):
            profiles.append((profile_names_map.get(child.name, child.name), child.name, child))
    if not profiles and (user_data_dir / "Network" / "Cookies").exists():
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
                    if full_p.is_dir():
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
    if k32.Process32FirstW(h, ctypes.byref(pe)):
        while True:
            exe = pe.szExeFile.lower()
            if exe in target_exes:
                pid = pe.th32ProcessID
                h_proc = k32.OpenProcess(0x1000, False, pid)
                if h_proc:
                    buf = ctypes.create_unicode_buffer(1024)
                    size = wintypes.DWORD(1024)
                    if k32.QueryFullProcessImageNameW(h_proc, 0, buf, ctypes.byref(size)):
                        full_path = Path(buf.value).resolve()
                        if full_path not in found_map:
                            found_map[full_path] = {"exe": exe, "pids": set(), "has_window": False}
                        found_map[full_path]["pids"].add(pid)
                        if pid in pids_with_windows:
                            found_map[full_path]["has_window"] = True
                    k32.CloseHandle(h_proc)
            if not k32.Process32NextW(h, ctypes.byref(pe)):
                break
    k32.CloseHandle(h)
    return found_map


def get_listening_tcp_ports() -> Optional[Set[int]]:
    """Returns all TCP ports currently in LISTEN state via Win32 iphlpapi (~0.5ms), or None if unavailable."""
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
            if row.dwState == 2:  # MIB_TCP_STATE_LISTEN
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


def find_free_port(start_port: int = 9222, max_port: int = 9250) -> int:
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


def scan_all_browser_profiles() -> List[BrowserProfileEntry]:
    results: List[BrowserProfileEntry] = []
    seen_combinations: Set[Tuple[str, str]] = set()
    running_info = scan_running_processes_info()
    cdp_open, active_port, _ = check_cdp_status()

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
        Path(local_app) / "Programs" / "Opera" / "opera.exe",
        Path(local_app) / "Programs" / "Opera GX" / "opera.exe",
        Path(local_app) / "Vivaldi" / "Application" / "vivaldi.exe",
    ]
    for sc in standard_candidates:
        if sc.is_file():
            registered_exes.add(sc.resolve())

    portable_search_roots = []
    for d in get_available_windows_drives():
        portable_search_roots.extend([
            Path(d),
            Path(d) / "PortableApps",
            Path(d) / "Browsers",
            Path(d) / "Browser",
        ])
    user_home = Path.home()
    portable_search_roots.extend([user_home / "Downloads", user_home / "Desktop", user_home / "PortableApps"])
    for root_p in portable_search_roots:
        if not root_p.is_dir():
            continue
        try:
            for item in root_p.iterdir():
                if item.is_dir():
                    lower_name = item.name.lower()
                    if any(k in lower_name for k in ("chrome", "brave", "firefox", "browser", "opera", "helium")):
                        for sub_exe in item.glob("*.exe"):
                            if sub_exe.is_file():
                                registered_exes.add(sub_exe.resolve())
                        app_dir = item / "App"
                        if app_dir.is_dir():
                            for sub_exe in app_dir.glob("**/*.exe"):
                                if sub_exe.name.lower() in (CHROMIUM_EXE_NAMES | GECKO_EXE_NAMES):
                                    registered_exes.add(sub_exe.resolve())
        except Exception:
            pass

    all_target_exes = set(registered_exes) | set(running_info.keys())
    for exe_path in all_target_exes:
        if not exe_path.is_file():
            continue
        exe_name = exe_path.name.lower()
        exe_dir = exe_path.parent
        engine = detect_engine_by_directory(exe_dir)
        if not engine:
            if any(k in exe_name for k in ("firefox", "waterfox", "floorp", "librewolf", "palemoon")):
                engine = "gecko"
            elif (exe_dir / "App" / "Firefox64" / "xul.dll").exists() or (exe_dir / "App" / "Firefox" / "xul.dll").exists():
                engine = "gecko"
            else:
                engine = "chromium"

        disp_name = get_browser_display_name(str(exe_path), exe_name)
        is_portab = "portable" in str(exe_path).lower() or (exe_dir.parent / "Data").is_dir() or (exe_dir / "Data").is_dir()
        run_state = running_info.get(exe_path, {})
        is_run = bool(run_state.get("has_window", False) or run_state.get("pids"))
        pids = list(run_state.get("pids", []))

        browser_cdp = None
        if engine == "chromium" and is_run and cdp_open and active_port:
            port_pid = get_pid_for_port(active_port)
            if port_pid and (port_pid in pids or (get_exe_for_pid(port_pid) == exe_path.resolve())):
                browser_cdp = active_port

        profiles: List[Tuple[str, str, Path]] = []
        if engine == "chromium":
            user_data_candidates = [
                exe_dir.parent / "Data" / "profile",
                exe_dir / "Data" / "profile",
                exe_dir.parent / "User Data",
                exe_dir / "User Data",
            ]
            if "chrome" in exe_name:
                user_data_candidates.append(Path(local_app) / "Google" / "Chrome" / "User Data")
            elif "msedge" in exe_name:
                user_data_candidates.append(Path(local_app) / "Microsoft" / "Edge" / "User Data")
            elif "brave" in exe_name:
                user_data_candidates.append(Path(local_app) / "BraveSoftware" / "Brave-Browser" / "User Data")
            elif "helium" in str(exe_path).lower():
                user_data_candidates.append(Path(local_app) / "imput" / "Helium" / "User Data")
            elif "yandex" in str(exe_path).lower() or exe_name == "browser.exe":
                user_data_candidates.append(Path(local_app) / "Yandex" / "YandexBrowser" / "User Data")

            for ud in user_data_candidates:
                if ud.is_dir():
                    profs = find_chromium_profiles(ud)
                    if profs:
                        profiles.extend(profs)
                        break
            if not profiles:
                profiles.append(("Default", "Default", exe_dir))
        else:
            gecko_candidates = [
                exe_dir / "Data" / "profile",
                exe_dir.parent / "Data" / "profile",
                exe_dir.parent.parent / "Data" / "profile",
                Path(os.environ.get("APPDATA", "")) / "Mozilla" / "Firefox",
                Path(os.environ.get("APPDATA", "")) / "Waterfox",
                Path(os.environ.get("APPDATA", "")) / "Floorp",
            ]
            for gd in gecko_candidates:
                if gd.is_dir():
                    profs = find_gecko_profiles(gd)
                    if profs:
                        profiles.extend(profs)
                        break
            if not profiles:
                profiles.append(("default-release", "default-release", exe_dir))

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

    results.sort(key=lambda b: (not (b.is_running and b.cdp_port), not b.is_running, b.browser_name.lower()))
    return results


# ==============================================================================
# CDP & Gecko Extraction
# ==============================================================================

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


def fetch_cookies_via_cdp(ws_url: str, timeout: float = 7.0) -> List[dict]:
    if not websocket:
        raise RuntimeError("Модуль websocket-client не установлен")
    ws = websocket.create_connection(ws_url, timeout=timeout, suppress_origin=True)
    try:
        ws.send(json.dumps({"id": 1, "method": "Storage.getCookies"}))
        cookies = []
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


def launch_browser_headless(
    exe_path: Path,
    port: int = CDP_DEFAULT_PORT,
    profile_path: Optional[Path] = None,
    profile_name: Optional[str] = None,
) -> Tuple[subprocess.Popen, Optional[Path], Optional[str]]:
    temp_ud: Optional[Path] = None
    prof_name: Optional[str] = None
    cmd = [
        str(exe_path),
        "--headless=new",
        f"--remote-debugging-port={port}",
        "--remote-debugging-address=127.0.0.1",
        "--remote-allow-origins=*",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-sync",
        "--disable-features=Translate,OptimizationHints,MediaRouter",
    ]
    try:
        if profile_path and Path(profile_path).exists():
            p_path = Path(profile_path)
            real_ud = p_path.parent
            prof_name = profile_name or p_path.name
            temp_ud = Path(tempfile.mkdtemp(prefix="cookhook_cdp_"))
            local_state = real_ud / "Local State"
            if local_state.is_file():
                shutil.copy2(local_state, temp_ud / "Local State")
            if sys.platform == "win32":
                import _winapi
                _winapi.CreateJunction(str(p_path), str(temp_ud / prof_name))
            cmd.append(f"--user-data-dir={temp_ud}")
            cmd.append(f"--profile-directory={prof_name}")
        else:
            temp_ud = Path(tempfile.mkdtemp(prefix="cookhook_cdp_"))
            cmd.append(f"--user-data-dir={temp_ud}")
    except Exception:
        pass

    creationflags = 0x08000000 | 0x00000200 if sys.platform == "win32" else 0
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=creationflags)
    register_pid(proc.pid)
    return proc, temp_ud, prof_name


def close_browser_gracefully(
    proc: Optional[subprocess.Popen],
    pid: Optional[int] = None,
    shadow_dir: Optional[Path] = None,
    prof_name: Optional[str] = None,
) -> None:
    target_pid = pid or (proc.pid if proc else None)
    if target_pid:
        unregister_pid(target_pid)
    if proc:
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=0.5)
            except Exception:
                pass
    if target_pid:
        terminate_process_tree(target_pid, timeout=1.0)
    if shadow_dir and Path(shadow_dir).exists():
        try:
            if prof_name and sys.platform == "win32":
                junc = Path(shadow_dir) / prof_name
                if junc.exists():
                    try:
                        junc.rmdir()
                    except Exception:
                        pass
            shutil.rmtree(shadow_dir, ignore_errors=True)
        except Exception:
            pass


def read_firefox_cookies(profile_path: Path) -> List[dict]:
    cookies: List[dict] = []
    db_path = profile_path / "cookies.sqlite"
    if not db_path.is_file():
        return cookies
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_db = Path(tmp_dir) / "shadow_cookies.sqlite"
        for suffix in ("", "-wal", "-shm"):
            src_f = profile_path / f"cookies.sqlite{suffix}"
            if src_f.exists():
                try:
                    shutil.copyfile(src_f, Path(tmp_dir) / f"shadow_cookies.sqlite{suffix}")
                except Exception:
                    pass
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
            conn.close()
        except Exception:
            pass
    return cookies


# ==============================================================================
# Netscape conversion & Registry Persistence
# ==============================================================================

def convert_to_netscape(cookies: List[dict]) -> Tuple[str, int]:
    """Filters and converts cookies to Netscape format (YouTube & Google Auth only)."""
    lines = [
        "# Netscape HTTP Cookie File",
        "# Generated via CookHook (YouTube & Google Auth only)",
        "",
    ]
    yt_count = 0
    for c in cookies:
        domain = c.get("domain", "")
        name = c.get("name", "")
        if not any(domain.endswith(allowed) for allowed in ALLOWED_DOMAINS):
            continue
        if name in BLOCKED_COOKIE_NAMES:
            continue
        if "google.com" in domain and name not in GOOGLE_AUTH_COOKIE_NAMES:
            continue
        include_sub = "TRUE" if domain.startswith(".") else "FALSE"
        path = c.get("path", "/")
        secure = "TRUE" if c.get("secure", False) else "FALSE"
        expires = c.get("expires", -1)
        if expires is None or expires <= 0:
            expires = int(time.time()) + 31536000
        else:
            expires = int(expires)
        value = str(c.get("value", "")).replace("\r", "").replace("\n", "").replace("\t", " ")
        clean_name = str(name).replace("\r", "").replace("\n", "").replace("\t", " ")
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
# On-Demand YouTube Account Verification
# ==============================================================================

def verify_youtube_account(netscape_text: str, timeout: float = 4.0) -> Optional[AccountProfile]:
    sapisid = None
    cookies_dict: Dict[str, str] = {}
    for line in netscape_text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7:
            domain, name, val = parts[0], parts[5], parts[6]
            if "youtube.com" in domain or ("google.com" in domain and name in GOOGLE_AUTH_COOKIE_NAMES):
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
    req_body = json.dumps({"context": {"client": {"clientName": "WEB", "clientVersion": "2.20240101.00.00"}}}).encode("utf-8")

    req = urllib.request.Request(
        "https://www.youtube.com/youtubei/v1/account/account_menu",
        data=req_body,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
            "Authorization": auth_header,
            "X-Origin": origin,
            "Origin": origin,
            "Cookie": cookie_header_val,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                res_data = json.loads(resp.read().decode("utf-8", errors="replace"))
                for action in res_data.get("actions", []):
                    header = action.get("openPopupAction", {}).get("popup", {}).get("multiPageMenuRenderer", {}).get("header", {})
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
    except Exception:
        pass
    return AccountProfile(platform="youtube", authenticated=True, name="Авторизован")


# ==============================================================================
# Windows Shortcut (.lnk), Registry URL Handler & Reverse CDP Junction Manager
# ==============================================================================

def _shortcut_backup_key(identifier: Any) -> str:
    norm = str(identifier).strip().lower()
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()


def _com_init() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import pythoncom
        pythoncom.CoInitialize()
        return True
    except Exception:
        return False


def _com_uninit(did_init: bool) -> None:
    if not did_init:
        return
    try:
        import pythoncom
        pythoncom.CoUninitialize()
    except Exception:
        pass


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


def _is_gecko_exe(exe_path: Path) -> bool:
    exe_lower = exe_path.name.lower()
    if exe_lower in GECKO_EXE_NAMES:
        return True
    if any(k in exe_lower for k in ("firefox", "waterfox", "floorp", "librewolf", "palemoon")):
        return True
    return detect_engine_by_directory(exe_path.parent) == "gecko"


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
    elif "chrome" in exe_name and local_app:
        candidates.append(Path(local_app) / "Google" / "Chrome" / "User Data")

    for cand in candidates:
        real_cand = cand.with_name(f"{cand.name} Real")
        if cand.exists() or _is_reparse_point(cand) or real_cand.is_dir():
            return cand
    return None


def is_browser_exe_running(exe_path: Path) -> bool:
    try:
        resolved = exe_path.resolve()
    except Exception:
        resolved = exe_path
    running = scan_running_processes_info()
    return resolved in running


def close_browser_exe(exe_path: Path, wait_s: float = 4.0) -> bool:
    """Gracefully closes all processes of the given browser executable and waits for exit."""
    try:
        resolved = exe_path.resolve()
    except Exception:
        resolved = exe_path
    running = scan_running_processes_info()
    info = running.get(resolved)
    if not info:
        return True
    for pid in list(info.get("pids", [])):
        close_browser_gracefully(None, pid=pid)
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if not is_browser_exe_running(resolved):
            time.sleep(0.25)
            return True
        time.sleep(0.15)
    return not is_browser_exe_running(resolved)


def ensure_reverse_cdp_junction(
    exe_path: Path,
    store: Optional[RegistryStore] = None,
    allow_close_browser: bool = False,
    user_data_override: Optional[Path] = None,
    check_running: bool = True,
) -> Tuple[bool, Optional[Path], str, str]:
    """
    Sets up a Chromium 136+ safe Reverse NTFS Junction:
      1. Atomically renames 'User Data' -> 'User Data Real'
      2. Creates NTFS junction 'User Data' -> 'User Data Real'
    Then shortcuts/registry pass --user-data-dir='...\\User Data Real'.
    Returns (ok, real_user_data_dir, error_msg, error_code).
    """
    if sys.platform != "win32":
        return True, None, "", ""

    reg = store or get_registry_store()
    user_data = user_data_override or resolve_chromium_user_data_dir(exe_path)
    if user_data is None:
        return True, None, "", ""

    real_dir = user_data.with_name(f"{user_data.name} Real")
    jkey = _shortcut_backup_key(user_data)

    # Already configured cleanly
    if real_dir.is_dir() and _is_reparse_point(user_data):
        if not reg.has_value(CDP_JUNCTIONS_SECTION, jkey):
            reg.set_json(
                CDP_JUNCTIONS_SECTION,
                jkey,
                {
                    "user_data": str(user_data),
                    "real_dir": str(real_dir),
                    "exe_path": str(exe_path),
                    "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                },
            )
        return True, real_dir, "", ""

    # Safety: refuse to touch if real_dir already exists independently
    if real_dir.exists() and not _is_reparse_point(user_data):
        return False, None, f"Папка '{real_dir.name}' уже существует отдельно от '{user_data.name}'", "CONFLICT"

    if not user_data.is_dir():
        return True, None, "", ""

    if check_running and is_browser_exe_running(exe_path):
        bname = get_browser_display_name(str(exe_path), exe_path.name.lower())
        if not allow_close_browser:
            return (
                False,
                None,
                f"Закройте {bname} для настройки User Data Real (обход защиты CDP в Chromium 136+)",
                "BROWSER_RUNNING",
            )
        if not close_browser_exe(exe_path):
            return False, None, f"Не удалось закрыть {bname}. Закройте браузер вручную и повторите.", "CLOSE_FAILED"

    try:
        os.rename(str(user_data), str(real_dir))
    except OSError as e:
        return False, None, f"Не удалось переименовать User Data (закройте браузер): {e}", "RENAME_FAILED"

    try:
        import _winapi
        _winapi.CreateJunction(str(real_dir), str(user_data))
    except Exception as e:
        # Rollback immediately so the profile is never left renamed without a junction
        try:
            os.rename(str(real_dir), str(user_data))
        except Exception:
            pass
        return False, None, f"Не удалось создать NTFS-junction: {e}", "JUNCTION_FAILED"

    reg.set_json(
        CDP_JUNCTIONS_SECTION,
        jkey,
        {
            "user_data": str(user_data),
            "real_dir": str(real_dir),
            "exe_path": str(exe_path),
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        },
    )
    return True, real_dir, "", ""


def revert_reverse_cdp_junction(
    exe_path: Optional[Path] = None,
    user_data_override: Optional[Path] = None,
    store: Optional[RegistryStore] = None,
    allow_close_browser: bool = False,
    check_running: bool = True,
) -> Tuple[bool, str]:
    """Safely removes the 'User Data' junction (rmdir only) and renames 'User Data Real' back."""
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
            return False, "Браузер запущен — обратный junction останется рабочим до закрытия браузера"
        if not close_browser_exe(exe_path):
            return False, "Не удалось закрыть браузер для возврата User Data"

    # Double-check reparse point right before os.rmdir so we NEVER delete a real directory
    if not _is_reparse_point(user_data):
        return False, "User Data не является junction — отмена операции"

    try:
        os.rmdir(str(user_data))
    except OSError as e:
        return False, f"Не удалось удалить junction User Data: {e}"

    try:
        os.rename(str(real_dir), str(user_data))
    except OSError as e:
        # Rollback: restore junction so browser keeps working seamlessly
        try:
            import _winapi
            _winapi.CreateJunction(str(real_dir), str(user_data))
        except Exception:
            pass
        return False, f"Не удалось вернуть папку User Data (junction восстановлен): {e}"

    reg.delete_value(CDP_JUNCTIONS_SECTION, jkey)
    return True, ""


def revert_all_cdp_junctions(store: Optional[RegistryStore] = None, allow_close_browser: bool = False) -> int:
    """Reverts all reverse CDP junctions recorded in registry (used on Restore All / Full Reset)."""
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


def _split_win_args(args: str) -> List[str]:
    """Splits a Windows command-line argument string preserving double-quoted segments."""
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
    """Removes CookHook CDP flags (--remote-debugging-port, --remote-allow-origins, managed --user-data-dir)."""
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


def _build_patched_args(orig_args: str, port: int, user_data_dir: Optional[Path] = None) -> str:
    """Prepends CDP flags BEFORE existing arguments (critical for --single-argument %1)."""
    cleaned = _strip_cdp_flags(orig_args)
    parts = [f"--remote-debugging-port={port}", "--remote-allow-origins=*"]
    if user_data_dir is not None:
        parts.append(f'--user-data-dir="{user_data_dir}"')
    if cleaned:
        parts.append(cleaned)
    return " ".join(parts).strip()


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
    """Splits a Windows shell open command into (exe_path_unquoted, args_str)."""
    s = (command or "").strip()
    if not s:
        return "", ""
    if s.startswith('"'):
        end_q = s.find('"', 1)
        if end_q != -1:
            return s[1:end_q].strip(), s[end_q + 1:].strip()
    parts = s.split(None, 1)
    return parts[0].strip(), (parts[1].strip() if len(parts) > 1 else "")


def _get_default_url_progids() -> Set[str]:
    progids: Set[str] = set()
    if sys.platform != "win32":
        return progids
    for proto in ("http", "https"):
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                rf"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\{proto}\UserChoice",
            ) as k:
                val, _ = winreg.QueryValueEx(k, "ProgId")
                if val:
                    progids.add(str(val).strip().lower())
        except OSError:
            pass
    return progids


def scan_registry_url_handlers() -> List[ShortcutItem]:
    """Scans HKCU\\Software\\Classes\\*\\shell\\open\\command for Chromium URL/HTML handlers."""
    handlers: List[ShortcutItem] = []
    if sys.platform != "win32":
        return handlers

    default_progids = _get_default_url_progids()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Classes") as root:
            idx = 0
            while True:
                try:
                    cls_name = winreg.EnumKey(root, idx)
                    idx += 1
                except OSError:
                    break
                cls_low = cls_name.lower()
                if cls_low.startswith(".") or "pdf" in cls_low:
                    continue
                if cls_low not in default_progids and not any(
                    k in cls_low
                    for k in ("chrome", "helium", "brave", "edge", "vivaldi", "opera", "yandex", "chromium", "thorium", "supermium", "browser")
                ):
                    continue
                subkey = rf"Software\Classes\{cls_name}\shell\open\command"
                try:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as cmd_k:
                        raw_cmd, _ = winreg.QueryValueEx(cmd_k, "")
                except OSError:
                    continue

                exe_str, args_str = _split_reg_command(str(raw_cmd or ""))
                if not exe_str.lower().endswith(".exe"):
                    continue
                target_p = Path(exe_str)
                exe_lower = target_p.name.lower()
                lower_target = exe_str.lower()
                if _is_gecko_exe(target_p):
                    continue
                is_chromium = (
                    exe_lower in CHROMIUM_EXE_NAMES
                    or any(k in lower_target for k in ("chrome", "helium", "brave", "opera", "vivaldi", "edge", "yandex"))
                )
                if not is_chromium or not target_p.is_file():
                    continue

                is_patched, cdp_port, has_ud = _parse_cdp_flags(args_str)
                is_default = cls_low in default_progids
                label = "Реестр (URL по умолчанию)" if is_default else f"Реестр ({cls_name})"
                handlers.append(
                    ShortcutItem(
                        shortcut_path=Path(f"HKCU\\{subkey}"),
                        target_exe=target_p,
                        browser_name=get_browser_display_name(str(target_p), exe_lower),
                        container=label,
                        arguments=args_str,
                        is_patched=is_patched,
                        cdp_port=cdp_port,
                        kind="registry",
                        reg_subkey=subkey,
                        has_cdp_user_data=has_ud,
                    )
                )
    except OSError:
        pass

    handlers.sort(key=lambda h: (0 if "по умолчанию" in h.container else 1, h.browser_name.lower(), h.container.lower()))
    return handlers


def scan_shortcuts(include_registry: bool = True) -> List[ShortcutItem]:
    shortcuts: List[ShortcutItem] = []
    if sys.platform != "win32":
        return shortcuts
    com_inited = _com_init()
    try:
        try:
            import win32com.client
            sh = win32com.client.Dispatch("WScript.Shell")
        except Exception:
            sh = None

        if sh is not None:
            containers = [
                ("Рабочий стол", Path.home() / "Desktop"),
                ("Общий рабочий стол", Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / "Desktop"),
                ("Панель задач", Path(os.environ.get("APPDATA", "")) / r"Microsoft\Internet Explorer\Quick Launch\User Pinned\TaskBar"),
                ("Быстрый запуск", Path(os.environ.get("APPDATA", "")) / r"Microsoft\Internet Explorer\Quick Launch"),
                ("Меню Пуск", Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs"),
                ("Общее меню Пуск", Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / r"Microsoft\Windows\Start Menu\Programs"),
                ("Автозагрузка", Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs\Startup"),
            ]
            seen_paths: Set[str] = set()
            for c_name, c_dir in containers:
                if not c_dir.is_dir():
                    continue
                try:
                    for lnk in c_dir.rglob("*.lnk"):
                        try:
                            lnk_res = str(lnk.resolve()).lower()
                        except Exception:
                            lnk_res = str(lnk).lower()
                        if lnk_res in seen_paths:
                            continue
                        seen_paths.add(lnk_res)
                        try:
                            sc = sh.CreateShortcut(str(lnk))
                            target = str(sc.TargetPath or "").strip()
                            if not target.lower().endswith(".exe"):
                                continue
                            target_p = Path(target)
                            exe_lower = target_p.name.lower()
                            lower_target = target.lower()
                            is_browser = (
                                exe_lower in CHROMIUM_EXE_NAMES
                                or any(k in lower_target for k in ("chrome", "helium", "brave", "browser", "opera", "vivaldi", "edge"))
                            )
                            if not is_browser or _is_gecko_exe(target_p):
                                continue
                            args = str(sc.Arguments or "").strip()
                            is_patched, cdp_port, has_ud = _parse_cdp_flags(args)
                            shortcuts.append(
                                ShortcutItem(
                                    shortcut_path=lnk,
                                    target_exe=target_p,
                                    browser_name=get_browser_display_name(str(target_p), exe_lower),
                                    container=c_name,
                                    arguments=args,
                                    is_patched=is_patched,
                                    cdp_port=cdp_port,
                                    kind="lnk",
                                    has_cdp_user_data=has_ud,
                                )
                            )
                        except Exception:
                            pass
                except Exception:
                    pass
    finally:
        _com_uninit(com_inited)

    if include_registry:
        shortcuts.extend(scan_registry_url_handlers())

    return shortcuts


def _save_shortcuts_elevated(updates: List[Tuple[Path, str]]) -> Tuple[bool, str]:
    """Patches protected .lnk shortcuts (e.g. ProgramData / Public Desktop) in a single UAC prompt."""
    if sys.platform != "win32" or not updates:
        return False, "Нет ярлыков для обновления"

    tmp_dir = Path(tempfile.mkdtemp(prefix="cookhook_uac_"))
    data_file = tmp_dir / "updates.json"
    ps_file = tmp_dir / "apply.ps1"
    try:
        payload = [{"path": str(p), "args": str(a)} for p, a in updates]
        data_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        ps_script = (
            "$ErrorActionPreference = 'Stop'\n"
            f"$items = Get-Content -LiteralPath '{data_file}' -Raw -Encoding UTF8 | ConvertFrom-Json\n"
            "$ws = New-Object -ComObject WScript.Shell\n"
            "foreach ($it in @($items)) {\n"
            "  $sc = $ws.CreateShortcut($it.path)\n"
            "  $sc.Arguments = [string]$it.args\n"
            "  $sc.Save()\n"
            "}\n"
        )
        ps_file.write_text(ps_script, encoding="utf-8-sig")

        class SHELLEXECUTEINFOW(ctypes.Structure):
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

        SEE_MASK_NOCLOSEPROCESS = 0x00000040
        sei = SHELLEXECUTEINFOW()
        sei.cbSize = ctypes.sizeof(SHELLEXECUTEINFOW)
        sei.fMask = SEE_MASK_NOCLOSEPROCESS
        sei.lpVerb = "runas"
        sei.lpFile = "powershell.exe"
        sei.lpParameters = f'-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{ps_file}"'
        sei.nShow = 0  # SW_HIDE

        shell32 = ctypes.windll.shell32
        k32 = ctypes.windll.kernel32
        if not shell32.ShellExecuteExW(ctypes.byref(sei)):
            err_code = k32.GetLastError()
            if err_code == 1223:
                return False, "Запрос прав администратора отменён"
            return False, f"Не удалось запросить права администратора (код {err_code})"

        if sei.hProcess:
            try:
                k32.WaitForSingleObject(sei.hProcess, 15000)
                exit_code = wintypes.DWORD(1)
                k32.GetExitCodeProcess(sei.hProcess, ctypes.byref(exit_code))
                if exit_code.value != 0:
                    return False, f"Ошибка сохранения системного ярлыка (код {exit_code.value})"
            finally:
                k32.CloseHandle(sei.hProcess)
        return True, ""
    except Exception as e:
        return False, f"Ошибка UAC-патчинга: {e}"
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _save_shortcut_wscript(shortcut_path: Path, new_arguments: str, allow_uac: bool = True) -> Tuple[bool, str]:
    if sys.platform != "win32":
        return False, "Поддерживается только на Windows"
    com_inited = _com_init()
    try:
        try:
            import win32com.client
            sh = win32com.client.Dispatch("WScript.Shell")
            sc = sh.CreateShortcut(str(shortcut_path))
            sc.Arguments = new_arguments
            sc.Save()
            return True, ""
        except Exception as direct_err:
            if allow_uac:
                return _save_shortcuts_elevated([(shortcut_path, new_arguments)])
            return False, str(direct_err)
    finally:
        _com_uninit(com_inited)


def _save_registry_command(reg_subkey: str, target_exe: Path, new_arguments: str) -> Tuple[bool, str]:
    if sys.platform != "win32":
        return False, "Поддерживается только на Windows"
    full_cmd = f'"{target_exe}" {new_arguments}'.strip()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_subkey, 0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, full_cmd)
        return True, ""
    except OSError as e:
        return False, f"Ошибка записи реестра HKCU\\{reg_subkey}: {e}"


def patch_shortcut_detailed(
    item: ShortcutItem,
    port: int = CDP_DEFAULT_PORT,
    store: Optional[RegistryStore] = None,
    allow_close_browser: bool = False,
    allow_uac: bool = True,
    setup_junction: bool = True,
    user_data_dir_override: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Patches a .lnk shortcut or HKCU registry URL handler with CDP flags + Reverse Junction --user-data-dir.
    Returns dict: {ok, error, error_code, browser_name, exe_path}.
    """
    reg = store or get_registry_store()
    real_user_data: Optional[Path] = user_data_dir_override

    if setup_junction and real_user_data is None:
        j_ok, real_user_data, j_err, j_code = ensure_reverse_cdp_junction(
            item.target_exe,
            store=reg,
            allow_close_browser=allow_close_browser,
        )
        if not j_ok:
            return {
                "ok": False,
                "error": j_err,
                "error_code": j_code,
                "browser_name": item.browser_name,
                "exe_path": str(item.target_exe),
            }

    bkey = _shortcut_backup_key(item.item_id)
    if not reg.has_value(SHORTCUT_BACKUPS_SECTION, bkey):
        reg.set_json(
            SHORTCUT_BACKUPS_SECTION,
            bkey,
            {
                "id": item.item_id,
                "kind": item.kind,
                "path": str(item.shortcut_path),
                "reg_subkey": item.reg_subkey or "",
                "original_arguments": item.arguments,
                "target_path": str(item.target_exe),
                "patched_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            },
        )

    new_args = _build_patched_args(item.arguments, port=port, user_data_dir=real_user_data)
    if item.kind == "registry" and item.reg_subkey:
        ok, err = _save_registry_command(item.reg_subkey, item.target_exe, new_args)
    else:
        ok, err = _save_shortcut_wscript(item.shortcut_path, new_args, allow_uac=allow_uac)

    if ok:
        item.arguments = new_args
        item.is_patched = True
        item.cdp_port = port
        item.has_cdp_user_data = real_user_data is not None
        return {"ok": True, "error": "", "error_code": ""}
    return {"ok": False, "error": err or "Не удалось сохранить ярлык", "error_code": "SAVE_FAILED"}


def unpatch_shortcut_detailed(
    item: ShortcutItem,
    store: Optional[RegistryStore] = None,
    allow_uac: bool = True,
) -> Dict[str, Any]:
    """Restores original arguments of a .lnk shortcut or HKCU registry URL handler."""
    reg = store or get_registry_store()
    bkey = _shortcut_backup_key(item.item_id)
    backup = reg.get_json(SHORTCUT_BACKUPS_SECTION, bkey) or {}
    # Fallback for legacy backup keys hashed from shortcut_path
    if not backup:
        legacy_key = _shortcut_backup_key(item.shortcut_path)
        backup = reg.get_json(SHORTCUT_BACKUPS_SECTION, legacy_key) or {}
        if backup:
            bkey = legacy_key

    if "original_arguments" in backup:
        orig_args = str(backup.get("original_arguments") or "")
    else:
        orig_args = _strip_cdp_flags(item.arguments)

    if item.kind == "registry" and item.reg_subkey:
        ok, err = _save_registry_command(item.reg_subkey, item.target_exe, orig_args)
    else:
        ok, err = _save_shortcut_wscript(item.shortcut_path, orig_args, allow_uac=allow_uac)

    if ok:
        item.arguments = orig_args
        item.is_patched = False
        item.cdp_port = None
        item.has_cdp_user_data = False
        reg.delete_value(SHORTCUT_BACKUPS_SECTION, bkey)
        return {"ok": True, "error": "", "error_code": ""}
    return {"ok": False, "error": err or "Не удалось восстановить ярлык", "error_code": "SAVE_FAILED"}


def patch_shortcut(item: ShortcutItem, port: int = CDP_DEFAULT_PORT, store: Optional[RegistryStore] = None) -> bool:
    return bool(patch_shortcut_detailed(item, port=port, store=store).get("ok"))


def unpatch_shortcut(item: ShortcutItem, store: Optional[RegistryStore] = None) -> bool:
    return bool(unpatch_shortcut_detailed(item, store=store).get("ok"))


def patch_many_shortcuts(
    items: List[ShortcutItem],
    do_patch: bool,
    port: int = CDP_DEFAULT_PORT,
    store: Optional[RegistryStore] = None,
    allow_close_browser: bool = False,
) -> Dict[str, Any]:
    """
    Patches or restores a batch of shortcuts & registry URL handlers.
    Batches any UAC-protected .lnk updates into a single UAC prompt.
    """
    reg = store or get_registry_store()
    affected = 0
    failed = 0
    errors: List[str] = []
    running_browsers: List[str] = []
    uac_pending: List[Tuple[ShortcutItem, str, Optional[Path], str]] = []

    if do_patch:
        # 1. Ensure reverse junctions once per unique Chromium browser exe
        junction_cache: Dict[str, Tuple[bool, Optional[Path], str, str]] = {}
        for item in items:
            if item.is_patched:
                continue
            exe_key = str(item.target_exe).lower()
            if exe_key not in junction_cache:
                junction_cache[exe_key] = ensure_reverse_cdp_junction(
                    item.target_exe,
                    store=reg,
                    allow_close_browser=allow_close_browser,
                )
            j_ok, real_ud, j_err, j_code = junction_cache[exe_key]
            if not j_ok:
                if j_code == "BROWSER_RUNNING" and item.browser_name not in running_browsers:
                    running_browsers.append(item.browser_name)
                failed += 1
                if j_err and j_err not in errors:
                    errors.append(j_err)
                continue

            res = patch_shortcut_detailed(
                item,
                port=port,
                store=reg,
                allow_close_browser=allow_close_browser,
                allow_uac=False,
                setup_junction=False,
                user_data_dir_override=real_ud,
            )
            if res.get("ok"):
                affected += 1
            elif item.kind == "lnk":
                new_args = _build_patched_args(item.arguments, port=port, user_data_dir=real_ud)
                uac_pending.append((item, new_args, real_ud, _shortcut_backup_key(item.item_id)))
            else:
                failed += 1
                if res.get("error"):
                    errors.append(res["error"])

        if uac_pending:
            uac_ok, uac_err = _save_shortcuts_elevated([(it.shortcut_path, args) for it, args, _, _ in uac_pending])
            if uac_ok:
                for it, args, real_ud, _ in uac_pending:
                    it.arguments = args
                    it.is_patched = True
                    it.cdp_port = port
                    it.has_cdp_user_data = real_ud is not None
                    affected += 1
            else:
                failed += len(uac_pending)
                if uac_err:
                    errors.append(uac_err)
    else:
        for item in items:
            if not item.is_patched:
                continue
            res = unpatch_shortcut_detailed(item, store=reg, allow_uac=False)
            if res.get("ok"):
                affected += 1
            elif item.kind == "lnk":
                bkey = _shortcut_backup_key(item.item_id)
                backup = reg.get_json(SHORTCUT_BACKUPS_SECTION, bkey) or {}
                orig_args = str(backup.get("original_arguments") or "") if "original_arguments" in backup else _strip_cdp_flags(item.arguments)
                uac_pending.append((item, orig_args, None, bkey))
            else:
                failed += 1
                if res.get("error"):
                    errors.append(res["error"])

        if uac_pending:
            uac_ok, uac_err = _save_shortcuts_elevated([(it.shortcut_path, args) for it, args, _, _ in uac_pending])
            if uac_ok:
                for it, args, _, bkey in uac_pending:
                    it.arguments = args
                    it.is_patched = False
                    it.cdp_port = None
                    it.has_cdp_user_data = False
                    reg.delete_value(SHORTCUT_BACKUPS_SECTION, bkey)
                    affected += 1
            else:
                failed += len(uac_pending)
                if uac_err:
                    errors.append(uac_err)

        # If all items are now unpatched, safely try to revert reverse junctions for closed browsers
        if not any(it.is_patched for it in items):
            revert_all_cdp_junctions(store=reg, allow_close_browser=False)

    return {
        "ok": failed == 0 or affected > 0,
        "affected": affected,
        "failed": failed,
        "error": "; ".join(errors[:2]),
        "error_code": "BROWSER_RUNNING" if (running_browsers and affected == 0) else "",
        "running_browsers": running_browsers,
    }


# ==============================================================================
# Main Extraction Orchestrator
# ==============================================================================

def extract_cookies(
    target: Optional[Any] = None,
    allow_restart: bool = False,
    headless: bool = True,
    event_cb: Optional[Callable[[CookhookEvent], None]] = None,
    store: Optional[RegistryStore] = None,
) -> CookhookResult:
    reg = store or get_registry_store()

    def emit(ev_type: str, msg: str, data: Optional[Dict[str, Any]] = None) -> None:
        if event_cb:
            try:
                event_cb(CookhookEvent(event_type=ev_type, message=msg, data=data))
            except Exception:
                pass

    emit(CookhookEventType.STEP_START, "Инициализация сбора кук YouTube...")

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
                emit(CookhookEventType.STEP_ERROR, f"Закрепленный браузер ({b_lbl}) не найден на диске")
                write_cookie_status("error", store=reg)
                return CookhookResult(
                    success=False,
                    status="error",
                    error="Закрепленный браузер не найден",
                    error_code="PINNED_NOT_FOUND",
                )
        elif all_browsers:
            browser_entry = all_browsers[0]

    if not browser_entry:
        emit(CookhookEventType.STEP_ERROR, "Поддерживаемых браузеров не обнаружено")
        write_cookie_status("error", store=reg)
        return CookhookResult(success=False, status="error", error="Браузеры не найдены", error_code="NO_BROWSERS")

    emit(CookhookEventType.STEP_START, f"Выбран браузер: {browser_entry.display_title}")
    write_cookie_status("busy", store=reg, browser=browser_entry.browser_name)

    raw_cookies: List[dict] = []
    if browser_entry.engine == "gecko":
        emit(CookhookEventType.STEP_START, "Чтение профиля Gecko через теневую копию...")
        raw_cookies = read_firefox_cookies(browser_entry.profile_path)
    else:
        browser_has_cdp = False
        active_cdp_port = browser_entry.cdp_port
        ver_data = None
        if browser_entry.is_running and active_cdp_port:
            port_pid = get_pid_for_port(active_cdp_port)
            if port_pid and (port_pid in browser_entry.pids or get_exe_for_pid(port_pid) == browser_entry.exe_path.resolve()):
                opened, vdata = check_cdp_port(port=active_cdp_port)
                if opened and vdata:
                    browser_has_cdp = True
                    ver_data = vdata

        headless_proc = None
        shadow_dir = None
        shadow_prof = None
        try:
            if not browser_has_cdp:
                if browser_entry.is_running:
                    if not allow_restart:
                        emit(
                            CookhookEventType.STEP_WARNING,
                            "Браузер запущен без отладочного порта CDP (пропатчите ярлык или разрешите перезапуск)",
                        )
                        write_cookie_status("error", store=reg)
                        return CookhookResult(
                            success=False,
                            status="error",
                            error="Браузер запущен без порта отладки CDP. Пропатчите ярлык или разрешите перезапуск.",
                            error_code="NO_CDP_ACTIVE",
                        )
                    emit(CookhookEventType.STEP_START, "Мягкий перезапуск браузера...")
                    for p in browser_entry.pids:
                        close_browser_gracefully(None, pid=p)
                    time.sleep(1.0)

                free_port = find_free_port(CDP_DEFAULT_PORT)
                emit(CookhookEventType.STEP_START, f"Запуск скрытого процесса (--headless=new, порт {free_port})...")
                headless_proc, shadow_dir, shadow_prof = launch_browser_headless(
                    browser_entry.exe_path,
                    port=free_port,
                    profile_path=browser_entry.profile_path,
                    profile_name=browser_entry.profile_dir_name or browser_entry.profile_name,
                )
                start_w = time.time()
                while time.time() - start_w < 10.0:
                    opened, vdata = check_cdp_port(port=free_port)
                    if opened and vdata:
                        ver_data = vdata
                        active_cdp_port = free_port
                        browser_has_cdp = True
                        break
                    time.sleep(0.1)

            if not browser_has_cdp or not ver_data:
                emit(CookhookEventType.STEP_ERROR, "Таймаут: отладочный порт браузера не ответил")
                write_cookie_status("error", store=reg)
                return CookhookResult(success=False, status="error", error="Таймаут порта CDP", error_code="CDP_TIMEOUT")

            ws_url = ver_data.get("webSocketDebuggerUrl")
            if not ws_url:
                emit(CookhookEventType.STEP_ERROR, "Не получен webSocketDebuggerUrl")
                write_cookie_status("error", store=reg)
                return CookhookResult(success=False, status="error", error="Нет WebSocket URL", error_code="NO_WS_URL")

            emit(CookhookEventType.STEP_START, "Запрос сессии через CDP WebSocket...")
            raw_cookies = fetch_cookies_via_cdp(ws_url, timeout=7.0)
        finally:
            if headless_proc:
                close_browser_gracefully(headless_proc, shadow_dir=shadow_dir, prof_name=shadow_prof)

    emit(CookhookEventType.STEP_START, "Фильтрация токенов YouTube...")
    netscape_str, yt_count = convert_to_netscape(raw_cookies)
    if yt_count == 0:
        emit(CookhookEventType.STEP_WARNING, "Куки YouTube не найдены (нужна авторизация в браузере)")
        write_cookie_status("error", store=reg)
        return CookhookResult(
            success=False,
            status="no_cookies",
            error="Куки YouTube не найдены (войдите в аккаунт в браузере)",
            error_code="NO_COOKIES",
        )

    session_hash = hashlib.sha256(netscape_str.encode("utf-8")).hexdigest()
    reg.set_compressed_text(COOKIES_SECTION, "NetscapeZlibB64", netscape_str)
    write_cookie_status(
        "ready",
        store=reg,
        browser=browser_entry.browser_name,
        browser_path=str(browser_entry.exe_path),
        browser_exe=browser_entry.exe_path.name.lower(),
        total_cookies=yt_count,
        youtube_cookies=yt_count,
        session_hash=session_hash,
    )

    emit(CookhookEventType.STEP_START, "Проверка аккаунта через InnerTube API...")
    account_yt = verify_youtube_account(netscape_str, timeout=3.0)
    if account_yt and account_yt.authenticated:
        emit(CookhookEventType.ACCOUNT_INFO, f"Аккаунт YouTube: {account_yt.to_summary_str()}")

    emit(CookhookEventType.STEP_SUCCESS, f"Успешно извлечено кук YouTube: {yt_count}")
    return CookhookResult(
        success=True,
        status="ready",
        total_cookies=yt_count,
        youtube_cookies=yt_count,
        raw_netscape=netscape_str,
        browser_used=browser_entry.browser_name,
        account_yt=account_yt,
    )
