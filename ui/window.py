# -*- coding: utf-8 -*-
r"""
ui/window.py
Edge WebView2 window controller for yt-dlp-wrapper v2:
- Pure black Windows 11 native titlebar (no conflicting Mica on opaque #0C0C0C).
- Closing [X] hides window (SW_HIDE) + trims Python & msedgewebview2.exe working sets (0-15ms reopen).
- Full exit via QUIT command over Named Pipe (\\.\pipe\yt_dlp_wrapper_ui) from Tray "Закрыть".
- Receives --url, --open-dir, --settings, --mode, --shift both at cold start and via Named Pipe wake.
"""

from __future__ import annotations

import os
import gc
import sys
import ctypes
import logging
import threading
from pathlib import Path
from typing import Optional, Dict, Any, List

os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = (
    "--disable-features=Translate,OptimizationHints,MediaRouter "
    "--disable-background-networking "
    "--disable-component-update "
    "--disable-extensions "
    "--disable-sync "
    "--disable-spell-checking "
    "--disable-crash-reporter "
    "--no-first-run "
    "--no-default-browser-check "
    "--disable-gpu "
    "--disable-gpu-compositing "
    "--renderer-process-limit=1 "
    "--js-flags=--max-old-space-size=64 "
    "--enable-low-end-device-mode "
    "--disable-gpu-shader-disk-cache "
    "--disk-cache-size=1"
)

for _log in ("pywebview", "webview", "clr", "pythonnet", "Microsoft.Web.WebView2"):
    logging.getLogger(_log).setLevel(logging.CRITICAL)

if sys.platform == "win32":
    try:
        ctypes.windll.kernel32.FreeConsole()
    except Exception:
        pass

import webview
import webview.platforms.winforms as wf

if sys.platform == "win32":
    try:
        wf.WinForms.Application.SetUnhandledExceptionMode(wf.WinForms.UnhandledExceptionMode.CatchException)
        wf.WinForms.Application.ThreadException += lambda s, e: None
        import System
        System.AppDomain.CurrentDomain.UnhandledException += lambda s, e: None
    except Exception:
        pass

from core.config import load_app_config, save_app_config
from core.paths import get_ui_profile_dir, cleanup_orphaned_webview_tmp_dirs
from daemon.pipe_ipc import UI_PIPE_NAME, PipeServer, try_show_existing_ui
from system.windows_integration import APP_USER_MODEL_ID, get_icon_path
from ui.daemon_client import DaemonClient
from ui.bridge import WebBridge


def set_process_app_user_model_id(app_id: str = APP_USER_MODEL_ID) -> None:
    """Sets explicit Windows AppUserModelID before window creation so taskbar uses our icon, not pythonw.exe."""
    if sys.platform != "win32":
        return
    try:
        shell32 = ctypes.windll.shell32
        shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [ctypes.c_wchar_p]
        shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
        shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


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


def apply_native_console_theme(hwnd: int) -> None:
    """Applies Windows 11 pure dark titlebar & subtle dark border (without conflicting Mica)."""
    if sys.platform != "win32" or not hwnd:
        return
    try:
        dwmapi = ctypes.windll.dwmapi
        dark_mode = ctypes.c_int(1)
        dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark_mode), 4)  # DWMWA_USE_IMMERSIVE_DARK_MODE
        cap_color = ctypes.c_int(0x000C0C0C)
        dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(cap_color), 4)  # DWMWA_CAPTION_COLOR
        text_color = ctypes.c_int(0x00FFFFFF)
        dwmapi.DwmSetWindowAttribute(hwnd, 36, ctypes.byref(text_color), 4)  # DWMWA_TEXT_COLOR
        border_color = ctypes.c_int(0x002B2B2B)
        dwmapi.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(border_color), 4)  # DWMWA_BORDER_COLOR
    except Exception:
        pass


