# -*- coding: utf-8 -*-
"""
network/singbox_runner.py
In-process sing-box runner using network/_libbox.pyd.
Runs with 1 mixed port (12211) + Clash API (9090) in idle mode;
opens worker ports only when explicitly requested during sync.
"""

from __future__ import annotations

import json
import time
import atexit
import socket
from typing import Optional, List

from .singbox_config import generate_singbox_config, DEFAULT_LISTEN_PORT, DEFAULT_CLASH_API_PORT
from .clash_client import ClashApiClient
from .models import ProxyNode, ProxyStatus

try:
    from . import _libbox
    _LIBBOX_AVAILABLE = True
except Exception:
    _libbox = None  # type: ignore
    _LIBBOX_AVAILABLE = False


def is_port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.15)
        try:
            s.connect((host, port))
            return True
        except Exception:
            return False


class SingboxRunner:
    """Lifecycle manager for in-process _libbox sing-box instance."""

    def __init__(
        self,
        listen_port: int = DEFAULT_LISTEN_PORT,
        api_port: int = DEFAULT_CLASH_API_PORT,
    ):
        self.listen_port = listen_port
        self.api_port = api_port
        self.clash_client = ClashApiClient(api_port=self.api_port)
        self._status: str = ProxyStatus.STOPPED
        self.last_error: Optional[str] = None
        self._worker_count: int = 0
        self._shared_port: Optional[int] = None
        atexit.register(self.stop)

    @property
    def is_available(self) -> bool:
        return _LIBBOX_AVAILABLE

    @property
    def status(self) -> str:
        if not _LIBBOX_AVAILABLE:
            return ProxyStatus.NO_BINARY
        if _libbox.is_running():
            return ProxyStatus.RUNNING
        return self._status

    @property
    def is_running(self) -> bool:
        if _LIBBOX_AVAILABLE and _libbox.is_running():
            return True
        return False

    @property
    def active_shared_port(self) -> Optional[int]:
        return self._shared_port if self.is_running else None

    def start(
        self,
        nodes: List[ProxyNode],
        current_tag: Optional[str] = None,
        worker_count: int = 0,
        shared_port: Optional[int] = None,
    ) -> bool:
        if not _LIBBOX_AVAILABLE:
            self._status = ProxyStatus.NO_BINARY
            self.last_error = "Модуль _libbox.pyd недоступен"
            return False

        if not nodes:
            self._status = ProxyStatus.NO_NODES
            self.last_error = "Нет рабочих прокси-нод"
            return False

        if self.is_running and self._worker_count == worker_count and self._shared_port == shared_port:
            return True
        if self.is_running:
            self.stop()

        config_dict = generate_singbox_config(
            nodes=nodes,
            current_node_tag=current_tag,
            listen_port=self.listen_port,
            api_port=self.api_port,
            worker_count=worker_count,
            shared_port=shared_port,
        )

        try:
            _libbox.start(json.dumps(config_dict, separators=(",", ":")))
            self._worker_count = worker_count
            self._shared_port = shared_port
            t0 = time.time()
            while time.time() - t0 < 2.5:
                if self.clash_client.is_alive(timeout=0.2):
                    self._status = ProxyStatus.RUNNING
                    self.last_error = None
                    return True
                time.sleep(0.05)
            if _libbox.is_running():
                self._status = ProxyStatus.RUNNING
                self.last_error = None
                return True
        except Exception as e:
            self._shared_port = None
            self._status = ProxyStatus.ERROR
            self.last_error = f"Ошибка запуска _libbox: {e}"
            return False

        self._shared_port = None
        self._status = ProxyStatus.ERROR
        self.last_error = "Clash API не ответил после запуска _libbox"
        return False

    def restart(
        self,
        nodes: List[ProxyNode],
        current_tag: Optional[str] = None,
        worker_count: int = 0,
        shared_port: Optional[int] = None,
    ) -> bool:
        prev_shared = self._shared_port
        self.stop()
        t0 = time.time()
        while time.time() - t0 < 1.0:
            busy = is_port_in_use(self.listen_port) or is_port_in_use(self.api_port)
            if prev_shared is not None and is_port_in_use(prev_shared):
                busy = True
            if not busy:
                break
            time.sleep(0.05)
        return self.start(
            nodes=nodes,
            current_tag=current_tag,
            worker_count=worker_count,
            shared_port=shared_port,
        )

    def stop(self) -> None:
        if _LIBBOX_AVAILABLE and _libbox.is_running():
            try:
                _libbox.stop()
            except Exception:
                pass
        self._worker_count = 0
        self._shared_port = None
        self._status = ProxyStatus.STOPPED
