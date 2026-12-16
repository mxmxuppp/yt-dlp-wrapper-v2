# -*- coding: utf-8 -*-
"""
ui/native_webview.py
Zero-.NET Python ctypes wrapper over ui/_wv2host.dll (native Win32 + WebView2Loader.dll).
- No pywebview, no pythonnet, no .NET CLR, no WinForms, no bottle HTTP server.
- Loads local UI assets via CoreWebView2 SetVirtualHostNameToFolderMapping (https://app.local/).
- Emulates window.pywebview.api.* and pywebviewready so ui/assets/app.js works unchanged.
- Exposes native TrySuspend / Resume / MemoryUsageTargetLevel, stealth mode, cookies,
  and modern Windows IFileOpenDialog / IFileSaveDialog pickers.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("ui.native_webview")

VIRTUAL_HOST_NAME = "ytdlp.localhost"

_ON_SHOWN_CB = ctypes.CFUNCTYPE(None, ctypes.c_ssize_t, ctypes.c_void_p)
_ON_READY_CB = ctypes.CFUNCTYPE(None, ctypes.c_uint32, ctypes.c_long, ctypes.c_void_p)
_ON_CLOSING_CB = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p)
_ON_WEB_MSG_CB = ctypes.CFUNCTYPE(None, ctypes.c_char_p, ctypes.c_void_p)
_ON_NAV_COMP_CB = ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p)
_ON_COOKIES_CB = ctypes.CFUNCTYPE(None, ctypes.c_char_p, ctypes.c_void_p)


class _Wv2Config(ctypes.Structure):
    _fields_ = [
        ("title", ctypes.c_wchar_p),
        ("initial_url", ctypes.c_wchar_p),
        ("virtual_host", ctypes.c_wchar_p),
        ("virtual_folder", ctypes.c_wchar_p),
        ("user_data_dir", ctypes.c_wchar_p),
        ("browser_args", ctypes.c_wchar_p),
        ("init_script", ctypes.c_wchar_p),
        ("icon_path", ctypes.c_wchar_p),
        ("loader_dll_path", ctypes.c_wchar_p),
        ("banner_text", ctypes.c_wchar_p),
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("min_width", ctypes.c_int),
        ("min_height", ctypes.c_int),
        ("bg_r", ctypes.c_int),
        ("bg_g", ctypes.c_int),
        ("bg_b", ctypes.c_int),
        ("debug", ctypes.c_int),
        ("hidden", ctypes.c_int),
        ("stealth", ctypes.c_int),
        ("resizable", ctypes.c_int),
        ("on_shown", _ON_SHOWN_CB),
        ("on_ready", _ON_READY_CB),
        ("on_closing", _ON_CLOSING_CB),
        ("on_web_message", _ON_WEB_MSG_CB),
        ("on_nav_completed", _ON_NAV_COMP_CB),
        ("on_cookies", _ON_COOKIES_CB),
        ("userdata", ctypes.c_void_p),
    ]


_DLL_LOCK = threading.Lock()
_DLL_INST: Optional[ctypes.CDLL] = None


def _get_host_dll_path() -> Path:
    return Path(__file__).resolve().parent / "_wv2host.dll"


def _get_loader_dll_path() -> Path:
    return Path(__file__).resolve().parent / "WebView2Loader.dll"


def get_wv2_dll() -> ctypes.CDLL:
    global _DLL_INST
    if _DLL_INST is not None:
        return _DLL_INST
    with _DLL_LOCK:
        if _DLL_INST is not None:
            return _DLL_INST
        if sys.platform != "win32":
            raise RuntimeError("Native WebView2 host is only supported on Windows")
        dll_path = _get_host_dll_path()
        if not dll_path.is_file():
            raise FileNotFoundError(f"Missing native WebView2 host DLL: {dll_path}")
        dll = ctypes.CDLL(str(dll_path))

        dll.wv2_create.argtypes = [ctypes.POINTER(_Wv2Config)]
        dll.wv2_create.restype = ctypes.c_void_p

        dll.wv2_run.argtypes = [ctypes.c_void_p]
        dll.wv2_run.restype = ctypes.c_int

        dll.wv2_get_hwnd.argtypes = [ctypes.c_void_p]
        dll.wv2_get_hwnd.restype = ctypes.c_ssize_t

        dll.wv2_eval_js.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        dll.wv2_eval_js.restype = None

        dll.wv2_navigate.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        dll.wv2_navigate.restype = None

        dll.wv2_suspend.argtypes = [ctypes.c_void_p]
        dll.wv2_suspend.restype = ctypes.c_int

        dll.wv2_resume.argtypes = [ctypes.c_void_p]
        dll.wv2_resume.restype = ctypes.c_int

        dll.wv2_get_cookies.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        dll.wv2_get_cookies.restype = None

        dll.wv2_get_source_url.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        dll.wv2_get_source_url.restype = ctypes.c_int

        dll.wv2_show.argtypes = [ctypes.c_void_p]
        dll.wv2_show.restype = None

        dll.wv2_hide.argtypes = [ctypes.c_void_p]
        dll.wv2_hide.restype = None

        dll.wv2_destroy.argtypes = [ctypes.c_void_p]
        dll.wv2_destroy.restype = None

        dll.wv2_free.argtypes = [ctypes.c_void_p]
        dll.wv2_free.restype = None

        dll.wv2_pick_folder.argtypes = [
            ctypes.c_ssize_t, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_int,
        ]
        dll.wv2_pick_folder.restype = ctypes.c_int

        dll.wv2_open_file.argtypes = [
            ctypes.c_ssize_t, ctypes.c_wchar_p, ctypes.c_wchar_p,
            ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_int,
        ]
        dll.wv2_open_file.restype = ctypes.c_int

        dll.wv2_save_file.argtypes = [
            ctypes.c_ssize_t, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
            ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_int,
        ]
        dll.wv2_save_file.restype = ctypes.c_int

        _DLL_INST = dll
        return dll


def _parse_hex_color(color: str) -> Tuple[int, int, int]:
    s = (color or "#0C0C0C").strip().lstrip("#")
    if len(s) == 6:
        try:
            return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
        except ValueError:
            pass
    return 12, 12, 12


def _build_pywebview_shim(method_names: List[str]) -> str:
    methods_json = json.dumps(method_names, ensure_ascii=True)
    return (
        "(function(){\n"
        "  if (window.__wv2BridgeInstalled) return;\n"
        "  window.__wv2BridgeInstalled = true;\n"
        "  var nextId = 1;\n"
        "  var pending = new Map();\n"
        "  function callPy(method, args) {\n"
        "    return new Promise(function(resolve, reject) {\n"
        "      var id = nextId++;\n"
        "      pending.set(id, { resolve: resolve, reject: reject });\n"
        "      try {\n"
        "        window.chrome.webview.postMessage(JSON.stringify({ id: id, method: method, args: args }));\n"
        "      } catch (e) {\n"
        "        pending.delete(id);\n"
        "        reject(e);\n"
        "      }\n"
        "    });\n"
        "  }\n"
        "  window.__wv2Resolve = function(id, val) {\n"
        "    var p = pending.get(id);\n"
        "    if (p) { pending.delete(id); p.resolve(val); }\n"
        "  };\n"
        "  window.__wv2Reject = function(id, msg) {\n"
        "    var p = pending.get(id);\n"
        "    if (p) { pending.delete(id); p.reject(new Error(msg || 'Python bridge error')); }\n"
        "  };\n"
        "  var api = {};\n"
        f"  var names = {methods_json};\n"
        "  for (var i = 0; i < names.length; i++) {\n"
        "    (function(m) {\n"
        "      api[m] = function() {\n"
        "        return callPy(m, Array.prototype.slice.call(arguments));\n"
        "      };\n"
        "    })(names[i]);\n"
        "  }\n"
        "  window.pywebview = { api: api };\n"
        "  function fireReady() {\n"
        "    if (window.__wv2ReadyFired) return;\n"
        "    window.__wv2ReadyFired = true;\n"
        "    window.dispatchEvent(new Event('pywebviewready'));\n"
        "  }\n"
        "  if (document.readyState === 'loading') {\n"
        "    document.addEventListener('DOMContentLoaded', function() { queueMicrotask(fireReady); }, { once: true });\n"
        "  } else {\n"
        "    queueMicrotask(fireReady);\n"
        "  }\n"
        "})();\n"
    )


class _EventHook:
    def __init__(self) -> None:
        self._handlers: List[Callable[..., Any]] = []

    def __iadd__(self, fn: Callable[..., Any]) -> "_EventHook":
        if fn not in self._handlers:
            self._handlers.append(fn)
        return self

    def __isub__(self, fn: Callable[..., Any]) -> "_EventHook":
        if fn in self._handlers:
            self._handlers.remove(fn)
        return self

    def fire(self, *args: Any, **kwargs: Any) -> List[Any]:
        results: List[Any] = []
        for fn in list(self._handlers):
            results.append(fn(*args, **kwargs))
        return results


class _WindowEvents:
    def __init__(self) -> None:
        self.shown = _EventHook()
        self.ready = _EventHook()
        self.closing = _EventHook()
        self.nav_completed = _EventHook()
        self.cookies = _EventHook()


class NativeWebViewWindow:
    """Native Win32 + WebView2 window with zero .NET / pywebview dependency."""

    def __init__(
        self,
        title: str = "yt-dlp-wrapper",
        url: str = "",
        js_api: Optional[Any] = None,
        width: int = 840,
        height: int = 240,
        min_size: Tuple[int, int] = (680, 160),
        resizable: bool = True,
        background_color: str = "#0C0C0C",
        user_data_dir: Optional[str] = None,
        browser_args: Optional[str] = None,
        icon_path: Optional[str] = None,
        debug: bool = False,
        hidden: bool = False,
        stealth: bool = False,
        banner_text: Optional[str] = None,
    ) -> None:
        self.title = title
        self.url = url
        self.js_api = js_api
        self.width = int(width)
        self.height = int(height)
        self.min_width = int(min_size[0]) if min_size else 0
        self.min_height = int(min_size[1]) if min_size else 0
        self.resizable = bool(resizable)
        self.bg_r, self.bg_g, self.bg_b = _parse_hex_color(background_color)
        self.user_data_dir = user_data_dir or ""
        self.browser_args = browser_args if browser_args is not None else os.environ.get("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "")
        self.icon_path = icon_path or ""
        self.debug = bool(debug)
        self.hidden = bool(hidden)
        self.stealth = bool(stealth)
        self.banner_text = banner_text or ""

        self.events = _WindowEvents()
        self.hwnd: int = 0
        self.browser_pid: int = 0
        self.init_hr: int = 0
        self._handle: Any = None
        self._dll: Optional[ctypes.CDLL] = None
        self._closed = False
        self._cb_refs: List[Any] = []

        self._api_methods: Dict[str, Callable[..., Any]] = {}
        if js_api is not None:
            for name in dir(js_api):
                if name.startswith("_"):
                    continue
                attr = getattr(js_api, name, None)
                if callable(attr):
                    self._api_methods[name] = attr

    def _resolve_navigation_target(self) -> Tuple[str, str, str]:
        """Maps local HTML files to https://app.local/<filename> via virtual host mapping."""
        raw = (self.url or "").strip()
        if not raw:
            return "about:blank", "", ""
        low = raw.lower()
        if low.startswith(("http://", "https://", "about:", "data:", "file://")):
            return raw, "", ""
        p = Path(raw).resolve()
        if p.is_file():
            return f"https://{VIRTUAL_HOST_NAME}/{p.name}", VIRTUAL_HOST_NAME, str(p.parent)
        return raw, "", ""

    def _dispatch_rpc(self, raw_utf8: bytes) -> None:
        try:
            payload = json.loads(raw_utf8.decode("utf-8"))
        except Exception:
            return
        if not isinstance(payload, dict):
            return
        call_id = payload.get("id")
        method = str(payload.get("method") or "")
        args = payload.get("args")
        if not isinstance(args, list):
            args = []

        fn = self._api_methods.get(method)
        if fn is None:
            logger.warning("Unknown bridge RPC method: %s", method)
            err_js = f"window.__wv2Reject && window.__wv2Reject({int(call_id)}, {json.dumps(f'Unknown API method: {method}')});"
            self.evaluate_js(err_js)
            return

        def _worker() -> None:
            try:
                res = fn(*args)
                res_json = json.dumps(res, ensure_ascii=False, default=str)
                self.evaluate_js(f"window.__wv2Resolve && window.__wv2Resolve({int(call_id)}, {res_json});")
            except Exception as exc:
                logger.exception("Bridge RPC %s failed", method)
                err_json = json.dumps(f"{type(exc).__name__}: {exc}", ensure_ascii=False)
                self.evaluate_js(f"window.__wv2Reject && window.__wv2Reject({int(call_id)}, {err_json});")

        threading.Thread(target=_worker, name=f"Wv2Api-{method}", daemon=True).start()

    def run(self) -> int:
        dll = get_wv2_dll()
        self._dll = dll

        nav_url, vhost, vfolder = self._resolve_navigation_target()
        init_script = _build_pywebview_shim(sorted(self._api_methods.keys())) if self._api_methods else ""
        loader_path = _get_loader_dll_path()

        @_ON_SHOWN_CB
        def _cb_shown(hwnd_val: int, _ud: Any) -> None:
            self.hwnd = int(hwnd_val)
            try:
                self.events.shown.fire()
            except Exception:
                logger.exception("on_shown handler failed")

        @_ON_READY_CB
        def _cb_ready(bpid: int, hr: int, _ud: Any) -> None:
            self.browser_pid = int(bpid)
            self.init_hr = int(hr)
            if hr < 0:
                logger.error("WebView2 initialization failed: HRESULT=0x%08X", hr & 0xFFFFFFFF)
            try:
                self.events.ready.fire(bpid, hr)
            except Exception:
                logger.exception("on_ready handler failed")

        @_ON_CLOSING_CB
        def _cb_closing(_ud: Any) -> int:
            try:
                results = self.events.closing.fire()
                if any(r is False for r in results):
                    return 0
            except Exception:
                logger.exception("on_closing handler failed")
            return 1

        @_ON_WEB_MSG_CB
        def _cb_web_msg(msg_bytes: bytes, _ud: Any) -> None:
            if msg_bytes:
                self._dispatch_rpc(msg_bytes)

        @_ON_NAV_COMP_CB
        def _cb_nav_comp(is_ok: int, url_bytes: bytes, _ud: Any) -> None:
            cur_url = url_bytes.decode("utf-8", errors="replace") if url_bytes else ""
            try:
                self.events.nav_completed.fire(bool(is_ok), cur_url)
            except Exception:
                logger.exception("on_nav_completed handler failed")

        @_ON_COOKIES_CB
        def _cb_cookies(json_bytes: bytes, _ud: Any) -> None:
            cookies: List[Dict[str, Any]] = []
            if json_bytes:
                try:
                    parsed = json.loads(json_bytes.decode("utf-8", errors="replace"))
                    if isinstance(parsed, list):
                        cookies = parsed
                except Exception:
                    pass
            try:
                self.events.cookies.fire(cookies)
            except Exception:
                logger.exception("on_cookies handler failed")

        self._cb_refs = [_cb_shown, _cb_ready, _cb_closing, _cb_web_msg, _cb_nav_comp, _cb_cookies]

        cfg = _Wv2Config()
        cfg.title = self.title
        cfg.initial_url = nav_url
        cfg.virtual_host = vhost or None
        cfg.virtual_folder = vfolder or None
        cfg.user_data_dir = self.user_data_dir or None
        cfg.browser_args = self.browser_args or None
        cfg.init_script = init_script or None
        cfg.icon_path = self.icon_path or None
        cfg.loader_dll_path = str(loader_path) if loader_path.is_file() else None
        cfg.banner_text = self.banner_text or None
        cfg.width = self.width
        cfg.height = self.height
        cfg.min_width = self.min_width
        cfg.min_height = self.min_height
        cfg.bg_r = self.bg_r
        cfg.bg_g = self.bg_g
        cfg.bg_b = self.bg_b
        cfg.debug = 1 if self.debug else 0
        cfg.hidden = 1 if self.hidden else 0
        cfg.stealth = 1 if self.stealth else 0
        cfg.resizable = 1 if self.resizable else 0
        cfg.on_shown = _cb_shown
        cfg.on_ready = _cb_ready
        cfg.on_closing = _cb_closing
        cfg.on_web_message = _cb_web_msg if self._api_methods else _ON_WEB_MSG_CB()
        cfg.on_nav_completed = _cb_nav_comp
        cfg.on_cookies = _cb_cookies
        cfg.userdata = None

        handle = dll.wv2_create(ctypes.byref(cfg))
        if not handle:
            raise RuntimeError(
                "Не удалось создать окно Edge WebView2 (проверь наличие WebView2Loader.dll и Evergreen WebView2 Runtime)"
            )
        self._handle = handle
        self.hwnd = int(dll.wv2_get_hwnd(handle))

        try:
            return int(dll.wv2_run(handle))
        finally:
            self._closed = True
            h = self._handle
            self._handle = None
            if h:
                dll.wv2_free(h)

    def evaluate_js(self, script: str) -> None:
        if self._closed or not self._handle or not self._dll or not script:
            return
        self._dll.wv2_eval_js(self._handle, script)

    def navigate(self, url: str) -> None:
        if self._closed or not self._handle or not self._dll or not url:
            return
        self._dll.wv2_navigate(self._handle, url)

    def suspend(self) -> bool:
        if self._closed or not self._handle or not self._dll:
            return False
        return bool(self._dll.wv2_suspend(self._handle))

    def resume(self) -> bool:
        if self._closed or not self._handle or not self._dll:
            return False
        return bool(self._dll.wv2_resume(self._handle))

    def request_cookies(self, uri: str = "") -> None:
        if self._closed or not self._handle or not self._dll:
            return
        self._dll.wv2_get_cookies(self._handle, uri)

    def get_source_url(self) -> str:
        if self._closed or not self._handle or not self._dll:
            return ""
        buf = ctypes.create_string_buffer(4096)
        if self._dll.wv2_get_source_url(self._handle, buf, len(buf)):
            return buf.value.decode("utf-8", errors="replace")
        return ""

    def show(self) -> None:
        if self._closed or not self._handle or not self._dll:
            return
        self._dll.wv2_show(self._handle)

    def restore(self) -> None:
        self.show()

    def hide(self) -> None:
        if self._closed or not self._handle or not self._dll:
            return
        self._dll.wv2_hide(self._handle)

    def destroy(self) -> None:
        if self._closed or not self._handle or not self._dll:
            return
        self._dll.wv2_destroy(self._handle)


