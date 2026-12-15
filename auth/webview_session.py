# -*- coding: utf-8 -*-
"""
auth/webview_session.py
Isolated Edge WebView2 session for seamless YouTube login & silent background cookie refresh.
- Runs in a dedicated short-lived subprocess so RAM returns to 0 MB after login/refresh
  and never conflicts with the main UI's WinForms STA thread or browser arguments.
- Enables Per-Monitor V2 DPI Awareness and explicit AppUserModelID + app icon (ico/icon.ico)
  before creating any WinForms window so the sign-in window is razor-sharp with our icon.
- In refresh mode, uses a WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE 1x1 offscreen hidden host so
  nothing ever flashes on screen, in taskbar, or in Alt+Tab.
- Routes traffic through ProxyManager HTTP proxy when available.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.paths import get_project_root, get_yt_session_dir
from core.process_utils import register_pid, unregister_pid, terminate_process_tree

LOGIN_URL = "https://accounts.google.com/ServiceLogin?service=youtube&continue=https%3A%2F%2Fwww.youtube.com%2F"
REFRESH_URL = "https://www.youtube.com/?hl=en&persist_hl=1"

RESULT_PREFIX = "YT_WEBVIEW_RESULT:"

_AUTH_STRONG_COOKIES = {
    "SAPISID",
    "__Secure-3PAPISID",
    "__Secure-1PAPISID",
    "LOGIN_INFO",
}
_AUTH_SID_COOKIES = {
    "SID",
    "__Secure-1PSID",
    "__Secure-3PSID",
}


def has_webview_session(session_dir: Optional[Path] = None) -> bool:
    """Returns True if an isolated WebView2 YouTube profile directory has been initialized."""
    d = session_dir or get_yt_session_dir()
    if not d.is_dir():
        return False
    eb = d / "EBWebView"
    return (eb / "Default" / "Network" / "Cookies").is_file() or (eb / "Default" / "Cookies").is_file()


def clear_webview_session(session_dir: Optional[Path] = None) -> bool:
    """Deletes the isolated WebView2 YouTube profile directory."""
    d = session_dir or get_yt_session_dir()
    if not d.exists():
        return True
    try:
        shutil.rmtree(d, ignore_errors=True)
        return not d.exists() or not any(d.iterdir())
    except Exception:
        return False


def _has_youtube_auth_cookies(cookies: List[Dict[str, Any]]) -> bool:
    yt_names = set()
    for c in cookies:
        dom = str(c.get("domain") or "").lower()
        name = str(c.get("name") or "")
        val = str(c.get("value") or "")
        if not val:
            continue
        if dom == "youtube.com" or dom.endswith(".youtube.com"):
            yt_names.add(name)
    return bool(yt_names & _AUTH_STRONG_COOKIES) and bool(yt_names & _AUTH_SID_COOKIES)


def _init_windows_dpi_and_app_id() -> None:
    """Must be called BEFORE any WinForms / WebView2 imports so DPI is crisp and taskbar uses our icon."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass
    try:
        from system.windows_integration import APP_USER_MODEL_ID
        shell32 = ctypes.windll.shell32
        shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [ctypes.c_wchar_p]
        shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
        shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:
        pass


def _resolve_app_icon_path() -> Optional[Path]:
    try:
        from system.windows_integration import get_icon_path
        p = get_icon_path()
        if p and p.is_file():
            return p
    except Exception:
        pass
    for name in ("icon.ico", "app.ico"):
        cand = get_project_root() / "ico" / name
        if cand.is_file():
            return cand
    return None


