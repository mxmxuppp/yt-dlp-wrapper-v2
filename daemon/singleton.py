# -*- coding: utf-8 -*-
"""
daemon/singleton.py
Win32 Named Mutex singleton for the Resident Daemon with Named Pipe arg forwarding.
"""

from __future__ import annotations

import os
import sys
import logging
from pathlib import Path
from typing import List, Optional

from daemon.pipe_ipc import DAEMON_PIPE_NAME, send_pipe_request

logger = logging.getLogger("daemon.singleton")

MUTEX_NAME = "Global\\yt_dlp_wrapper_v2_daemon_mutex"
LOCAL_MUTEX_NAME = "Local\\yt_dlp_wrapper_v2_daemon_mutex"
ERROR_ALREADY_EXISTS = 183
ERROR_ACCESS_DENIED = 5


class AppSingleton:
    def __init__(self, mutex_name: str = MUTEX_NAME, fallback_mutex: str = LOCAL_MUTEX_NAME):
        self.mutex_name = mutex_name
        self.fallback_mutex = fallback_mutex
        self._handle = None
        self.is_primary: bool = False

    def acquire(self) -> bool:
        if sys.platform != "win32":
            self.is_primary = True
            return True

        import ctypes
        from ctypes import wintypes

        k32 = ctypes.windll.kernel32
        k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.GetLastError.restype = wintypes.DWORD

        handle = k32.CreateMutexW(None, False, self.mutex_name)
        last_err = k32.GetLastError()
        if handle == 0 and last_err == ERROR_ACCESS_DENIED:
            handle = k32.CreateMutexW(None, False, self.fallback_mutex)
            last_err = k32.GetLastError()

        if not handle:
            self.is_primary = True
            return True

        if last_err == ERROR_ALREADY_EXISTS:
            k32.CloseHandle(handle)
            self._handle = None
            self.is_primary = False
            return False

        self._handle = handle
        self.is_primary = True
        return True

    def release(self) -> None:
        if self._handle and sys.platform == "win32":
            import ctypes
            try:
                ctypes.windll.kernel32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None
        self.is_primary = False

    def forward_args_to_daemon(
        self,
        args: Optional[List[str]] = None,
        pipe_name: str = DAEMON_PIPE_NAME,
    ) -> bool:
        cli_args = args if args is not None else sys.argv[1:]
        open_dir = self._parse_target_directory(cli_args)
        resp = send_pipe_request(
            pipe_name,
            {"cmd": "OPEN_UI", "dir": open_dir, "args": cli_args},
            timeout_ms=1500,
        )
        return bool(resp and resp.get("status") == "ok")

    @staticmethod
    def _parse_target_directory(args: List[str]) -> Optional[str]:
        for i, arg in enumerate(args):
            if arg in ("--open-dir", "-d") and i + 1 < len(args):
                cand = args[i + 1]
                if Path(cand).is_dir():
                    return str(Path(cand).resolve())
            if arg.startswith("--open-dir="):
                cand = arg.split("=", 1)[1].strip("\"'")
                if Path(cand).is_dir():
                    return str(Path(cand).resolve())
            clean = arg.strip("\"'")
            if clean and os.path.isdir(clean):
                return str(Path(clean).resolve())
        return None
