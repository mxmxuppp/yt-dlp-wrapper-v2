# -*- coding: utf-8 -*-
"""
daemon/cookie_supervisor.py
Background supervisor for the single daemon-owned CookieManager:
- Silently cleans up any leftover v2.1/v2.2 legacy CDP shortcuts or 'User Data Real' junctions
  once the target browser is closed.
- Auto-refreshes YouTube cookies every 6 hours (or when expiring/expired) with zero user disruption:
  1) Built-in WebView2 session: runs invisible offscreen refresh routed through ProxyManager.
  2) Firefox / Gecko: reads shadow SQLite copy even while Firefox is open.
  3) Chromium: passively waits until the pinned browser is closed (or has CDP), then runs safe temp-copy.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Callable, Optional, Tuple

from auth import cookhook
from auth.cookie_manager import COOKIES_SECTION, CookieManager, CookieStatus
from auth.webview_session import has_webview_session

logger = logging.getLogger("daemon.cookie_supervisor")

COOKIE_CHECK_INTERVAL = 6 * 3600  # 6 hours


class CookieSupervisor:
    def __init__(
        self,
        cookie_manager: CookieManager,
        cdp_port: int = cookhook.CDP_DEFAULT_PORT,
        active_downloads_fn: Optional[Callable[[], int]] = None,
        user_idle_fn: Optional[Callable[[], bool]] = None,
        proxy_url_fn: Optional[Callable[[], Optional[str]]] = None,
        on_status_change: Optional[Callable[[], None]] = None,
        on_after_work: Optional[Callable[[], None]] = None,
    ):
        self.cm = cookie_manager
        self.cdp_port = cdp_port
        self.active_downloads_fn = active_downloads_fn
        self.user_idle_fn = user_idle_fn
        self.proxy_url_fn = proxy_url_fn
        self.on_status_change = on_status_change
        self.on_after_work = on_after_work

        self.last_refresh_time: float = time.time()
        self._last_attempt_time: float = 0.0
        self._is_refreshing = False
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.RLock()

    def _get_proxy_url(self) -> Optional[str]:
        if callable(self.proxy_url_fn):
            try:
                return self.proxy_url_fn()
            except Exception:
                return None
        return None

    def _can_extract_silently_now(self) -> Tuple[bool, str]:
        """Determines whether a silent zero-disruption refresh can run right now."""
        auth_source = self.cm.store.get_str(COOKIES_SECTION, "AuthSource", "")
        if auth_source == "webview" and has_webview_session():
            return True, "webview"

        pinned = cookhook.get_pinned_profile(store=self.cm.store)
        if pinned:
            engine = str(pinned.get("engine") or "chromium").lower()
            if engine == "gecko":
                return True, "browser"
            exe_str = str(pinned.get("browser_path") or "").strip()
            if exe_str:
                exe_p = Path(exe_str)
                if exe_p.is_file():
                    if not cookhook.is_browser_exe_running(exe_p):
                        return True, "browser"
                    port, _ = cookhook.find_cdp_port_for_exe(exe_p)
                    if port is not None:
                        return True, "browser"
            return False, "browser"

        # If no pinned browser and no WebView2 session, allow silent refresh if any WebView2 session exists
        if has_webview_session():
            return True, "webview"
        return False, "none"

    def can_start_refresh(self, force: bool = False) -> bool:
        if self._is_refreshing:
            return False
        if callable(self.active_downloads_fn) and self.active_downloads_fn() > 0:
            return False
        if not force and callable(self.user_idle_fn) and not self.user_idle_fn():
            return False

        now = time.time()
        if not force and (now - self._last_attempt_time) < 300.0:
            return False

        status = self.cm.status
        is_stale = (now - self.last_refresh_time) >= COOKIE_CHECK_INTERVAL or status in (
            CookieStatus.EXPIRING,
            CookieStatus.EXPIRED,
        )
        if not force and not is_stale:
            return False

        ok, _ = self._can_extract_silently_now()
        return ok

    def refresh_silent(self, force: bool = False) -> Tuple[bool, Optional[str]]:
        if not self.can_start_refresh(force=force):
            return False, "Условия не выполнены"
        with self._lock:
            self._is_refreshing = True
            self._last_attempt_time = time.time()
        try:
            _, src_mode = self._can_extract_silently_now()
            pinned = None if src_mode == "webview" else cookhook.get_pinned_profile(store=self.cm.store)
            res = cookhook.extract_cookies(
                target=pinned,
                allow_restart=False,
                store=self.cm.store,
                proxy_url=self._get_proxy_url(),
                source_mode=src_mode,
            )
            self.cm.load()
            if res.success:
                with self._lock:
                    self.last_refresh_time = time.time()
                logger.info(
                    "Фоновое обновление кук успешно (source=%s, yt_status=%s, total=%d).",
                    src_mode,
                    self.cm.youtube_status,
                    self.cm.total_count,
                )
                if callable(self.on_status_change):
                    self.on_status_change()
                return True, None
            logger.warning("Фоновое обновление кук не удалось (source=%s): %s", src_mode, res.error)
            return False, res.error
        except Exception as e:
            logger.warning("Исключение при фоновом обновлении кук: %s", e)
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
                # Silently clean up any leftover v2.1/v2.2 junctions once their browser closes
                if cookhook.get_legacy_artifacts_status(store=self.cm.store).get("has_legacy"):
                    cookhook.cleanup_legacy_cdp_artifacts(store=self.cm.store)
                if self.can_start_refresh():
                    self.refresh_silent()
            except Exception as e:
                logger.debug("Ошибка цикла CookieSupervisor: %s", e)
            self._stop_event.wait(300.0)
