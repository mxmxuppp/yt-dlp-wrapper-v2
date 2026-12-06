# -*- coding: utf-8 -*-
r"""
daemon/pipe_ipc.py
Unified, zero-dependency Windows Named Pipe JSON IPC using ctypes (kernel32).
- Length-prefixed UTF-8 JSON framing (4-byte unsigned big-endian header + payload).
- No multiprocessing / pickle overhead; safe in both daemon and UI fast-path.
- Two pipes:
  * DAEMON_PIPE_NAME (\\.\pipe\yt_dlp_wrapper_daemon): UI <-> Daemon RPC
  * UI_PIPE_NAME     (\\.\pipe\yt_dlp_wrapper_ui):     Daemon / CLI -> UI window control
"""

from __future__ import annotations

import sys
import json
import time
import struct
import logging
import threading
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger("daemon.pipe_ipc")

DAEMON_PIPE_NAME = r"\\.\pipe\yt_dlp_wrapper_daemon"
UI_PIPE_NAME = r"\\.\pipe\yt_dlp_wrapper_ui"

MAX_MESSAGE_BYTES = 8 * 1024 * 1024  # 8 MB safety cap

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.windll.kernel32
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    PIPE_ACCESS_DUPLEX = 0x00000003
    PIPE_TYPE_BYTE = 0x00000000
    PIPE_READMODE_BYTE = 0x00000000
    PIPE_WAIT = 0x00000000
    PIPE_UNLIMITED_INSTANCES = 255

    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    OPEN_EXISTING = 3
    ERROR_PIPE_CONNECTED = 535
    ERROR_PIPE_BUSY = 231

    _k32.CreateNamedPipeW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
    ]
    _k32.CreateNamedPipeW.restype = wintypes.HANDLE

    _k32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
    _k32.ConnectNamedPipe.restype = wintypes.BOOL

    _k32.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
    _k32.DisconnectNamedPipe.restype = wintypes.BOOL

    _k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    _k32.CreateFileW.restype = wintypes.HANDLE

    _k32.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    _k32.WaitNamedPipeW.restype = wintypes.BOOL

    _k32.ReadFile.argtypes = [
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
    ]
    _k32.ReadFile.restype = wintypes.BOOL

    _k32.WriteFile.argtypes = [
        wintypes.HANDLE, wintypes.LPCVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
    ]
    _k32.WriteFile.restype = wintypes.BOOL

    _k32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    _k32.FlushFileBuffers.restype = wintypes.BOOL

    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL


def _read_exact(handle: Any, n: int) -> Optional[bytes]:
    buf = bytearray()
    while len(buf) < n:
        chunk_size = min(65536, n - len(buf))
        cbuf = ctypes.create_string_buffer(chunk_size)
        read_cnt = wintypes.DWORD(0)
        ok = _k32.ReadFile(handle, cbuf, chunk_size, ctypes.byref(read_cnt), None)
        if not ok or read_cnt.value == 0:
            return None
        buf.extend(cbuf.raw[:read_cnt.value])
    return bytes(buf)


def _write_all(handle: Any, data: bytes) -> bool:
    view = memoryview(data)
    written_total = 0
    while written_total < len(data):
        chunk = bytes(view[written_total:written_total + 65536])
        written = wintypes.DWORD(0)
        ok = _k32.WriteFile(handle, chunk, len(chunk), ctypes.byref(written), None)
        if not ok or written.value == 0:
            return False
        written_total += written.value
    return True


def _read_json_message(handle: Any) -> Optional[Dict[str, Any]]:
    hdr = _read_exact(handle, 4)
    if not hdr:
        return None
    (length,) = struct.unpack(">I", hdr)
    if length == 0 or length > MAX_MESSAGE_BYTES:
        return None
    body = _read_exact(handle, length)
    if not body:
        return None
    obj = json.loads(body.decode("utf-8"))
    return obj if isinstance(obj, dict) else None


def _write_json_message(handle: Any, payload: Dict[str, Any]) -> bool:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_MESSAGE_BYTES:
        raise ValueError(f"IPC message exceeds {MAX_MESSAGE_BYTES} bytes")
    frame = struct.pack(">I", len(raw)) + raw
    ok = _write_all(handle, frame)
    if ok:
        _k32.FlushFileBuffers(handle)
    return ok


