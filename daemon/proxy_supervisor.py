# -*- coding: utf-8 -*-
"""
daemon/proxy_supervisor.py
Background supervisor for the single daemon-owned ProxyManager:
- Gentle background node health pinging (~1 node / 5s) with latency hysteresis
  (HEALTH_PROBE_MAX_LATENCY_MS = 1500ms) and anti-double-hit protection:
  evicts only persistently dead/broken nodes and smoothly switches away from degraded active nodes.
- 4-hour periodic full subscription sync when 0 active downloads & >= 15 min idle
  (plus low-pool resync when healthy nodes drop below MIN_HEALTHY_POOL_RESYNC).
- Trims working set after full sync.
"""

from __future__ import annotations

import time
import logging
import threading
from typing import Optional, Callable

from network.proxy_manager import ProxyManager, HEALTH_PROBE_MAX_LATENCY_MS

logger = logging.getLogger("daemon.proxy_supervisor")

PROXY_SYNC_INTERVAL = 4 * 3600       # 4 hours
USER_INACTIVITY_THRESHOLD = 15 * 60  # 15 minutes
HEALTH_PROBE_INTERVAL = 5.0          # gentle cadence (~12 probes/min) to avoid hammering free nodes
HEALTH_OFFLINE_BACKOFF = 10.0        # pause briefly when local network appears offline
HEALTH_FLUSH_INTERVAL = 60.0         # persist refreshed latencies at most once per minute
CURRENT_NODE_RECHECK_EVERY = 6       # prioritize active node every N probes (~30s)
SYNC_CHECK_INTERVAL = 30.0           # check periodic sync eligibility every 30s
MIN_HEALTHY_POOL_RESYNC = 3          # trigger early resync if healthy pool shrinks below 3
LOW_POOL_SYNC_COOLDOWN = 5 * 60      # avoid rapid GitHub refetch loops if subscription is empty


class ProxySupervisor:
    def __init__(
        self,
        proxy_manager: ProxyManager,
        active_downloads_fn: Optional[Callable[[], int]] = None,
        on_status_change: Optional[Callable[[], None]] = None,
        on_after_work: Optional[Callable[[], None]] = None,
        probe_interval: float = HEALTH_PROBE_INTERVAL,
        max_latency_ms: int = HEALTH_PROBE_MAX_LATENCY_MS,
    ):
        self.pm = proxy_manager
        self.active_downloads_fn = active_downloads_fn
        self.on_status_change = on_status_change
        self.on_after_work = on_after_work
        self.probe_interval = max(1.0, float(probe_interval))
        self.max_latency_ms = int(max_latency_ms)

        self.last_sync_time: float = time.time()
        self.last_user_activity: float = time.time()
        self._last_flush_time: float = time.monotonic()
        self._last_sync_check_time: float = 0.0
        self._last_low_pool_sync_time: float = 0.0
        self._probe_index: int = 0
        self._probes_since_current: int = CURRENT_NODE_RECHECK_EVERY
        self._last_probed_tag: Optional[str] = None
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

    def _needs_low_pool_resync(self) -> bool:
        if not self.pm.enabled or self.pm.is_syncing:
            return False
        if not self.pm.last_synced_at and not self.pm.nodes:
            return False
        if self._active_downloads() > 0:
            return False
        if self.pm._consecutive_global_fails > 0:
            return False
        if self.pm.get_healthy_node_count() >= MIN_HEALTHY_POOL_RESYNC:
            return False
        return (time.time() - self._last_low_pool_sync_time) >= LOW_POOL_SYNC_COOLDOWN

    def _pick_next_probe_tag(self) -> Optional[str]:
        tags = self.pm.get_node_tags_snapshot()
        if not tags:
            return None
        curr_tag = self.pm.current_node_tag
        if (
            curr_tag
            and curr_tag in tags
            and self._probes_since_current >= CURRENT_NODE_RECHECK_EVERY
            and (len(tags) == 1 or curr_tag != self._last_probed_tag)
        ):
            self._probes_since_current = 0
            self._last_probed_tag = curr_tag
            return curr_tag
        self._probes_since_current += 1
        idx = self._probe_index % len(tags)
        chosen = tags[idx]
        if len(tags) > 1 and chosen == self._last_probed_tag:
            idx = (idx + 1) % len(tags)
            chosen = tags[idx]
        self._probe_index = (idx + 1) % len(tags)
        self._last_probed_tag = chosen
        return chosen

    def probe_once(self) -> Optional[dict]:
        """Runs a single background health probe against the next node in round-robin order."""
        if not self.pm.enabled or self.pm.is_syncing or not self.pm.is_running:
            return None
        tag = self._pick_next_probe_tag()
        if not tag:
            return None
        res = self.pm.probe_node_health(tag, max_latency_ms=self.max_latency_ms)
        if res.get("switched_to") or res.get("evicted"):
            logger.info(
                "Фоновый пинг %s: healthy=%s yt=%s ytm=%s ytm_blocked=%s evicted=%s switched=%s",
                tag,
                res.get("healthy"),
                res.get("yt"),
                res.get("ytm"),
                res.get("ytm_blocked"),
                res.get("evicted"),
                res.get("switched_to"),
            )
            if res.get("switched_to"):
                # Verify the newly switched active node promptly on the next probe cycle
                self._probes_since_current = CURRENT_NODE_RECHECK_EVERY
            if callable(self.on_status_change):
                try:
                    self.on_status_change()
                except Exception:
                    pass
        now_mono = time.monotonic()
        if (now_mono - self._last_flush_time) >= HEALTH_FLUSH_INTERVAL:
            self._last_flush_time = now_mono
            self.pm.flush_health_changes()
        return res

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
            self._thread.join(timeout=2.0)
        try:
            self.pm.flush_health_changes()
        except Exception:
            pass
        if self.pm.is_running:
            self.pm.stop()

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            tick_start = time.monotonic()
            wait_sec = self.probe_interval
            try:
                # 1. Periodic full subscription sync (every 30s check) or low-pool recovery
                if (tick_start - self._last_sync_check_time) >= SYNC_CHECK_INTERVAL:
                    self._last_sync_check_time = tick_start
                    low_pool = self._needs_low_pool_resync()
                    if self.can_start_sync() or low_pool:
                        reason = "мало живых нод" if low_pool else "плановая"
                        logger.info("Фоновая синхронизация прокси (%s)...", reason)
                        if low_pool:
                            self._last_low_pool_sync_time = time.time()
                        res = self.pm.sync_nodes()
                        self.last_sync_time = time.time()
                        self._probe_index = 0
                        self._probes_since_current = CURRENT_NODE_RECHECK_EVERY
                        self._last_probed_tag = None
                        if callable(self.on_status_change):
                            self.on_status_change()
                        if callable(self.on_after_work):
                            self.on_after_work()
                        logger.info("Фоновая синхронизация прокси завершена: %s", res)

                # 2. Gentle background health check (paused while downloading)
                if (
                    self.pm.enabled
                    and self.pm.is_running
                    and not self.pm.is_syncing
                    and self._active_downloads() == 0
                ):
                    probe_res = self.probe_once()
                    if probe_res and probe_res.get("offline_suspected"):
                        wait_sec = HEALTH_OFFLINE_BACKOFF
                    else:
                        elapsed = time.monotonic() - tick_start
                        wait_sec = max(0.2, self.probe_interval - elapsed)
                else:
                    wait_sec = 5.0
            except Exception as e:
                logger.debug("Ошибка цикла ProxySupervisor: %s", e)
                wait_sec = 3.0
            self._stop_event.wait(wait_sec)
