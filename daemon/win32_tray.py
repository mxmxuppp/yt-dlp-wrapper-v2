# -*- coding: utf-8 -*-
"""
daemon/win32_tray.py
Zero-dependency Win32 System Tray (ctypes only, no pystray/PIL) with integrated
event-driven clipboard listener (AddClipboardFormatListener + WM_CLIPBOARDUPDATE = 0x031D)
for 0% idle CPU usage.
"""

from __future__ import annotations

import os
import sys
import time
import ctypes
from ctypes import wintypes
import threading
import logging
from pathlib import Path
from typing import Any, Callable, Optional

from core.paths import get_project_root

logger = logging.getLogger("daemon.win32_tray")

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004

WM_USER = 0x0400
WM_TRAYICON = WM_USER + 20
WM_DESTROY = 0x0002
WM_TIMER = 0x0113
WM_CLIPBOARDUPDATE = 0x031D
WM_RBUTTONUP = 0x0205
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203

MSGFLT_ALLOW = 1
_NIM_ADD_MAX_RETRIES = 12
_NIM_ADD_RETRY_DELAY = 0.5
_ID_TIMER_WATCHDOG = 1
_ID_TIMER_RETRY = 2
_WATCHDOG_INTERVAL_MS = 30000
_RETRY_INTERVAL_MS = 750

MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
MF_GRAYED = 0x00000001

TPM_RIGHTBUTTON = 0x0002
TPM_RETURNCMD = 0x0100

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040

ID_OPEN_UI = 1001
ID_SETTINGS = 1002
ID_DOWNLOAD_AUDIO = 1003
ID_DOWNLOAD_VIDEO = 1004
ID_TOGGLE_PROXY = 1005
ID_EXIT = 1006
ID_COPY_LAST_DOWNLOAD = 1007


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uTimeoutOrVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
    ]


WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_longlong, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HICON),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


if sys.platform == "win32":
    user32 = ctypes.windll.user32
    shell32 = ctypes.windll.shell32
    kernel32 = ctypes.windll.kernel32

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = ctypes.c_longlong
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.PostQuitMessage.restype = None
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = ctypes.c_longlong
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.DestroyIcon.argtypes = [wintypes.HICON]
    user32.DestroyIcon.restype = wintypes.BOOL
    user32.CreatePopupMenu.argtypes = []
    user32.CreatePopupMenu.restype = wintypes.HMENU
    user32.DestroyMenu.argtypes = [wintypes.HMENU]
    user32.DestroyMenu.restype = wintypes.BOOL
    user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_uint64, wintypes.LPCWSTR]
    user32.AppendMenuW.restype = wintypes.BOOL
    user32.TrackPopupMenuEx.argtypes = [
        wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.HWND, ctypes.c_void_p
    ]
    user32.TrackPopupMenuEx.restype = wintypes.BOOL
    user32.AddClipboardFormatListener.argtypes = [wintypes.HWND]
    user32.AddClipboardFormatListener.restype = wintypes.BOOL
    user32.RemoveClipboardFormatListener.argtypes = [wintypes.HWND]
    user32.RemoveClipboardFormatListener.restype = wintypes.BOOL
    user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterWindowMessageW.restype = wintypes.UINT
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND
    user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
    user32.SetTimer.restype = ctypes.c_size_t
    user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
    user32.KillTimer.restype = wintypes.BOOL
    try:
        user32.ChangeWindowMessageFilterEx.argtypes = [
            wintypes.HWND, wintypes.UINT, wintypes.DWORD, ctypes.c_void_p
        ]
        user32.ChangeWindowMessageFilterEx.restype = wintypes.BOOL
    except AttributeError:
        pass
    shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
    shell32.Shell_NotifyIconW.restype = wintypes.BOOL


def enable_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass


def is_shift_down() -> bool:
    if sys.platform != "win32":
        return False
    try:
        user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        user32.GetAsyncKeyState.restype = ctypes.c_short
        return bool(user32.GetAsyncKeyState(0x10) & 0x8000)
    except Exception:
        return False