def native_pick_folder(
    owner_hwnd: int = 0,
    title: str = "Выберите папку",
    initial_dir: Optional[str] = None,
) -> Optional[Path]:
    dll = get_wv2_dll()
    buf = ctypes.create_unicode_buffer(32768)
    if dll.wv2_pick_folder(int(owner_hwnd or 0), title, initial_dir or "", buf, len(buf)):
        val = buf.value.strip()
        if val:
            return Path(val)
    return None


def native_open_file(
    owner_hwnd: int = 0,
    title: str = "Выберите файл",
    initial_dir: Optional[str] = None,
    filter_name: str = "Текстовые/YAML/JSON (*.txt;*.yaml;*.yml;*.json)",
    filter_spec: str = "*.txt;*.yaml;*.yml;*.json",
) -> Optional[Path]:
    dll = get_wv2_dll()
    buf = ctypes.create_unicode_buffer(32768)
    if dll.wv2_open_file(int(owner_hwnd or 0), title, initial_dir or "", filter_name, filter_spec, buf, len(buf)):
        val = buf.value.strip()
        if val:
            return Path(val)
    return None


def native_save_file(
    owner_hwnd: int = 0,
    title: str = "Сохранить файл",
    initial_dir: Optional[str] = None,
    default_filename: str = "cookies.txt",
    filter_name: str = "Текстовые файлы (*.txt)",
    filter_spec: str = "*.txt",
) -> Optional[Path]:
    dll = get_wv2_dll()
    buf = ctypes.create_unicode_buffer(32768)
    if dll.wv2_save_file(
        int(owner_hwnd or 0), title, initial_dir or "", default_filename, filter_name, filter_spec, buf, len(buf)
    ):
        val = buf.value.strip()
        if val:
            return Path(val)
    return None