def _apply_native_window_chrome(hwnd: int, icon_path: Optional[Path]) -> None:
    if sys.platform != "win32" or not hwnd:
        return
    try:
        dwmapi = ctypes.windll.dwmapi
        dark = ctypes.c_int(1)
        dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark), 4)
        cap = ctypes.c_int(0x000C0C0C)
        dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(cap), 4)
        txt = ctypes.c_int(0x00FFFFFF)
        dwmapi.DwmSetWindowAttribute(hwnd, 36, ctypes.byref(txt), 4)
        border = ctypes.c_int(0x002B2B2B)
        dwmapi.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(border), 4)
    except Exception:
        pass
    if icon_path and icon_path.is_file():
        try:
            from ctypes import wintypes
            u32 = ctypes.windll.user32
            u32.LoadImageW.argtypes = [
                wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
                ctypes.c_int, ctypes.c_int, wintypes.UINT,
            ]
            u32.LoadImageW.restype = wintypes.HANDLE
            u32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            u32.SendMessageW.restype = ctypes.c_ssize_t
            IMAGE_ICON = 1
            LR_LOADFROMFILE = 0x0010
            LR_DEFAULTSIZE = 0x0040
            WM_SETICON = 0x0080
            h_small = u32.LoadImageW(None, str(icon_path), IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
            h_big = u32.LoadImageW(None, str(icon_path), IMAGE_ICON, 32, 32, LR_LOADFROMFILE | LR_DEFAULTSIZE)
            if h_small:
                u32.SendMessageW(hwnd, WM_SETICON, 0, h_small)
            if h_big:
                u32.SendMessageW(hwnd, WM_SETICON, 1, h_big)
        except Exception:
            pass


def _make_window_stealth_toolwindow(hwnd: int) -> None:
    """Marks the offscreen refresh host as WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE so it never appears in taskbar or Alt+Tab."""
    if sys.platform != "win32" or not hwnd:
        return
    try:
        u32 = ctypes.windll.user32
        GWL_EXSTYLE = -20
        WS_EX_TOOLWINDOW = 0x00000080
        WS_EX_NOACTIVATE = 0x08000000
        WS_EX_APPWINDOW = 0x00040000
        if ctypes.sizeof(ctypes.c_void_p) == 8:
            get_wl = u32.GetWindowLongPtrW
            set_wl = u32.SetWindowLongPtrW
        else:
            get_wl = u32.GetWindowLongW
            set_wl = u32.SetWindowLongW
        cur = get_wl(hwnd, GWL_EXSTYLE)
        new_ex = (cur & ~WS_EX_APPWINDOW) | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        set_wl(hwnd, GWL_EXSTYLE, new_ex)
    except Exception:
        pass


def _get_primary_dpi_scale() -> float:
    if sys.platform != "win32":
        return 1.0
    try:
        u32 = ctypes.windll.user32
        dpi = u32.GetDpiForSystem()
        if dpi and dpi >= 96:
            return float(dpi) / 96.0
    except Exception:
        pass
    return 1.0


def _convert_wv2_cookie(c: Any) -> Dict[str, Any]:
    """Converts Microsoft.Web.WebView2.Core.CoreWebView2Cookie to CookHook raw dict."""
    exp = -1
    try:
        if not bool(c.IsSession):
            dt = c.Expires
            from System import DateTimeOffset
            exp = int(DateTimeOffset(dt).ToUnixTimeSeconds())
    except Exception:
        try:
            exp = int((int(c.Expires.ToUniversalTime().Ticks) - 621355968000000000) // 10_000_000)
        except Exception:
            exp = -1
    return {
        "domain": str(c.Domain or ""),
        "name": str(c.Name or ""),
        "value": str(c.Value or ""),
        "path": str(c.Path or "/"),
        "expires": exp if exp > 0 else -1,
        "secure": bool(c.IsSecure),
    }


def _run_webview2_worker(
    mode: str,
    profile_dir: Path,
    proxy_url: Optional[str] = None,
    timeout_s: float = 180.0,
) -> Dict[str, Any]:
    """Runs inside a dedicated subprocess on an STA WinForms thread."""
    if sys.platform != "win32":
        return {"ok": False, "error": "WebView2 поддерживается только на Windows", "error_code": "UNSUPPORTED_OS"}

    _init_windows_dpi_and_app_id()
    dpi_scale = _get_primary_dpi_scale()
    icon_path = _resolve_app_icon_path()

    try:
        import clr
        import webview.platforms.edgechromium as ec
        from System.Threading import ApartmentState, Thread, ThreadStart
        import System.Windows.Forms as WinForms
        import System.Drawing as Drawing

        wv_lib = Path(ec.__file__).parent.parent / "lib"
        clr.AddReference(str(wv_lib / "Microsoft.Web.WebView2.Core.dll"))
        clr.AddReference(str(wv_lib / "Microsoft.Web.WebView2.WinForms.dll"))
        from Microsoft.Web.WebView2.Core import (
            CoreWebView2Environment,
            CoreWebView2EnvironmentOptions,
        )
        from Microsoft.Web.WebView2.WinForms import WebView2
    except Exception as e:
        return {"ok": False, "error": f"WebView2 runtime недоступен: {e}", "error_code": "WEBVIEW2_MISSING"}

    profile_dir.mkdir(parents=True, exist_ok=True)
    is_login = (mode == "login")
    result: Dict[str, Any] = {
        "ok": False,
        "cancelled": False,
        "cookies": [],
        "error": "",
        "error_code": "",
    }

    def sta_main() -> None:
        WinForms.Application.EnableVisualStyles()
        try:
            WinForms.Application.SetCompatibleTextRenderingDefault(False)
        except Exception:
            pass

        form = WinForms.Form()
        form.AutoScaleMode = WinForms.AutoScaleMode.Dpi
        if is_login:
            form.Text = "Вход в YouTube — yt-dlp-wrapper"
            form.ClientSize = Drawing.Size(int(520 * dpi_scale), int(680 * dpi_scale))
            form.MinimumSize = Drawing.Size(int(420 * dpi_scale), int(520 * dpi_scale))
            form.StartPosition = WinForms.FormStartPosition.CenterScreen
            form.BackColor = Drawing.Color.FromArgb(12, 12, 12)
            if icon_path and icon_path.is_file():
                try:
                    form.Icon = Drawing.Icon(str(icon_path))
                except Exception:
                    pass
        else:
            form.FormBorderStyle = getattr(WinForms.FormBorderStyle, "None")
            form.ShowInTaskbar = False
            form.Opacity = 0.0
            form.Size = Drawing.Size(1, 1)
            form.StartPosition = WinForms.FormStartPosition.Manual
            form.Location = Drawing.Point(-32000, -32000)

        wv = WebView2()
        wv.Dock = WinForms.DockStyle.Fill

        if is_login:
            banner = WinForms.Label()
            banner.Dock = WinForms.DockStyle.Top
            banner.Height = int(30 * dpi_scale)
            banner.Text = "  Войдите в аккаунт Google — окно закроется автоматически"
            banner.ForeColor = Drawing.Color.FromArgb(175, 215, 225)
            banner.BackColor = Drawing.Color.FromArgb(18, 22, 26)
            banner.TextAlign = Drawing.ContentAlignment.MiddleLeft
            banner.Font = Drawing.Font("Segoe UI", 9.0)
            form.Controls.Add(wv)
            form.Controls.Add(banner)
        else:
            form.Controls.Add(wv)

        state = {
            "core": None,
            "closing": False,
            "last_cookies": [],
            "nav_done": False,
            "auth_seen_at": 0.0,
            "polling_cookies": False,
        }

        def finish_and_close(ok: bool, cookies: List[Dict[str, Any]], err: str = "", code: str = "", cancelled: bool = False) -> None:
            if state["closing"]:
                return
            state["closing"] = True
            result["ok"] = ok
            result["cookies"] = cookies
            result["error"] = err
            result["error_code"] = code
            result["cancelled"] = cancelled
            try:
                form.Close()
            except Exception:
                pass

        def snapshot_cookies(on_done) -> None:
            core = state["core"]
            if core is None or state["polling_cookies"]:
                return
            state["polling_cookies"] = True
            try:
                task = core.CookieManager.GetCookiesAsync("")
            except Exception:
                state["polling_cookies"] = False
                return

            t_poll = WinForms.Timer()
            t_poll.Interval = 30

            def _tick(s, a):
                if not task.IsCompleted:
                    return
                t_poll.Stop()
                t_poll.Dispose()
                state["polling_cookies"] = False
                extracted: List[Dict[str, Any]] = []
                try:
                    for c in task.Result:
                        extracted.append(_convert_wv2_cookie(c))
                    state["last_cookies"] = extracted
                except Exception:
                    pass
                on_done(extracted)

            t_poll.Tick += _tick
            t_poll.Start()

        def on_loaded(sender, args):
            try:
                hwnd = int(form.Handle.ToInt64())
                if is_login:
                    _apply_native_window_chrome(hwnd, icon_path)
                else:
                    _make_window_stealth_toolwindow(hwnd)
            except Exception:
                pass

            opts = CoreWebView2EnvironmentOptions()
            extra = ["--disable-background-networking", "--disable-features=Translate,MediaRouter"]
            if proxy_url:
                extra.append(f"--proxy-server={proxy_url}")
            opts.AdditionalBrowserArguments = " ".join(extra)

            env_task = CoreWebView2Environment.CreateAsync(None, str(profile_dir), opts)
            t_env = WinForms.Timer()
            t_env.Interval = 25

            def _check_env(s, a):
                if not env_task.IsCompleted:
                    return
                t_env.Stop()
                t_env.Dispose()
                try:
                    env = env_task.Result
                except Exception as ex:
                    finish_and_close(False, [], f"Ошибка запуска WebView2: {ex}", "WEBVIEW2_INIT_FAILED")
                    return

                def on_init_done(s2, a2):
                    if not getattr(a2, "IsSuccess", True):
                        finish_and_close(False, [], "Не удалось инициализировать WebView2", "WEBVIEW2_INIT_FAILED")
                        return
                    core = wv.CoreWebView2
                    state["core"] = core

                    def _handle_cookies(cks: List[Dict[str, Any]]) -> None:
                        if state["closing"]:
                            return
                        has_auth = _has_youtube_auth_cookies(cks)
                        cur_url = str(getattr(core, "Source", "") or "").lower()
                        on_yt = (
                            cur_url.startswith("https://www.youtube.com")
                            or cur_url.startswith("https://music.youtube.com")
                            or cur_url.startswith("https://m.youtube.com")
                        )
                        if is_login:
                            if has_auth and on_yt:
                                if not state["auth_seen_at"]:
                                    state["auth_seen_at"] = time.monotonic()
                                elif (time.monotonic() - state["auth_seen_at"]) >= 0.7:
                                    finish_and_close(True, cks)
                        else:
                            if has_auth:
                                finish_and_close(True, cks)
                            elif state["nav_done"]:
                                finish_and_close(
                                    False,
                                    cks,
                                    "Сессия YouTube в WebView2 истекла — войдите снова",
                                    "SESSION_EXPIRED",
                                )

                    def on_nav_completed(s3, a3):
                        state["nav_done"] = True
                        if not is_login:
                            t_wait = WinForms.Timer()
                            t_wait.Interval = 500

                            def _after_nav(s4, a4):
                                t_wait.Stop()
                                t_wait.Dispose()
                                snapshot_cookies(_handle_cookies)

                            t_wait.Tick += _after_nav
                            t_wait.Start()
                        else:
                            snapshot_cookies(_handle_cookies)

                    core.NavigationCompleted += on_nav_completed
                    core.Navigate(LOGIN_URL if is_login else REFRESH_URL)

                    if is_login:
                        t_watch = WinForms.Timer()
                        t_watch.Interval = 1000
                        t_watch.Tick += lambda s5, a5: snapshot_cookies(_handle_cookies)
                        t_watch.Start()

                wv.CoreWebView2InitializationCompleted += on_init_done
                wv.EnsureCoreWebView2Async(env)

            t_env.Tick += _check_env
            t_env.Start()

        def on_closing(sender, args):
            if not state["closing"]:
                state["closing"] = True
                if _has_youtube_auth_cookies(state["last_cookies"]):
                    result["ok"] = True
                    result["cookies"] = state["last_cookies"]
                else:
                    result["ok"] = False
                    result["cancelled"] = is_login
                    result["error"] = "Окно входа закрыто до завершения авторизации" if is_login else "Таймаут обновления сессии"
                    result["error_code"] = "CANCELLED" if is_login else "TIMEOUT"

        form.Load += on_loaded
        form.FormClosing += on_closing

        kill_t = WinForms.Timer()
        kill_t.Interval = max(5000, int(timeout_s * 1000))

        def _on_timeout(s, a):
            kill_t.Stop()
            if _has_youtube_auth_cookies(state["last_cookies"]):
                finish_and_close(True, state["last_cookies"])
            else:
                finish_and_close(False, state["last_cookies"], "Таймаут ожидания авторизации YouTube", "TIMEOUT")

        kill_t.Tick += _on_timeout
        kill_t.Start()
        WinForms.Application.Run(form)

    th = Thread(ThreadStart(sta_main))
    th.SetApartmentState(ApartmentState.STA)
    th.Start()
    th.Join(int((timeout_s + 5.0) * 1000))
    return result


def run_webview_auth_subprocess(
    mode: str = "login",
    proxy_url: Optional[str] = None,
    session_dir: Optional[Path] = None,
    timeout_s: Optional[float] = None,
) -> Dict[str, Any]:
    """Launches auth.webview_session in an isolated Python subprocess and returns parsed result dict."""
    if sys.platform != "win32":
        return {"ok": False, "cookies": [], "cancelled": False, "error": "Только Windows", "error_code": "UNSUPPORTED_OS"}

    eff_timeout = float(timeout_s if timeout_s is not None else (240.0 if mode == "login" else 16.0))
    prof_dir = session_dir or get_yt_session_dir()

    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        cand = exe.with_name("python.exe")
        if cand.is_file():
            exe = cand

    cmd = [
        str(exe),
        "-m",
        "auth.webview_session",
        "--mode",
        mode,
        "--profile-dir",
        str(prof_dir),
        "--timeout",
        str(int(eff_timeout)),
    ]
    if proxy_url:
        cmd.extend(["--proxy", str(proxy_url)])

    env = dict(os.environ)
    env.pop("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", None)
    env["PYTHONIOENCODING"] = "utf-8"

    creationflags = 0x08000000 if sys.platform == "win32" else 0
    proc: Optional[subprocess.Popen] = None
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(get_project_root()),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=creationflags,
        )
        register_pid(proc.pid)
        out, err = proc.communicate(timeout=eff_timeout + 8.0)
        for line in reversed((out or "").splitlines()):
            if line.startswith(RESULT_PREFIX):
                return json.loads(line[len(RESULT_PREFIX):])
        return {
            "ok": False,
            "cookies": [],
            "cancelled": False,
            "error": (err or out or "Подпроцесс WebView2 завершился без результата").strip()[:240],
            "error_code": "SUBPROCESS_FAILED",
        }
    except subprocess.TimeoutExpired:
        if proc is not None:
            terminate_process_tree(proc.pid, timeout=1.5)
        return {
            "ok": False,
            "cookies": [],
            "cancelled": False,
            "error": "Превышен таймаут окна входа WebView2",
            "error_code": "TIMEOUT",
        }
    except Exception as e:
        return {
            "ok": False,
            "cookies": [],
            "cancelled": False,
            "error": f"Ошибка запуска WebView2: {e}",
            "error_code": "SUBPROCESS_ERROR",
        }
    finally:
        if proc is not None:
            unregister_pid(proc.pid)


def _cli_main() -> int:
    _init_windows_dpi_and_app_id()
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("login", "refresh"), default="login")
    parser.add_argument("--profile-dir", required=True)
    parser.add_argument("--proxy", default=None)
    parser.add_argument("--timeout", type=float, default=180.0)
    args = parser.parse_args()

    res = _run_webview2_worker(
        mode=args.mode,
        profile_dir=Path(args.profile_dir),
        proxy_url=args.proxy,
        timeout_s=args.timeout,
    )
    print(RESULT_PREFIX + json.dumps(res, ensure_ascii=False), flush=True)
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(_cli_main())
