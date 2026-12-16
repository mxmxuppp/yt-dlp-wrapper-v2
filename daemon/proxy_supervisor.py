# -*- coding: utf-8 -*-
"""
daemon/proxy_supervisor.py
3-Tier Continuous Zero-Load Supervisor for ProxyManager:
- Tier 1 (Active Watchdog, ~15s):
  * Auto-restarts _libbox if it crashed or dropped out.
  * Detects Windows Sleep/Hibernate wakeups (wall-clock jump) and immediately revalidates active lanes + host IP.
  * Monitors active SHARED (10808 / YTM) node continuously — even during active downloads!
  * Periodically runs a lightweight deep YTM/403 check on the active 10808 node so silent 403 bans fail over in <10ms.
  * Applies deferred background pool updates cleanly once active downloads hit 0.
- Tier 2 (Standby Round-Robin, ~12s when idle):
  * Gently probes standby nodes to keep backups warm and evict dead nodes (with offline-outage protection).
- Tier 3 (Continuous Zero-Load Background Profile Refresh):
  * Tracks persisted last_synced_ts (survives reboots!).
  * Runs isolated low-priority --proxy-sync-worker in a background thread with zero downtime on 10808/12211.
  * Refreshes profiles on schedule (default 45 min) OR early when healthy pool shrinks below MIN_HEALTHY_POOL_RESYNC.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Optional

from network.proxy_manager import (
    HEALTH_PROBE_MAX_LATENCY_MS,
    LANE_DOWNLOAD,
    LANE_SHARED,
    ProxyManager,
)

logger = logging.getLogger("daemon.proxy_supervisor")

PROXY_SYNC_INTERVAL = 45 * 60          # default 45 minutes (overridden per profile.refresh_interval_min)
USER_INACTIVITY_THRESHOLD = 15 * 60    # exported for other daemon supervisors (Cookie/Ytdlp)
HEALTH_PROBE_INTERVAL = 10.0           # gentle cadence (~6 probes/min) when active
IDLE_STANDBY_PROBE_INTERVAL = 60.0     # low-wakeup cadence when user is idle & 10808 is off
IDLE_SHARED_STANDBY_INTERVAL = 20.0    # keeps 10808 watchdog responsive while easing standby probes
ACTIVE_SHARED_RECHECK_SEC = 20.0       # active 10808 node ping cadence (never paused by downloads!)
ACTIVE_SHARED_DEEP_YTM_SEC = 75.0      # periodic real YTM 403 check on active 10808 node (fast failover on free IPs)
HEALTH_OFFLINE_BACKOFF = 12.0          # pause briefly when local network appears offline
HEALTH_FLUSH_INTERVAL = 60.0           # persist refreshed latencies at most once per minute
CURRENT_NODE_RECHECK_EVERY = 4         # prioritize active node every N standby probes
SYNC_CHECK_INTERVAL = 30.0             # check profile refresh schedule every 30s
MIN_HEALTHY_POOL_RESYNC = 5            # trigger early gentle refresh if healthy pool shrinks below 5
LOW_POOL_SYNC_COOLDOWN = 5 * 60        # avoid rapid refetch loops if subscription is temporarily broken
SYNC_FAIL_BASE_COOLDOWN = 5 * 60       # initial retry backoff (5m -> 10m -> 20m) after failed sync
SYNC_FAIL_MAX_COOLDOWN = 20 * 60       # cap retry backoff after repeated subscription failures
SLEEP_WAKE_DRIFT_SEC = 25.0            # wall-clock vs monotonic jump indicates Windows Sleep/Resume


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

        self.last_user_activity: float = time.time()
        self._last_flush_time: float = time.monotonic()
        self._last_sync_check_time: float = 0.0
        self._last_shared_check_mono: float = 0.0
        self._last_shared_deep_mono: float = 0.0
        self._last_low_pool_sync_by_profile: dict[str, float] = {}
        self._sync_fail_streak_by_profile: dict[str, int] = {}
        self._next_sync_retry_by_profile: dict[str, float] = {}
        self._last_wall_minus_mono: float = time.time() - time.monotonic()
        self._probe_index: int = 0
        self._probes_since_current: int = CURRENT_NODE_RECHECK_EVERY
        self._last_probed_tag: Optional[str] = None
        self._bg_sync_thread: Optional[threading.Thread] = None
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

    def _notify_status(self) -> None:
        if callable(self.on_status_change):
            try:
                self.on_status_change()
            except Exception:
                pass

    def _find_profile_due_for_refresh(self) -> Optional[tuple[str, str]]:
        """
        Finds the highest-priority profile needing gentle background refresh.
        Prioritizes profiles bound to active DOWNLOAD (12211) and SHARED (10808) lanes.
        """
        if not self.pm.enabled or self.pm.is_syncing:
            return None
        if self.pm._consecutive_global_fails >= 3:
            return None

        now = time.time()
        with self.pm._lock:
            dl_pid = self.pm.active_profile_id
            sh_pid = self.pm.get_effective_shared_profile_id()
            # Only auto-refresh profiles actively bound to DOWNLOAD (12211) or SHARED (10808);
            # idle backup profiles refresh automatically once selected onto either lane.
            ordered_ids: list[str] = []
            for pid in (sh_pid, dl_pid):
                if pid in self.pm.profiles and pid not in ordered_ids:
                    ordered_ids.append(pid)

            for pid in ordered_ids:
                prof = self.pm.profiles[pid]
                if not prof.auto_refresh:
                    continue
                if prof.source_type == "custom" and not self.pm.get_custom_proxies_text(pid).strip():
                    continue
                if now < self._next_sync_retry_by_profile.get(pid, 0.0):
                    continue

                healthy = prof.healthy_count()
                last_ts = int(prof.last_synced_ts or 0)
                interval_sec = max(600, int(prof.refresh_interval_min) * 60)

                # 1. Low healthy pool (only if profile was synced before or had nodes)
                if healthy < MIN_HEALTHY_POOL_RESYNC and (last_ts > 0 or prof.nodes):
                    last_lp = self._last_low_pool_sync_by_profile.get(pid, 0.0)
                    if (now - last_lp) >= LOW_POOL_SYNC_COOLDOWN:
                        return pid, "мало живых нод"

                # 2. Scheduled continuous background refresh (survives reboots via persisted last_synced_ts!)
                if last_ts > 0 and (now - last_ts) >= interval_sec:
                    return pid, "плановое фоновое"

                # 3. Initial auto-seed for an empty profile with configured sources that has never synced yet
                has_sources = (
                    prof.source_type == "url"
                    or bool(self.pm.get_custom_proxies_text(pid).strip())
                )
                if last_ts == 0 and not prof.nodes and has_sources:
                    last_lp = self._last_low_pool_sync_by_profile.get(pid, 0.0)
                    if (now - last_lp) >= LOW_POOL_SYNC_COOLDOWN:
                        return pid, "первичное наполнение"

        return None

    def _record_sync_outcome(self, profile_id: str, success: bool, cancelled: bool = False) -> None:
        if success:
            self._sync_fail_streak_by_profile.pop(profile_id, None)
            self._next_sync_retry_by_profile.pop(profile_id, None)
            return
        if cancelled:
            self._next_sync_retry_by_profile[profile_id] = time.time() + LOW_POOL_SYNC_COOLDOWN
            return
        streak = self._sync_fail_streak_by_profile.get(profile_id, 0) + 1
        self._sync_fail_streak_by_profile[profile_id] = streak
        cooldown = min(SYNC_FAIL_MAX_COOLDOWN, SYNC_FAIL_BASE_COOLDOWN * (2 ** min(streak - 1, 3)))
        self._next_sync_retry_by_profile[profile_id] = time.time() + cooldown

    def _spawn_background_refresh(self, profile_id: str, reason: str) -> None:
        if self._bg_sync_thread is not None and self._bg_sync_thread.is_alive():
            return
        now = time.time()
        self._last_low_pool_sync_by_profile[profile_id] = now
        self._next_sync_retry_by_profile[profile_id] = now + LOW_POOL_SYNC_COOLDOWN

        def _worker() -> None:
            try:
                logger.info("Тихое фоновое обновление профиля %s (%s)...", profile_id, reason)
                defer = self._active_downloads() > 0
                res = self.pm.sync_nodes(
                    profile_id=profile_id,
                    mode="background",
                    defer_live_reload=defer,
                )
                self._record_sync_outcome(
                    profile_id,
                    success=bool(res.get("success")),
                    cancelled=bool(res.get("cancelled")),
                )
                logger.info("Фоновое обновление профиля %s завершено: %s", profile_id, {
                    k: res.get(k) for k in ("success", "skipped", "working", "filtered_out", "elapsed_ms", "error")
                })
                self._notify_status()
                if callable(self.on_after_work):
                    try:
                        self.on_after_work()
                    except Exception:
                        pass
            except Exception as e:
                self._record_sync_outcome(profile_id, success=False)
                logger.debug("Ошибка фонового обновления профиля %s: %s", profile_id, e)

        t = threading.Thread(target=_worker, name=f"ProxyBgRefresh-{profile_id}", daemon=True)
        self._bg_sync_thread = t
        t.start()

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
        """Runs a single gentle health probe against the next node in round-robin order."""
        if not self.pm.enabled or not self.pm.is_running:
            return None
        tag = self._pick_next_probe_tag()
        if not tag:
            return None
        res = self.pm.probe_node_health(tag, max_latency_ms=self.max_latency_ms)
        if res.get("switched_to") or res.get("shared_switched_to") or res.get("evicted"):
            logger.info(
                "Фоновый пинг %s: healthy=%s yt=%s ytm=%s evicted=%s dl_sw=%s sh_sw=%s",
                tag,
                res.get("healthy"),
                res.get("yt"),
                res.get("ytm"),
                res.get("evicted"),
                res.get("switched_to"),
                res.get("shared_switched_to"),
            )
            if res.get("switched_to"):
                self._probes_since_current = CURRENT_NODE_RECHECK_EVERY
            self._notify_status()
        now_mono = time.monotonic()
        if (now_mono - self._last_flush_time) >= HEALTH_FLUSH_INTERVAL:
            self._last_flush_time = now_mono
            if self.pm.flush_health_changes() and callable(self.on_after_work):
                try:
                    self.on_after_work()
                except Exception:
                    pass
        return res

    def _probe_active_shared_watchdog(self, now_mono: float, force_deep: bool = False) -> Optional[dict]:
        """Tier-1 watchdog exclusively for port 10808 (SHARED / YouTube Music) — runs even during downloads."""
        if not (self.pm.enabled and self.pm.is_running and self.pm.shared_port_enabled):
            return None
        sh_prof = self.pm.get_shared_profile()
        sh_node = self.pm.get_current_node(lane=LANE_SHARED)
        if not sh_node:
            return None
        do_deep = force_deep or ((now_mono - self._last_shared_deep_mono) >= ACTIVE_SHARED_DEEP_YTM_SEC)
        if do_deep:
            self._last_shared_deep_mono = now_mono
        res = self.pm.probe_node_health(
            sh_node.tag,
            max_latency_ms=self.max_latency_ms,
            profile_id=sh_prof.id,
            check_deep_ytm=do_deep,
        )
        if res.get("shared_switched_to") or res.get("evicted"):
            logger.info(
                "Watchdog 10808 (%s): healthy=%s ytm_deep=%s switched=%s",
                sh_node.tag,
                res.get("healthy"),
                res.get("ytm_deep_ok"),
                res.get("shared_switched_to"),
            )
            self._notify_status()
        return res

    def start(self) -> None:
        if self.pm.enabled and self.pm.has_any_nodes() and not self.pm.is_running:
            self.pm.start(worker_count=0)
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._last_wall_minus_mono = time.time() - time.monotonic()
        self._thread = threading.Thread(target=self._run_loop, name="ProxySupervisorThread", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        try:
            if self.pm.is_syncing and self.pm.sync_mode == "background":
                self.pm.cancel_sync()
        except Exception:
            pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        try:
            self.pm.flush_health_changes()
        except Exception:
            pass
        if self.pm.is_running:
            self.pm.stop()

    def _step(self) -> float:
        """Executes one supervisor tick (Tier 1 watchdog, sleep/wake check, Tier 3 bg refresh, Tier 2 standby probe)."""
        tick_start = time.monotonic()
        is_user_idle = (time.time() - self.last_user_activity) >= USER_INACTIVITY_THRESHOLD
        if is_user_idle:
            eff_interval = max(
                self.probe_interval,
                IDLE_SHARED_STANDBY_INTERVAL if self.pm.shared_port_enabled else IDLE_STANDBY_PROBE_INTERVAL,
            )
        else:
            eff_interval = self.probe_interval
        wait_sec = eff_interval
        try:
            # 0. Windows Sleep/Hibernate wakeup detection
            cur_offset = time.time() - tick_start
            if abs(cur_offset - self._last_wall_minus_mono) >= SLEEP_WAKE_DRIFT_SEC:
                logger.info("Обнаружен выход системы из сна — ревалидация прокси и IP хоста...")
                self.pm.invalidate_host_cache()
                self._last_shared_check_mono = 0.0
                self._probes_since_current = CURRENT_NODE_RECHECK_EVERY
            self._last_wall_minus_mono = cur_offset

            # 1. Auto-heal crashed/stopped _libbox & apply deferred background reload when downloads finish
            if self.pm.enabled and self.pm.has_any_nodes():
                if not self.pm.is_running:
                    logger.info("Автоподъём _libbox (sing-box был остановлен)...")
                    if self.pm.start(worker_count=0):
                        self._notify_status()
                elif self.pm.has_pending_reload() and self._active_downloads() == 0:
                    logger.info("Применение фонового обновления пула прокси...")
                    if self.pm.apply_pending_reload_if_ready():
                        self._notify_status()

            # 2. Tier 1: Dedicated Watchdog for port 10808 (runs even while downloading!)
            if (
                self.pm.enabled
                and self.pm.is_running
                and self.pm.shared_port_enabled
                and (tick_start - self._last_shared_check_mono) >= ACTIVE_SHARED_RECHECK_SEC
            ):
                self._last_shared_check_mono = tick_start
                sh_res = self._probe_active_shared_watchdog(tick_start)
                if sh_res and sh_res.get("offline_suspected"):
                    wait_sec = HEALTH_OFFLINE_BACKOFF

            # 3. Tier 3: Continuous zero-load background profile refresh (isolated worker, non-blocking)
            if (tick_start - self._last_sync_check_time) >= SYNC_CHECK_INTERVAL:
                self._last_sync_check_time = tick_start
                due = self._find_profile_due_for_refresh()
                if due is not None:
                    pid, reason = due
                    self._spawn_background_refresh(pid, reason)

            # 4. Tier 2: Gentle standby pool round-robin health check (paused only while downloading)
            if (
                self.pm.enabled
                and self.pm.is_running
                and self._active_downloads() == 0
            ):
                probe_res = self.probe_once()
                if probe_res and probe_res.get("offline_suspected"):
                    wait_sec = HEALTH_OFFLINE_BACKOFF
                else:
                    elapsed = time.monotonic() - tick_start
                    wait_sec = max(0.5, eff_interval - elapsed)
            else:
                wait_sec = 5.0
        except Exception as e:
            logger.debug("Ошибка цикла ProxySupervisor: %s", e)
            wait_sec = 3.0
        return wait_sec

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            wait_sec = self._step()
            self._stop_event.wait(wait_sec)
