# -*- coding: utf-8 -*-
"""
network/singbox_runner.py
In-process sing-box runner using network/_libbox.pyd.
Supports Dual-Lane selectors (GLOBAL on 12211, independent SHARED on 10808)
and exact config fingerprinting so node-pool updates always reload cleanly.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import logging
import os
import re
import socket
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .singbox_config import generate_singbox_config, DEFAULT_LISTEN_PORT, DEFAULT_CLASH_API_PORT
from .clash_client import ClashApiClient
from .models import ProxyNode, ProxyStatus

logger = logging.getLogger("network.singbox_runner")

_BAD_OUTBOUND_IDX_RE = re.compile(r"(?:initialize\s+outbound|outbounds)\[(\d+)\]", re.IGNORECASE)
_PROTECTED_OUTBOUND_TYPES = {"selector", "urltest", "direct", "block", "dns"}

_LIBBOX_LOCK = threading.Lock()
_libbox: Any = None
_LIBBOX_LOAD_TRIED = False
_LIBBOX_BINARY_EXISTS = any(Path(__file__).resolve().parent.glob("_libbox*.pyd"))


def _get_libbox() -> Any:
    """Lazily imports _libbox.pyd (with low-memory Go GC defaults) only when sing-box actually starts."""
    global _libbox, _LIBBOX_LOAD_TRIED
    if _LIBBOX_LOAD_TRIED:
        return _libbox
    with _LIBBOX_LOCK:
        if _LIBBOX_LOAD_TRIED:
            return _libbox
        os.environ.setdefault("GOGC", "20")
        os.environ.setdefault("GOMEMLIMIT", "24MiB")
        try:
            from . import _libbox as _mod
            _libbox = _mod
        except Exception:
            _libbox = None
        _LIBBOX_LOAD_TRIED = True
        return _libbox


def is_port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    """Fast port occupancy check: attempts TCP bind first (<0.1ms), falls back to connect probe."""
    try:
        p = int(port)
    except (TypeError, ValueError):
        return False
    # Fast connect check first for actively listening services on loopback
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.08)
        try:
            s.connect((host, p))
            return True
        except Exception:
            pass
    # Verify port can actually be bound (catches non-listening or exclusive binds)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sb:
        try:
            sb.bind((host, p))
            return False
        except OSError:
            return True


def alloc_free_ports(count: int, host: str = "127.0.0.1") -> List[int]:
    """Allocates `count` distinct currently-free ephemeral TCP ports on loopback."""
    socks: List[socket.socket] = []
    ports: List[int] = []
    try:
        for _ in range(max(0, int(count))):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind((host, 0))
            ports.append(int(s.getsockname()[1]))
            socks.append(s)
    finally:
        for s in socks:
            try:
                s.close()
            except Exception:
                pass
    return ports


class SingboxRunner:
    """Lifecycle manager for in-process _libbox sing-box instance."""

    def __init__(
        self,
        listen_port: int = DEFAULT_LISTEN_PORT,
        api_port: int = DEFAULT_CLASH_API_PORT,
    ):
        self.listen_port = int(listen_port)
        self.api_port = int(api_port)
        self.clash_client = ClashApiClient(api_port=self.api_port)
        self._status: str = ProxyStatus.STOPPED
        self.last_error: Optional[str] = None
        self._worker_count: int = 0
        self._shared_port: Optional[int] = None
        self._config_hash: Optional[str] = None
        atexit.register(self.stop)

    @property
    def is_available(self) -> bool:
        if _LIBBOX_LOAD_TRIED:
            return _libbox is not None
        return _LIBBOX_BINARY_EXISTS

    @property
    def status(self) -> str:
        if not self.is_available:
            return ProxyStatus.NO_BINARY
        if _libbox is not None and _libbox.is_running():
            return ProxyStatus.RUNNING
        return self._status

    @property
    def is_running(self) -> bool:
        if _libbox is not None and _libbox.is_running():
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
        shared_nodes: Optional[List[ProxyNode]] = None,
        shared_tag: Optional[str] = None,
        worker_ports: Optional[Sequence[int]] = None,
    ) -> bool:
        libbox = _get_libbox()
        if libbox is None:
            self._status = ProxyStatus.NO_BINARY
            self.last_error = "Модуль _libbox.pyd недоступен"
            return False

        if not nodes and not shared_nodes:
            self._status = ProxyStatus.NO_NODES
            self.last_error = "Нет рабочих прокси-нод"
            return False

        config_dict = generate_singbox_config(
            nodes=nodes or (shared_nodes or []),
            current_node_tag=current_tag,
            listen_port=self.listen_port,
            api_port=self.api_port,
            worker_count=worker_count,
            shared_port=shared_port,
            shared_nodes=shared_nodes,
            shared_node_tag=shared_tag,
            worker_ports=worker_ports,
        )
        config_json = json.dumps(config_dict, separators=(",", ":"))
        cfg_hash = hashlib.sha1(config_json.encode("utf-8")).hexdigest()

        if self.is_running and self._config_hash == cfg_hash:
            return True
        if self.is_running:
            self.stop()

        # Defensive auto-quarantine loop: if an exotic node still triggers a sing-box
        # `initialize outbound[N]: ...` error, prune ONLY that bad outbound and retry immediately
        # so one malformed public-subscription node can NEVER break the entire proxy pool.
        max_prune_attempts = 30
        pruned_count = 0
        last_exc: Optional[Exception] = None
        started_ok = False

        for _ in range(max_prune_attempts + 1):
            try:
                libbox.start(config_json)
                started_ok = True
                break
            except Exception as e:
                last_exc = e
                pruned_tag = self._prune_failed_outbound(config_dict, str(e))
                if not pruned_tag:
                    break
                pruned_count += 1
                logger.warning("Пропущена несовместимая нода sing-box (%s): %s", pruned_tag, e)
                config_json = json.dumps(config_dict, separators=(",", ":"))

        if not started_ok:
            self._shared_port = None
            self._config_hash = None
            self._status = ProxyStatus.ERROR
            self.last_error = f"Ошибка запуска _libbox: {last_exc}"
            logger.error(
                "Не удалось запустить _libbox (listen=%d api=%d shared=%s nodes=%d): %s",
                self.listen_port,
                self.api_port,
                shared_port,
                len(nodes or (shared_nodes or [])),
                last_exc,
            )
            return False

        if pruned_count:
            cfg_hash = hashlib.sha1(config_json.encode("utf-8")).hexdigest()

        self._worker_count = len(worker_ports) if worker_ports else int(worker_count)
        self._shared_port = shared_port
        self._config_hash = cfg_hash
        t0 = time.monotonic()
        while time.monotonic() - t0 < 2.5:
            if self.clash_client.is_alive(timeout=0.2):
                self._status = ProxyStatus.RUNNING
                self.last_error = None
                return True
            time.sleep(0.03)
        if libbox.is_running():
            self._status = ProxyStatus.RUNNING
            self.last_error = None
            return True

        self._shared_port = None
        self._config_hash = None
        self._status = ProxyStatus.ERROR
        self.last_error = "Clash API не ответил после запуска _libbox"
        logger.error(
            "Clash API не ответил за 2.5с после запуска _libbox (listen=%d api=%d shared=%s)",
            self.listen_port,
            self.api_port,
            shared_port,
        )
        return False

    @staticmethod
    def _prune_failed_outbound(config_dict: Dict[str, Any], error_msg: str) -> Optional[str]:
        """Removes a single failing node outbound referenced by index in sing-box's error message."""
        m = _BAD_OUTBOUND_IDX_RE.search(error_msg or "")
        if not m:
            return None
        idx = int(m.group(1))
        outbounds = config_dict.get("outbounds")
        if not isinstance(outbounds, list) or idx < 0 or idx >= len(outbounds):
            return None
        bad = outbounds[idx]
        if not isinstance(bad, dict):
            return None
        if str(bad.get("type") or "").lower() in _PROTECTED_OUTBOUND_TYPES:
            return None
        bad_tag = str(bad.get("tag") or "")
        if not bad_tag:
            return None

        del outbounds[idx]
        for ob in outbounds:
            if isinstance(ob, dict) and ob.get("type") == "selector":
                ob_list = [t for t in (ob.get("outbounds") or []) if t != bad_tag]
                if not ob_list:
                    ob_list = ["direct"]
                ob["outbounds"] = ob_list
                if ob.get("default") == bad_tag or ob.get("default") not in ob_list:
                    ob["default"] = ob_list[0]
        return bad_tag

    def restart(
        self,
        nodes: List[ProxyNode],
        current_tag: Optional[str] = None,
        worker_count: int = 0,
        shared_port: Optional[int] = None,
        shared_nodes: Optional[List[ProxyNode]] = None,
        shared_tag: Optional[str] = None,
        worker_ports: Optional[Sequence[int]] = None,
    ) -> bool:
        prev_shared = self._shared_port
        self.stop()
        t0 = time.monotonic()
        while time.monotonic() - t0 < 1.2:
            busy = is_port_in_use(self.listen_port) or is_port_in_use(self.api_port)
            if prev_shared is not None and is_port_in_use(prev_shared):
                busy = True
            if not busy:
                break
            time.sleep(0.03)
        return self.start(
            nodes=nodes,
            current_tag=current_tag,
            worker_count=worker_count,
            shared_port=shared_port,
            shared_nodes=shared_nodes,
            shared_tag=shared_tag,
            worker_ports=worker_ports,
        )

    def stop(self) -> None:
        if _libbox is not None and _libbox.is_running():
            try:
                _libbox.stop()
            except Exception:
                pass
        self._worker_count = 0
        self._shared_port = None
        self._config_hash = None
        self._status = ProxyStatus.STOPPED