class Win32DaemonTray:
    """Native Win32 System Tray + event-driven WM_CLIPBOARDUPDATE dispatcher."""

    def __init__(
        self,
        on_open_ui: Optional[Callable[..., None]] = None,
        on_open_settings: Optional[Callable[[], None]] = None,
        on_download_audio: Optional[Callable[[str], None]] = None,
        on_download_video: Optional[Callable[[str], None]] = None,
        on_copy_last_download: Optional[Callable[[], None]] = None,
        get_last_download_path: Optional[Callable[[], Optional[str]]] = None,
        on_toggle_proxy: Optional[Callable[[], None]] = None,
        on_clipboard_update: Optional[Callable[[], None]] = None,
        on_exit: Optional[Callable[[], None]] = None,
    ):
        self.on_open_ui = on_open_ui
        self.on_open_settings = on_open_settings
        self.on_download_audio = on_download_audio
        self.on_download_video = on_download_video
        self.on_copy_last_download = on_copy_last_download
        self.get_last_download_path = get_last_download_path
        self.on_toggle_proxy = on_toggle_proxy
        self.on_clipboard_update = on_clipboard_update
        self.on_exit = on_exit

        self.proxy_status: str = "Прокси: OFF"
        self.cookie_status: str = "Нет кук"

        self._hwnd = None
        self._hicon = None
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self._wndproc_ref = None
        self._clipboard_registered = False
        self._wm_taskbar_created: int = 0
        self._icon_added: bool = False
        self._last_shell_tray_hwnd: int = 0
        self._retry_attempts_left: int = 0
        self._nid_lock = threading.Lock()

    def _build_nid(self, hwnd: Any, flags: int) -> NOTIFYICONDATAW:
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = flags
        if flags & NIF_MESSAGE:
            nid.uCallbackMessage = WM_TRAYICON
        if flags & NIF_ICON:
            nid.hIcon = self._hicon
        if flags & NIF_TIP:
            nid.szTip = f"yt-dlp-wrapper ({self.proxy_status})"[:127]
        return nid

    def _get_shell_tray_hwnd(self) -> int:
        if sys.platform != "win32":
            return 0
        try:
            return int(user32.FindWindowW("Shell_TrayWnd", None) or 0)
        except Exception:
            return 0

    def _add_tray_icon(self, hwnd: Any, force_delete_first: bool = False) -> bool:
        if not hwnd or sys.platform != "win32":
            return False
        with self._nid_lock:
            if force_delete_first:
                try:
                    del_nid = self._build_nid(hwnd, 0)
                    shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(del_nid))
                except Exception:
                    pass
            if not self._hicon:
                self._hicon = self._load_icon()
            nid = self._build_nid(hwnd, NIF_MESSAGE | NIF_ICON | NIF_TIP)
            ok = bool(shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)))
            self._icon_added = ok
            if ok:
                shell_hwnd = self._get_shell_tray_hwnd()
                if shell_hwnd:
                    self._last_shell_tray_hwnd = shell_hwnd
            return ok

    def _schedule_retry_timer(self, hwnd: Any, attempts: int = 12) -> None:
        if not hwnd or sys.platform != "win32":
            return
        self._retry_attempts_left = max(self._retry_attempts_left, int(attempts))
        try:
            user32.SetTimer(hwnd, _ID_TIMER_RETRY, _RETRY_INTERVAL_MS, None)
        except Exception:
            pass

    def _stop_retry_timer(self, hwnd: Any) -> None:
        self._retry_attempts_left = 0
        if not hwnd or sys.platform != "win32":
            return
        try:
            user32.KillTimer(hwnd, _ID_TIMER_RETRY)
        except Exception:
            pass

    def _check_tray_health(self, hwnd: Any, reason: str = "watchdog") -> bool:
        """
        Verifies Shell_TrayWnd and our tray icon presence.
        Recovers automatically after Explorer restarts or Windhawk taskbar mod toggles
        even when TaskbarCreated was missed or arrived before the new tray stabilized.
        """
        if not hwnd or not self._running or sys.platform != "win32":
            return False

        shell_hwnd = self._get_shell_tray_hwnd()
        if not shell_hwnd:
            # Explorer is mid-restart; wait for Shell_TrayWnd to come back.
            self._icon_added = False
            self._last_shell_tray_hwnd = 0
            return False

        shell_changed = bool(self._last_shell_tray_hwnd and shell_hwnd != self._last_shell_tray_hwnd)
        if shell_changed or not self._icon_added or not self._last_shell_tray_hwnd:
            ok = self._add_tray_icon(hwnd, force_delete_first=True)
            if ok:
                logger.info("Иконка трея восстановлена (%s, shell_changed=%s).", reason, shell_changed)
                self._ensure_clipboard_listener(hwnd)
            return ok

        # Light presence probe: Shell_NotifyIconW(NIM_MODIFY) returns False if tray dropped our icon.
        with self._nid_lock:
            nid = self._build_nid(hwnd, NIF_TIP)
            alive = bool(shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid)))
        if not alive:
            ok = self._add_tray_icon(hwnd, force_delete_first=True)
            if ok:
                logger.info("Иконка трея пропала и восстановлена (%s).", reason)
                self._ensure_clipboard_listener(hwnd)
            else:
                self._icon_added = False
            return ok

        self._ensure_clipboard_listener(hwnd)
        return True

    def _add_tray_icon_with_retries(self, hwnd: Any) -> bool:
        for attempt in range(_NIM_ADD_MAX_RETRIES):
            if not self._running:
                return False
            if self._add_tray_icon(hwnd):
                if attempt > 0:
                    logger.info("Иконка трея зарегистрирована с попытки %d.", attempt + 1)
                return True
            time.sleep(_NIM_ADD_RETRY_DELAY)
        logger.warning("Не удалось добавить иконку в трей за %d попыток (подхватит watchdog / TaskbarCreated).", _NIM_ADD_MAX_RETRIES)
        return False

    def _ensure_clipboard_listener(self, hwnd: Any) -> None:
        if not hwnd or self._clipboard_registered:
            return
        try:
            self._clipboard_registered = bool(user32.AddClipboardFormatListener(hwnd))
        except Exception:
            self._clipboard_registered = False

    def _load_icon(self) -> Any:
        ico = get_project_root() / "ico" / "icon.ico"
        if ico.is_file():
            hicon = user32.LoadImageW(None, str(ico.resolve()), IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE)
            if hicon:
                return hicon
        return user32.LoadIconW(None, 32512)

    def _wndproc(self, hwnd, msg, wparam, lparam):
        if self._wm_taskbar_created and msg == self._wm_taskbar_created:
            logger.info("Получено TaskbarCreated (перезапуск Проводника) — восстановление иконки трея.")
            self._last_shell_tray_hwnd = 0
            self._icon_added = False
            self._add_tray_icon(hwnd, force_delete_first=True)
            self._ensure_clipboard_listener(hwnd)
            # Re-verify shortly afterwards in case Windhawk/shell mods re-init the tray
            self._schedule_retry_timer(hwnd, attempts=8)
            return 0

        if msg == WM_TIMER:
            if wparam == _ID_TIMER_WATCHDOG:
                self._check_tray_health(hwnd, reason="watchdog")
                return 0
            if wparam == _ID_TIMER_RETRY:
                ok = self._check_tray_health(hwnd, reason="retry")
                self._retry_attempts_left -= 1
                if (ok and self._retry_attempts_left <= 4) or self._retry_attempts_left <= 0:
                    self._stop_retry_timer(hwnd)
                return 0

        if msg == WM_CLIPBOARDUPDATE:
            if callable(self.on_clipboard_update):
                try:
                    self.on_clipboard_update()
                except Exception as e:
                    logger.debug("Ошибка обработки WM_CLIPBOARDUPDATE: %s", e)
            return 0

        if msg == WM_TRAYICON:
            if lparam in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                if callable(self.on_open_ui):
                    try:
                        self.on_open_ui(shift_held=is_shift_down())
                    except TypeError:
                        self.on_open_ui()
                    except Exception as e:
                        logger.debug("Ошибка открытия UI из трея: %s", e)
                return 0
            if lparam == WM_RBUTTONUP:
                try:
                    self._show_context_menu(hwnd)
                except Exception as e:
                    logger.debug("Ошибка открытия контекстного меню трея: %s", e)
                return 0

        if msg == WM_DESTROY:
            try:
                user32.KillTimer(hwnd, _ID_TIMER_WATCHDOG)
                user32.KillTimer(hwnd, _ID_TIMER_RETRY)
            except Exception:
                pass
            if self._clipboard_registered:
                try:
                    user32.RemoveClipboardFormatListener(hwnd)
                except Exception:
                    pass
                self._clipboard_registered = False
            user32.PostQuitMessage(0)
            return 0

        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _show_context_menu(self, hwnd) -> None:
        from core.config import load_app_config
        from daemon.clipboard_engine import get_clipboard_text_win32
        from ui.filters import filter_media_url

        try:
            cfg = load_app_config()
            audio_fmt = (cfg.get("default_audio_format") or "opus").lower()
            video_fmt = (cfg.get("default_video_format") or "mp4").lower()
        except Exception:
            audio_fmt, video_fmt = "opus", "mp4"

        valid_url = None
        try:
            clip_text = get_clipboard_text_win32()
            if clip_text:
                filt = filter_media_url(clip_text)
                if filt.is_valid and filt.clean_url:
                    valid_url = filt.clean_url
        except Exception:
            pass

        has_url = valid_url is not None
        dl_flag = MF_STRING if has_url else (MF_STRING | MF_GRAYED)

        last_dl_path: Optional[str] = None
        try:
            if callable(self.get_last_download_path):
                candidate = self.get_last_download_path()
                if candidate and Path(candidate).is_file():
                    last_dl_path = candidate
        except Exception:
            last_dl_path = None

        has_last_dl = last_dl_path is not None
        copy_last_flag = MF_STRING if has_last_dl else (MF_STRING | MF_GRAYED)
        if has_last_dl:
            fname = Path(last_dl_path).name
            if len(fname) > 36:
                fname = fname[:33] + "..."
            copy_last_label = f"Скопировать последнюю загрузку ({fname})"
        else:
            copy_last_label = "Скопировать последнюю загрузку"

        hmenu = user32.CreatePopupMenu()
        user32.AppendMenuW(hmenu, MF_STRING, ID_OPEN_UI, "Открыть")
        user32.AppendMenuW(hmenu, MF_STRING, ID_SETTINGS, "Настройки...")
        user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, "")
        user32.AppendMenuW(hmenu, dl_flag, ID_DOWNLOAD_AUDIO, f"Скачать аудио ({audio_fmt})")
        user32.AppendMenuW(hmenu, dl_flag, ID_DOWNLOAD_VIDEO, f"Скачать видео ({video_fmt})")
        user32.AppendMenuW(hmenu, copy_last_flag, ID_COPY_LAST_DOWNLOAD, copy_last_label)
        user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, "")
        user32.AppendMenuW(hmenu, MF_STRING, ID_TOGGLE_PROXY, self.proxy_status)
        user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, "")
        user32.AppendMenuW(hmenu, MF_STRING, ID_EXIT, "Закрыть")

        pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        user32.SetForegroundWindow(hwnd)
        cmd = user32.TrackPopupMenuEx(hmenu, TPM_RIGHTBUTTON | TPM_RETURNCMD, pt.x, pt.y, hwnd, None)
        user32.DestroyMenu(hmenu)

        if cmd in (ID_OPEN_UI, ID_SETTINGS, ID_DOWNLOAD_AUDIO, ID_DOWNLOAD_VIDEO):
            try:
                user32.AllowSetForegroundWindow(0xFFFFFFFF)
            except Exception:
                pass

        if cmd == ID_OPEN_UI and callable(self.on_open_ui):
            shift = is_shift_down()
            threading.Thread(target=self.on_open_ui, kwargs={"shift_held": shift}, daemon=True).start()
        elif cmd == ID_SETTINGS and callable(self.on_open_settings):
            threading.Thread(target=self.on_open_settings, daemon=True).start()
        elif cmd == ID_DOWNLOAD_AUDIO and has_url and callable(self.on_download_audio):
            threading.Thread(target=self.on_download_audio, args=(valid_url,), daemon=True).start()
        elif cmd == ID_DOWNLOAD_VIDEO and has_url and callable(self.on_download_video):
            threading.Thread(target=self.on_download_video, args=(valid_url,), daemon=True).start()
        elif cmd == ID_COPY_LAST_DOWNLOAD and has_last_dl and callable(self.on_copy_last_download):
            threading.Thread(target=self.on_copy_last_download, daemon=True).start()
        elif cmd == ID_TOGGLE_PROXY and callable(self.on_toggle_proxy):
            threading.Thread(target=self.on_toggle_proxy, daemon=True).start()
        elif cmd == ID_EXIT:
            self.stop()
            if callable(self.on_exit):
                threading.Thread(target=self.on_exit, daemon=True).start()

    def _run_loop(self) -> None:
        enable_dpi_awareness()
        class_name = f"YtDlpWrapperV2Tray_{os.getpid()}"
        self._wndproc_ref = WNDPROC(self._wndproc)

        wndclass = WNDCLASSEXW()
        wndclass.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wndclass.lpfnWndProc = self._wndproc_ref
        wndclass.hInstance = kernel32.GetModuleHandleW(None)
        wndclass.lpszClassName = class_name
        user32.RegisterClassExW(ctypes.byref(wndclass))

        try:
            self._wm_taskbar_created = int(user32.RegisterWindowMessageW("TaskbarCreated") or 0)
        except Exception:
            self._wm_taskbar_created = 0

        self._running = True
        while self._running:
            hwnd = None
            try:
                hwnd = user32.CreateWindowExW(
                    0, class_name, "yt-dlp-wrapper-tray", 0,
                    0, 0, 0, 0, 0, 0, wndclass.hInstance, None,
                )
                if not hwnd:
                    logger.warning("CreateWindowExW не вернул HWND трея, повтор через 1с...")
                    time.sleep(1.0)
                    continue

                self._hwnd = hwnd
                if self._wm_taskbar_created and hasattr(user32, "ChangeWindowMessageFilterEx"):
                    try:
                        user32.ChangeWindowMessageFilterEx(hwnd, self._wm_taskbar_created, MSGFLT_ALLOW, None)
                    except Exception:
                        pass

                # Register event-driven clipboard notifications (0% CPU idle)
                self._clipboard_registered = False
                self._ensure_clipboard_listener(hwnd)

                self._hicon = self._load_icon()
                self._add_tray_icon_with_retries(hwnd)
                try:
                    user32.SetTimer(hwnd, _ID_TIMER_WATCHDOG, _WATCHDOG_INTERVAL_MS, None)
                except Exception:
                    pass

                msg = wintypes.MSG()
                while self._running:
                    ret = user32.GetMessageW(ctypes.byref(msg), 0, 0, 0)
                    if ret <= 0:
                        if ret < 0:
                            logger.warning("GetMessageW вернул -1, пересоздаём окно трея.")
                        break
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
            except Exception as e:
                logger.exception("Сбой цикла Win32DaemonTray: %s", e)
                if self._running:
                    time.sleep(1.0)
            finally:
                with self._nid_lock:
                    if hwnd:
                        try:
                            nid = self._build_nid(hwnd, 0)
                            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
                        except Exception:
                            pass
                    self._icon_added = False
                    if self._hicon:
                        try:
                            user32.DestroyIcon(self._hicon)
                        except Exception:
                            pass
                        self._hicon = None
                if hwnd:
                    if self._clipboard_registered:
                        try:
                            user32.RemoveClipboardFormatListener(hwnd)
                        except Exception:
                            pass
                        self._clipboard_registered = False
                    try:
                        user32.DestroyWindow(hwnd)
                    except Exception:
                        pass
                    if self._hwnd == hwnd:
                        self._hwnd = None

            if self._running:
                logger.warning("Цикл трея прервался при активном демоне — перезапуск через 0.5с.")
                time.sleep(0.5)

    def start(self) -> bool:
        if sys.platform != "win32":
            return False
        if self._thread and self._thread.is_alive() and self._running:
            return True
        self._running = True
        self._thread = threading.Thread(target=self._run_loop, name="Win32TrayThread", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._running = False
        if self._hwnd and sys.platform == "win32":
            try:
                user32.PostMessageW(self._hwnd, WM_DESTROY, 0, 0)
            except Exception:
                pass

    def update_status(self, proxy_status: Optional[str] = None, cookie_status: Optional[str] = None) -> None:
        if proxy_status is not None:
            self.proxy_status = proxy_status
        if cookie_status is not None:
            self.cookie_status = cookie_status
        hwnd = self._hwnd
        if hwnd and self._running and sys.platform == "win32":
            try:
                with self._nid_lock:
                    nid = self._build_nid(hwnd, NIF_TIP)
                    modified = bool(shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid)))
                if not modified:
                    # Icon was lost (e.g. explorer.exe restarted or initial NIM_ADD raced) — re-add it.
                    if self._add_tray_icon(hwnd):
                        logger.info("Иконка трея восстановлена при обновлении статуса.")
            except Exception:
                pass