def bring_window_to_foreground(hwnd: int, animate_from_hidden: bool = True) -> None:
    """
    Reliably restores a hidden/minimized window with native Windows DWM animation
    and brings it above all other windows without cross-thread SendMessage deadlocks.
    """
    if sys.platform != "win32" or not hwnd:
        return
    try:
        from ctypes import wintypes

        u32 = ctypes.windll.user32

        u32.IsWindowVisible.argtypes = [wintypes.HWND]
        u32.IsWindowVisible.restype = wintypes.BOOL
        u32.IsIconic.argtypes = [wintypes.HWND]
        u32.IsIconic.restype = wintypes.BOOL
        u32.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.ShowWindowAsync.restype = wintypes.BOOL
        u32.SetWindowPos.argtypes = [
            wintypes.HWND, wintypes.HWND,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.UINT,
        ]
        u32.SetWindowPos.restype = wintypes.BOOL
        u32.BringWindowToTop.argtypes = [wintypes.HWND]
        u32.BringWindowToTop.restype = wintypes.BOOL
        u32.SetForegroundWindow.argtypes = [wintypes.HWND]
        u32.SetForegroundWindow.restype = wintypes.BOOL

        h = wintypes.HWND(hwnd)
        # If hidden without being iconic, briefly enter iconic state so SW_RESTORE
        # plays the native Windows DWM open/restore animation instead of popping in abruptly.
        if animate_from_hidden and not u32.IsWindowVisible(h) and not u32.IsIconic(h):
            u32.ShowWindowAsync(h, 7)  # SW_SHOWMINNOACTIVE

        u32.ShowWindowAsync(h, 9)  # SW_RESTORE (triggers native DWM animation)

        # 64-bit safe async Z-order promotion (SWP_ASYNCWINDOWPOS avoids cross-thread deadlock)
        SWP_NOSIZE = 0x0001
        SWP_NOMOVE = 0x0002
        SWP_SHOWWINDOW = 0x0040
        SWP_ASYNCWINDOWPOS = 0x4000
        u32.SetWindowPos(h, wintypes.HWND(-1), 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_ASYNCWINDOWPOS)
        u32.SetWindowPos(h, wintypes.HWND(-2), 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW | SWP_ASYNCWINDOWPOS)

        u32.BringWindowToTop(h)
        u32.SetForegroundWindow(h)
    except Exception:
        pass


def _get_browser_form(window: Any) -> Any:
    if sys.platform != "win32" or window is None:
        return None
    try:
        return wf.BrowserView.instances.get(window.uid)
    except Exception:
        return None


def suspend_webview(window: Any) -> bool:
    """
    Transitions hidden WebView2 into low-memory suspended state (CoreWebView2.TrySuspendAsync +
    MemoryUsageTargetLevel.Low) on the WinForms UI thread so renderer/V8 release memory cleanly.
    """
    form = _get_browser_form(window)
    if form is None:
        return False
    try:
        import System
        from Microsoft.Web.WebView2.Core import CoreWebView2MemoryUsageTargetLevel

        def _do_suspend() -> None:
            try:
                wv = getattr(form, "webview", None)
                core = getattr(wv, "CoreWebView2", None) if wv is not None else None
                if core is None:
                    return
                try:
                    core.MemoryUsageTargetLevel = CoreWebView2MemoryUsageTargetLevel.Low
                except Exception:
                    pass
                try:
                    if not core.IsSuspended:
                        core.TrySuspendAsync()
                except Exception:
                    pass
            except Exception:
                pass

        if getattr(form, "InvokeRequired", False):
            form.BeginInvoke(System.Action(_do_suspend))
        else:
            _do_suspend()
        return True
    except Exception:
        return False


def resume_webview(window: Any) -> bool:
    """Resumes a suspended WebView2 instance synchronously on the WinForms UI thread before showing."""
    form = _get_browser_form(window)
    if form is None:
        return False
    try:
        import System
        from Microsoft.Web.WebView2.Core import CoreWebView2MemoryUsageTargetLevel

        def _do_resume() -> None:
            try:
                wv = getattr(form, "webview", None)
                core = getattr(wv, "CoreWebView2", None) if wv is not None else None
                if core is None:
                    return
                try:
                    if core.IsSuspended:
                        core.Resume()
                except Exception:
                    pass
                try:
                    core.MemoryUsageTargetLevel = CoreWebView2MemoryUsageTargetLevel.Normal
                except Exception:
                    pass
            except Exception:
                pass

        if getattr(form, "InvokeRequired", False):
            form.Invoke(System.Action(_do_resume))
        else:
            _do_resume()
        return True
    except Exception:
        return False


