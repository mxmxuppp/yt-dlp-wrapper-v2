# -*- coding: utf-8 -*-
"""
daemon/proxy_supervisor.py
Background supervisor for the single daemon-owned ProxyManager:
- 4-hour periodic sync when 0 active downloads & >= 15 min idle.
- Trims working set after sync.
"""

from __future__ import annotations

import time
import logging
import threading
from typing import Optional, Callable

from network.proxy_manager import ProxyManager

logger = logging.getLogger("daemon.proxy_supervisor")

PROXY_SYNC_INTERVAL = 4 * 3600       # 4 hours
USER_INACTIVITY_THRESHOLD = 15 * 60  # 15 minutes


class ProxySupervisor:
    def __init__(
        self,
        proxy_manager: ProxyManager,
        active_downloads_fn: Optional[Callable[[], int]] = None,
        on_status_change: Optional[Callable[[], None]] = None,
        on_after_work: Optional[Callable[[], None]] = None,
    ):
        self.pm = proxy_manager
        self.active_downloads_fn = active_downloads_fn
        self.on_status_change = on_status_change
        self.on_after_work = on_after_work

        self.last_sync_time: float = time.time()
        self.last_user_activity: float = time.time()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.RLock()

    def record_user_activity(self) -> None:
        with self._lock:
            self.last_user_activity = time.time()

    def _active_downloads(self) -> int:
        if callable(self.active_downloads_fn):
            try:
                return int(self.active_downloads_fn())
            except Exception:
                return 0
        return 0

    def can_start_sync(self, force: bool = False) -> bool:
        if self.pm.is_syncing:
            return False
        if self._active_downloads() > 0:
            return False
        if force:
            return True
        now = time.time()
        if (now - self.last_sync_time) < PROXY_SYNC_INTERVAL:
            return False
        if (now - self.last_user_activity) < USER_INACTIVITY_THRESHOLD:
            return False
        return True

    def start(self) -> None:
        if self.pm.enabled and self.pm.nodes and not self.pm.is_running:
            self.pm.start(worker_count=0)
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="ProxySupervisorThread", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        if self.pm.is_running:
            self.pm.stop()

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                if self.can_start_sync():
                    logger.info("Фоновая периодическая синхронизация прокси...")
                    res = self.pm.sync_nodes()
                    self.last_sync_time = time.time()
                    if callable(self.on_status_change):
                        self.on_status_change()
                    if callable(self.on_after_work):
                        self.on_after_work()
                    logger.info("Фоновая синхронизация прокси завершена: %s", res)
            except Exception as e:
                logger.debug("Ошибка цикла ProxySupervisor: %s", e)
            self._stop_event.wait(30.0)
