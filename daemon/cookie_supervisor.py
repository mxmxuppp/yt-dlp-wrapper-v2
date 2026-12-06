# -*- coding: utf-8 -*-
"""
daemon/cookie_supervisor.py
Background supervisor for the single daemon-owned CookieManager:
- 12-hour periodic silent refresh (or when status is expiring/expired/none).
- Only runs when 0 active downloads, >= 15 min idle, AND browser CDP port is already open.
"""

from __future__ import annotations

import time
import logging
import threading
from typing import Optional, Tuple, Callable

from auth.cookie_manager import CookieManager, CookieStatus
from auth import cookhook

logger = logging.getLogger("daemon.cookie_supervisor")

COOKIE_CHECK_INTERVAL = 12 * 3600  # 12 hours


class CookieSupervisor:
    def __init__(
        self,
        cookie_manager: CookieManager,
        cdp_port: int = cookhook.CDP_DEFAULT_PORT,
        active_downloads_fn: Optional[Callable[[], int]] = None,
        user_idle_fn: Optional[Callable[[], bool]] = None,
        on_status_change: Optional[Callable[[], None]] = None,
        on_after_work: Optional[Callable[[], None]] = None,
    ):
        self.cm = cookie_manager
        self.cdp_port = cdp_port
        self.active_downloads_fn = active_downloads_fn
        self.user_idle_fn = user_idle_fn
        self.on_status_change = on_status_change
        self.on_after_work = on_after_work

        self.last_refresh_time: float = time.time()
        self._is_refreshing = False
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.RLock()

    def can_start_refresh(self, force: bool = False) -> bool:
        if self._is_refreshing:
            return False
        if callable(self.active_downloads_fn) and self.active_downloads_fn() > 0:
            return False
        if not force and callable(self.user_idle_fn) and not self.user_idle_fn():
            return False

        now = time.time()
        status = self.cm.status
        is_stale = (now - self.last_refresh_time) >= COOKIE_CHECK_INTERVAL or status in (
            CookieStatus.EXPIRING,
            CookieStatus.EXPIRED,
            CookieStatus.NONE,
        )
        if not force and not is_stale:
            return False

        if not cookhook.ping_cdp_port(self.cdp_port):
            return False
        return True

    def refresh_silent(self, force: bool = False) -> Tuple[bool, Optional[str]]:
        if not self.can_start_refresh(force=force):
            return False, "Условия не выполнены"
        with self._lock:
            self._is_refreshing = True
        try:
            pinned = cookhook.get_pinned_profile(store=self.cm.store)
            res = cookhook.extract_cookies(target=pinned, allow_restart=False, store=self.cm.store)
            self.cm.load()
            if res.success:
                with self._lock:
                    self.last_refresh_time = time.time()
                if callable(self.on_status_change):
                    self.on_status_change()
                return True, None
            return False, res.error
        except Exception as e:
            return False, str(e)
        finally:
            with self._lock:
                self._is_refreshing = False
            if callable(self.on_after_work):
                try:
                    self.on_after_work()
                except Exception:
                    pass

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="CookieSupervisorThread", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                if self.can_start_refresh():
                    self.refresh_silent()
            except Exception as e:
                logger.debug("Ошибка цикла CookieSupervisor: %s", e)
            self._stop_event.wait(60.0)