def trim_process_memory() -> None:
    """
    Collects Python garbage and calls EmptyWorkingSet on the Python UI process and ALL
    descendant msedgewebview2.exe processes (Browser + GPU/Renderer/Network/Storage/Crashpad),
    while skipping unrelated child processes like a spawned pythonw.exe --daemon.
    """
    try:
        gc.collect()
    except Exception:
        pass
    if sys.platform != "win32":
        return
    try:
        k32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        cur_pid = os.getpid()

        k32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi.EmptyWorkingSet.argtypes = [ctypes.c_void_p]
        psapi.EmptyWorkingSet.restype = ctypes.c_bool
        psapi.EmptyWorkingSet(k32.GetCurrentProcess())

        h_snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
        if h_snap and h_snap != -1:
            try:
                class PROCESSENTRY32W(ctypes.Structure):
                    _fields_ = [
                        ("dwSize", ctypes.c_ulong),
                        ("cntUsage", ctypes.c_ulong),
                        ("th32ProcessID", ctypes.c_ulong),
                        ("th32DefaultHeapID", ctypes.c_size_t),
                        ("th32ModuleID", ctypes.c_ulong),
                        ("cntThreads", ctypes.c_ulong),
                        ("th32ParentProcessID", ctypes.c_ulong),
                        ("pcPriClassBase", ctypes.c_long),
                        ("dwFlags", ctypes.c_ulong),
                        ("szExeFile", ctypes.c_wchar * 260),
                    ]
                children_by_parent: Dict[int, List[tuple[int, str]]] = {}
                entry = PROCESSENTRY32W()
                entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
                if k32.Process32FirstW(h_snap, ctypes.byref(entry)):
                    while True:
                        ppid = int(entry.th32ParentProcessID)
                        pid = int(entry.th32ProcessID)
                        exe = str(entry.szExeFile or "").lower()
                        children_by_parent.setdefault(ppid, []).append((pid, exe))
                        if not k32.Process32NextW(h_snap, ctypes.byref(entry)):
                            break

                # BFS over full WebView2 descendant tree (Browser -> Renderer/GPU/Network/Storage/Crashpad)
                queue_pids: List[int] = [cur_pid]
                visited: set[int] = {cur_pid}
                target_pids: List[int] = []
                while queue_pids:
                    parent_id = queue_pids.pop(0)
                    for child_pid, child_exe in children_by_parent.get(parent_id, ()):
                        if child_pid in visited:
                            continue
                        visited.add(child_pid)
                        if "webview2" in child_exe:
                            target_pids.append(child_pid)
                            queue_pids.append(child_pid)

                for child_pid in target_pids:
                    child_h = k32.OpenProcess(0x0100 | 0x0400, False, child_pid)
                    if child_h:
                        try:
                            psapi.EmptyWorkingSet(child_h)
                        finally:
                            k32.CloseHandle(child_h)
            finally:
                k32.CloseHandle(h_snap)
    except Exception:
        pass


def parse_ui_args(argv: List[str]) -> Dict[str, Any]:
    url: Optional[str] = None
    target_dir: Optional[str] = None
    open_settings = "--settings" in argv
    mode: Optional[str] = None
    shift = "--shift" in argv

    for i, a in enumerate(argv):
        if a == "--url" and i + 1 < len(argv):
            url = argv[i + 1]
        elif a == "--open-dir" and i + 1 < len(argv):
            target_dir = argv[i + 1]
        elif a.startswith("--open-dir="):
            target_dir = a.split("=", 1)[1].strip("\"'")
        elif a == "--mode" and i + 1 < len(argv):
            mode = argv[i + 1].strip().lower()

    return {
        "url": url,
        "dir": target_dir,
        "open_settings": open_settings,
        "mode": mode,
        "auto_download": bool(mode or shift),
        "shift": shift,
    }