def send_pipe_request(
    pipe_name: str,
    payload: Dict[str, Any],
    timeout_ms: int = 2000,
) -> Optional[Dict[str, Any]]:
    """Sends a JSON request over a Windows Named Pipe and returns the JSON response."""
    if sys.platform != "win32":
        return None

    deadline = time.monotonic() + (timeout_ms / 1000.0)
    handle = INVALID_HANDLE_VALUE
    while True:
        handle = _k32.CreateFileW(
            pipe_name,
            GENERIC_READ | GENERIC_WRITE,
            0,
            None,
            OPEN_EXISTING,
            0,
            None,
        )
        if handle != INVALID_HANDLE_VALUE:
            break
        err = _k32.GetLastError()
        remaining = int((deadline - time.monotonic()) * 1000)
        if remaining <= 0:
            return None
        if err == ERROR_PIPE_BUSY:
            _k32.WaitNamedPipeW(pipe_name, min(remaining, 200))
        else:
            return None

    try:
        if not _write_json_message(handle, payload):
            return None
        return _read_json_message(handle)
    except Exception as e:
        logger.debug("Pipe request failed (%s): %s", pipe_name, e)
        return None
    finally:
        _k32.CloseHandle(handle)


def try_show_existing_ui(
    url: Optional[str] = None,
    current_dir: Optional[str] = None,
    open_settings: bool = False,
    mode: Optional[str] = None,
    auto_download: bool = False,
    shift: bool = False,
    pipe_name: str = UI_PIPE_NAME,
) -> bool:
    """Wakes an existing hidden UI window in 0-15ms with full launch parameters."""
    resp = send_pipe_request(
        pipe_name,
        {
            "cmd": "SHOW",
            "url": url,
            "dir": current_dir,
            "open_settings": bool(open_settings),
            "mode": mode,
            "auto_download": bool(auto_download),
            "shift": bool(shift),
        },
        timeout_ms=800,
    )
    return bool(resp and resp.get("status") == "ok")


def send_quit_to_ui(pipe_name: str = UI_PIPE_NAME) -> bool:
    resp = send_pipe_request(pipe_name, {"cmd": "QUIT"}, timeout_ms=800)
    return bool(resp and resp.get("status") == "ok")


class PipeServer:
    """Multi-client threaded JSON Named Pipe server."""

    def __init__(
        self,
        pipe_name: str,
        handler: Callable[[Dict[str, Any]], Dict[str, Any]],
        thread_name: str = "PipeServer",
    ):
        self.pipe_name = pipe_name
        self.handler = handler
        self.thread_name = thread_name
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._running = False

    @property
    def is_running(self) -> bool:
        return self._running

    def start(self) -> bool:
        if sys.platform != "win32":
            return False
        if self._running:
            return True
        self._stop_event.clear()
        self._running = True
        self._thread = threading.Thread(target=self._accept_loop, name=self.thread_name, daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        self._stop_event.set()
        # Connect once with a dummy wakeup so ConnectNamedPipe unblocks cleanly
        try:
            send_pipe_request(self.pipe_name, {"cmd": "_WAKEUP"}, timeout_ms=300)
        except Exception:
            pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def _create_instance(self) -> Any:
        return _k32.CreateNamedPipeW(
            self.pipe_name,
            PIPE_ACCESS_DUPLEX,
            PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT,
            PIPE_UNLIMITED_INSTANCES,
            65536,
            65536,
            0,
            None,
        )

    def _accept_loop(self) -> None:
        while not self._stop_event.is_set():
            handle = self._create_instance()
            if handle == INVALID_HANDLE_VALUE:
                time.sleep(0.1)
                continue

            connected = _k32.ConnectNamedPipe(handle, None)
            if not connected:
                err = _k32.GetLastError()
                if err != ERROR_PIPE_CONNECTED:
                    _k32.CloseHandle(handle)
                    continue

            if self._stop_event.is_set():
                try:
                    _read_json_message(handle)
                    _write_json_message(handle, {"status": "stopping"})
                except Exception:
                    pass
                _k32.DisconnectNamedPipe(handle)
                _k32.CloseHandle(handle)
                break

            t = threading.Thread(target=self._handle_client, args=(handle,), daemon=True)
            t.start()

    def _handle_client(self, handle: Any) -> None:
        try:
            req = _read_json_message(handle)
            if req is None:
                return
            if req.get("cmd") == "_WAKEUP":
                _write_json_message(handle, {"status": "ok"})
                return
            try:
                resp = self.handler(req)
                if not isinstance(resp, dict):
                    resp = {"status": "ok", "data": resp}
            except Exception as e:
                logger.debug("IPC handler error for %s: %s", req.get("cmd"), e)
                resp = {"status": "error", "error": str(e)}
            _write_json_message(handle, resp)
        except Exception as e:
            logger.debug("IPC client error: %s", e)
        finally:
            try:
                _k32.DisconnectNamedPipe(handle)
            except Exception:
                pass
            try:
                _k32.CloseHandle(handle)
            except Exception:
                pass