def run_web_app(argv: Optional[List[str]] = None) -> None:
    args = argv if argv is not None else sys.argv[1:]
    parsed = parse_ui_args(args)

    # 1. Fast wake of existing hidden UI window (0-15ms)
    if try_show_existing_ui(
        url=parsed["url"],
        current_dir=parsed["dir"],
        open_settings=parsed["open_settings"],
        mode=parsed["mode"],
        auto_download=parsed["auto_download"],
        shift=parsed["shift"],
    ):
        return

    enable_dpi_awareness()
    set_process_app_user_model_id()

    # 2. Ensure Resident Daemon is alive (in background if needed)
    DaemonClient.ensure_daemon_running(verbose=("--verbose" in args or "-v" in args))
    daemon_client = DaemonClient()

    config = load_app_config()
    current_dir = parsed["dir"]
    if current_dir and Path(current_dir).is_dir():
        current_dir = str(Path(current_dir).resolve())
        config["last_directory"] = current_dir
        save_app_config({"last_directory": current_dir})
    else:
        last_d = config.get("last_directory")
        current_dir = str(Path(last_d).resolve()) if (last_d and Path(last_d).is_dir()) else str((Path.home() / "Downloads").resolve())

    index_html = Path(__file__).parent / "assets" / "index.html"

    bridge = WebBridge(
        window=None,
        daemon_client=daemon_client,
        current_dir=current_dir,
        config=config,
        initial_url=parsed["url"],
        open_settings=parsed["open_settings"],
        auto_mode=parsed["mode"],
        auto_download=parsed["auto_download"],
        shift=parsed["shift"],
    )

    window = webview.create_window(
        title="yt-dlp-wrapper",
        url=str(index_html.resolve()),
        js_api=bridge,
        width=840,
        height=240,
        min_size=(680, 160),
        frameless=False,
        resizable=True,
        transparent=False,
        easy_drag=False,
        background_color="#0C0C0C",
    )
    bridge.set_window(window)

    def on_window_ready() -> None:
        try:
            if sys.platform == "win32":
                browser_form = wf.BrowserView.instances.get(window.uid)
                if browser_form:
                    hwnd = browser_form.Handle.ToInt64()
                    bridge.set_hwnd(hwnd)
                    apply_native_console_theme(hwnd)
                    bring_window_to_foreground(hwnd, animate_from_hidden=False)
        except Exception:
            pass
        threading.Timer(1.5, trim_process_memory).start()

    window.events.shown += on_window_ready

    def on_window_closing() -> bool:
        if not bridge._is_force_exit:
            bridge.window_hide()
            return False  # Keep WebView2 warm in background for 0-15ms reopen
        return True

    window.events.closing += on_window_closing

    def _handle_ui_ipc(msg: Dict[str, Any]) -> Dict[str, Any]:
        cmd = str(msg.get("cmd") or "").upper()
        if cmd == "SHOW":
            # Reply immediately so Tray/CLI never blocks waiting on WinForms UI/JS eval
            threading.Thread(
                target=bridge.show_and_activate,
                kwargs={
                    "new_url": msg.get("url"),
                    "new_dir": msg.get("dir"),
                    "open_settings": bool(msg.get("open_settings")),
                    "mode": msg.get("mode"),
                    "auto_download": bool(msg.get("auto_download")),
                    "shift": bool(msg.get("shift")),
                },
                name="UIShowDispatch",
                daemon=True,
            ).start()
            return {"status": "ok"}
        if cmd == "HIDE":
            bridge.window_hide()
            return {"status": "ok"}
        if cmd == "QUIT":
            threading.Timer(0.02, bridge.force_quit).start()
            return {"status": "ok"}
        if cmd == "PING":
            return {"status": "pong"}
        return {"status": "unknown_cmd"}

    ui_pipe_server = PipeServer(pipe_name=UI_PIPE_NAME, handler=_handle_ui_ipc, thread_name="UIPipeServer")
    ui_pipe_server.start()

    ico = get_icon_path()
    ui_profile_dir = str(get_ui_profile_dir())
    threading.Thread(
        target=cleanup_orphaned_webview_tmp_dirs,
        name="CleanupWebViewTmp",
        daemon=True,
    ).start()
    try:
        webview.start(
            debug=False,
            private_mode=False,
            storage_path=ui_profile_dir,
            icon=str(ico) if ico else None,
        )
    finally:
        ui_pipe_server.stop()
        os._exit(0)
