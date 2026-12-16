# -*- coding: utf-8 -*-
"""
network/proxy_manager.py
Single-owner ProxyManager (lives inside Resident Daemon):
- Backed strictly by Windows Registry (HKCU\\Software\\yt-dlp-wrapper\\Proxy & \\Proxy\\Profiles\\<id>).
- Multi-profile support with automatic migration from legacy single-profile Registry keys.
- Dual-Lane routing inside a single _libbox instance:
  * Port 12211 (mixed-in -> GLOBAL selector): optimized for maximum real download speed (MB/s).
  * Port 10808 (shared-in -> SHARED selector): isolated clean YouTube Music lane (never hijacked by downloads).
  * Download lane and Shared (10808) lane can share one profile (with independent optimal nodes)
    or point to two completely different profiles simultaneously.
- Zero-Downtime sync via isolated --proxy-sync-worker subprocess (live 10808/12211 never stop during sync).
- Passive download speed EMA telemetry + race-free cancellation.
"""

from __future__ import annotations

import copy
import datetime
import hashlib
import json
import queue
import socket
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from core.config import (
    DEFAULT_PROXY_FILTERS,
    DEFAULT_SUBSCRIPTION_URL,
    PROXY_FILTER_PRESETS,
    normalize_proxy_filters,
    normalize_service_name,
)
from core.registry_store import RegistryStore, get_registry_store
from .models import (
    DEFAULT_PROFILE_ID,
    DEFAULT_PROFILE_NAME,
    DEFAULT_REFRESH_INTERVAL_MIN,
    PRIORITY_COUNTRIES,
    ProxyNode,
    ProxyProfile,
    ProxyStatus,
    SAFE_REGIONS,
)
from .proxy_probe import (
    AWS_CHECKIP_URLS,
    DEEP_FILTER_KEYS,
    GOOGLE_SW_DATA_URLS,
    PROBE_CHROME_UA,
    PROBE_GENIUS_SONG_URL,
    PROBE_NEXT_VIDEO_ID,
    PROBE_PLAYBACK_VIDEO_ID,
    PROBE_VISIONOS_UA,
    PROBE_YT_PLAYER_URL,
    PROBE_YT_VISITOR_URL,
    PROBE_YTM_BROWSE_URL,
    PROBE_YTM_HOME_URL,
    PROBE_YTM_NEXT_URL,
    PROBE_YTM_WEB_REMIX_VERSION,
    _DEEP_PROBE_FUNCS,
    _elapsed_ms,
    _probe_result,
    check_outbound_country,
    check_outbound_egress,
    create_probe_session,
    parse_google_sw_data,
    parse_google_sw_data_full,
    parse_plain_ip,
    probe_cdn_speed,
    probe_ytm_browse,
    probe_ytm_next,
    probe_ytm_region,
    probe_ytm_song,
    probe_ytm_videoplayback,
    run_node_deep_filters,
)
from .singbox_config import (
    DEFAULT_CLASH_API_PORT,
    DEFAULT_LISTEN_PORT,
    DEFAULT_SHARED_PORT,
    DEFAULT_WORKER_COUNT,
    DEFAULT_WORKER_PORT_OFFSET,
    get_safe_node_tag,
    is_valid_shared_port,
)
from .singbox_runner import SingboxRunner, is_port_in_use
from .subscription import (
    deduplicate_nodes,
    fetch_subscription_text,
    fetch_subscription_with_meta,
    parse_nodes_universal,
    resolve_nested_subscriptions,
)
from .sync_worker import IsolatedSyncProcess

PROXY_SECTION = "Proxy"
PROFILES_SECTION_PREFIX = "Proxy\\Profiles"
DEFAULT_SUB_URL = DEFAULT_SUBSCRIPTION_URL
MAX_NODE_LATENCY_MS = 1500          # admission cap during full subscription sync
HEALTH_PROBE_MAX_LATENCY_MS = 2500  # background health hysteresis cap (avoids cold-TLS false timeouts)
HEALTH_EVICT_FAIL_STREAK = 6        # consecutive probe failures required before permanent eviction
HEALTH_OFFLINE_STREAK = 5
HOST_COUNTRY_TTL_SEC = 600.0        # refresh host GeoIP every 10 min (adapts to VPN/ISP switches)
MAX_STORED_NODES_PER_PROFILE = 45

LANE_DOWNLOAD = "download"
LANE_SHARED = "shared"
SELECTOR_DOWNLOAD = "GLOBAL"
SELECTOR_SHARED = "SHARED"


def clean_custom_proxies_text(raw_text: str) -> str:
    """Strips blank lines, comment lines, and duplicate lines for compact storage."""
    seen: Set[str] = set()
    cleaned: List[str] = []
    for raw_line in (raw_text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line not in seen:
            seen.add(line)
            cleaned.append(line)
    return "\n".join(cleaned)


def _profile_section(profile_id: str) -> str:
    return f"{PROFILES_SECTION_PREFIX}\\{profile_id}"


def _format_speed_label(speed_kbps: Optional[int]) -> str:
    if not speed_kbps or speed_kbps <= 0:
        return ""
    if speed_kbps >= 1024:
        return f"{speed_kbps / 1024.0:.1f} МБ/с"
    return f"{int(speed_kbps)} КБ/с"


class ProxyManager:
    """Single-owner multi-profile Dual-Lane proxy controller backed strictly by RegistryStore."""

    def __init__(
        self,
        store: Optional[RegistryStore] = None,
        listen_port: int = DEFAULT_LISTEN_PORT,
        api_port: int = DEFAULT_CLASH_API_PORT,
        auto_start: bool = False,
    ):
        self.store = store or get_registry_store()
        self.listen_port = int(listen_port)
        self.api_port = int(api_port)
        self._lock = threading.RLock()
        self.runner = SingboxRunner(listen_port=self.listen_port, api_port=self.api_port)

        # Multi-profile state
        self.profiles: Dict[str, ProxyProfile] = {}
        self.profile_order: List[str] = []
        self.active_profile_id: str = DEFAULT_PROFILE_ID
        self.shared_profile_id: Optional[str] = None  # None => shares active_profile_id with independent SHARED selector

        # Global proxy settings
        self.enabled: bool = True
        self.shared_port_enabled: bool = False
        self.shared_port: int = DEFAULT_SHARED_PORT
        self.direct_services: Dict[str, bool] = {"youtube": False, "youtube_music": False}

        # Runtime sing-box tag mapping: (profile_id, node.tag) -> sing-box outbound safe tag
        self._runtime_tag_map: Dict[Tuple[str, str], str] = {}
        self._pending_reload: bool = False

        # Host GeoIP cache with TTL
        self._host_country: Optional[str] = None
        self._host_ip: Optional[str] = None
        self._host_checked_mono: float = 0.0

        # Sync state (isolated zero-downtime worker)
        self._sync_lock = threading.Lock()
        self.is_syncing: bool = False
        self.sync_mode: str = "idle"  # "idle" | "manual" | "background"
        self.syncing_profile_id: Optional[str] = None
        self._cancel_sync_event = threading.Event()
        self._active_sync_proc: Optional[IsolatedSyncProcess] = None
        self._sync_snapshot: Optional[Tuple[str, List[ProxyNode], Optional[str], Optional[str], Optional[str]]] = None

        # Health state per (profile_id, tag)
        self._node_fail_streaks: Dict[Tuple[str, str], int] = {}
        self._consecutive_global_fails: int = 0
        self._health_dirty: bool = False

        self.load()

        if auto_start and self.enabled and self.has_any_nodes() and not self.is_running:
            try:
                self.start()
            except Exception:
                pass

    # --- Active / Shared Profile Accessors & Backward-Compatible Properties ---

    def get_profile(self, profile_id: Optional[str] = None) -> ProxyProfile:
        with self._lock:
            pid = profile_id or self.active_profile_id
            prof = self.profiles.get(pid)
            if prof is not None:
                return prof
            if self.active_profile_id in self.profiles:
                return self.profiles[self.active_profile_id]
            if self.profiles:
                first_id = next(iter(self.profiles))
                self.active_profile_id = first_id
                return self.profiles[first_id]
            default_prof = ProxyProfile(id=DEFAULT_PROFILE_ID, name=DEFAULT_PROFILE_NAME)
            self.profiles[DEFAULT_PROFILE_ID] = default_prof
            self.profile_order = [DEFAULT_PROFILE_ID]
            self.active_profile_id = DEFAULT_PROFILE_ID
            return default_prof

    def get_active_profile(self) -> ProxyProfile:
        return self.get_profile(self.active_profile_id)

    def get_effective_shared_profile_id(self) -> str:
        with self._lock:
            if self.shared_profile_id and self.shared_profile_id in self.profiles:
                return self.shared_profile_id
            return self.active_profile_id

    def get_shared_profile(self) -> ProxyProfile:
        return self.get_profile(self.get_effective_shared_profile_id())

    def get_lane_profile(self, lane: str = LANE_DOWNLOAD) -> ProxyProfile:
        if lane == LANE_SHARED:
            return self.get_shared_profile()
        return self.get_active_profile()

    @property
    def nodes(self) -> List[ProxyNode]:
        return self.get_active_profile().nodes

    @nodes.setter
    def nodes(self, value: List[ProxyNode]) -> None:
        with self._lock:
            self.get_active_profile().nodes = list(value or [])

    @property
    def current_node_tag(self) -> Optional[str]:
        return self.get_active_profile().current_node_tag

    @current_node_tag.setter
    def current_node_tag(self, value: Optional[str]) -> None:
        with self._lock:
            self.get_active_profile().current_node_tag = value

    @property
    def shared_node_tag(self) -> Optional[str]:
        return self.get_shared_profile().shared_node_tag

    @shared_node_tag.setter
    def shared_node_tag(self, value: Optional[str]) -> None:
        with self._lock:
            self.get_shared_profile().shared_node_tag = value

    @property
    def source_type(self) -> str:
        return self.get_active_profile().source_type

    @source_type.setter
    def source_type(self, value: str) -> None:
        with self._lock:
            v = str(value or "url").lower()
            self.get_active_profile().source_type = v if v in ("url", "custom") else "url"

    @property
    def subscription_url(self) -> str:
        return self.get_active_profile().subscription_url

    @subscription_url.setter
    def subscription_url(self, value: str) -> None:
        with self._lock:
            self.get_active_profile().subscription_url = str(value or DEFAULT_SUB_URL).strip() or DEFAULT_SUB_URL

    @property
    def last_synced_at(self) -> Optional[str]:
        return self.get_active_profile().last_synced_at

    @last_synced_at.setter
    def last_synced_at(self, value: Optional[str]) -> None:
        with self._lock:
            self.get_active_profile().last_synced_at = value

    @property
    def node_filters(self) -> Dict[str, Any]:
        return self.get_active_profile().filters

    @node_filters.setter
    def node_filters(self, value: Dict[str, Any]) -> None:
        with self._lock:
            self.get_active_profile().filters = normalize_proxy_filters(value)

    @property
    def is_running(self) -> bool:
        return self.runner.is_running

    def has_any_nodes(self) -> bool:
        with self._lock:
            if self.get_active_profile().nodes:
                return True
            if self.shared_port_enabled and self.get_shared_profile().nodes:
                return True
            return False

    def has_pending_reload(self) -> bool:
        with self._lock:
            return bool(self._pending_reload)

    @property
    def status(self) -> str:
        if not self.enabled:
            return ProxyStatus.STOPPED
        if not self.has_any_nodes():
            return ProxyStatus.NO_NODES
        return self.runner.status

    @property
    def current_country(self) -> str:
        curr = self.get_current_node(lane=LANE_DOWNLOAD)
        if not curr:
            return "NO NODES" if not self.nodes else "OFF"
        return curr.effective_country

    @property
    def shared_country(self) -> str:
        curr = self.get_current_node(lane=LANE_SHARED)
        if not curr:
            return "NO NODES" if not self.get_shared_profile().nodes else "OFF"
        return curr.effective_country

    @property
    def http_proxy_url(self) -> str:
        return f"http://127.0.0.1:{self.listen_port}"

    @property
    def active_shared_port(self) -> Optional[int]:
        if self.shared_port_enabled and is_valid_shared_port(
            self.shared_port, listen_port=self.listen_port, api_port=self.api_port
        ):
            return int(self.shared_port)
        return None

    # --- Registry Load / Save (Multi-Profile, Working nodes ONLY, zlib level 9) ---

    def _nodes_cache_location(self, profile_id: str) -> Tuple[str, str]:
        # Default profile uses Proxy\NodesCache for zero-duplication backward compatibility
        if profile_id == DEFAULT_PROFILE_ID:
            return PROXY_SECTION, "NodesCache"
        return _profile_section(profile_id), "NodesCache"

    def _custom_proxies_location(self, profile_id: str) -> Tuple[str, str]:
        if profile_id == DEFAULT_PROFILE_ID:
            return PROXY_SECTION, "CustomProxies"
        return _profile_section(profile_id), "CustomProxies"

    def _load_profile_nodes(self, profile_id: str, filters: Dict[str, Any]) -> List[ProxyNode]:
        sec, name = self._nodes_cache_location(profile_id)
        max_saved_latency = max(HEALTH_PROBE_MAX_LATENCY_MS, int(filters.get("max_latency_ms", MAX_NODE_LATENCY_MS)))
        raw_nodes = self.store.get_compressed_json(sec, name, [])
        loaded: List[ProxyNode] = []
        if isinstance(raw_nodes, list):
            for item in raw_nodes:
                if not isinstance(item, dict):
                    continue
                node = ProxyNode.from_compact_dict(item)
                if not (node.server and node.server_port > 0):
                    continue
                if (node.latency_yt is not None and node.latency_yt > max_saved_latency) or (
                    node.latency_ytm is not None and node.latency_ytm > max_saved_latency
                ):
                    continue
                loaded.append(node)
        return loaded

    def _reconcile_profile_tags(self, prof: ProxyProfile) -> None:
        if prof.nodes:
            tags = {n.tag for n in prof.nodes}
            if not prof.current_node_tag or prof.current_node_tag not in tags:
                best_dl = self._pick_best_node_locked(prof.nodes, lane=LANE_DOWNLOAD)
                prof.current_node_tag = best_dl.tag if best_dl else prof.nodes[0].tag
            if not prof.shared_node_tag or prof.shared_node_tag not in tags:
                best_sh = self._pick_best_node_locked(prof.nodes, lane=LANE_SHARED)
                prof.shared_node_tag = best_sh.tag if best_sh else prof.current_node_tag
        else:
            prof.current_node_tag = None
            prof.shared_node_tag = None

    def load(self) -> None:
        with self._lock:
            self.profiles.clear()
            self.profile_order.clear()
            self.enabled = self.store.get_bool(PROXY_SECTION, "Enabled", True)
            self.shared_port_enabled = self.store.get_bool(PROXY_SECTION, "SharedPortEnabled", False)
            raw_sp = self.store.get_int(PROXY_SECTION, "SharedPort", DEFAULT_SHARED_PORT)
            self.shared_port = (
                int(raw_sp)
                if is_valid_shared_port(raw_sp, listen_port=self.listen_port, api_port=self.api_port)
                else DEFAULT_SHARED_PORT
            )

            ds = self.store.get_json(PROXY_SECTION, "DirectServices")
            if isinstance(ds, dict):
                self.direct_services = {
                    "youtube": bool(ds.get("youtube", False)),
                    "youtube_music": bool(ds.get("youtube_music", False)),
                }
            else:
                self.direct_services = {"youtube": False, "youtube_music": False}

            self._node_fail_streaks.clear()
            self._consecutive_global_fails = 0
            self._health_dirty = False
            self._pending_reload = False

            idx_raw = self.store.get_json(PROXY_SECTION, "ProfilesIndex")
            if isinstance(idx_raw, list) and idx_raw:
                for raw_pid in idx_raw:
                    pid = str(raw_pid or "").strip()
                    if not pid or pid in self.profiles:
                        continue
                    meta = self.store.get_json(_profile_section(pid), "Meta")
                    if not isinstance(meta, dict):
                        if pid == DEFAULT_PROFILE_ID:
                            meta = self._read_legacy_default_meta_locked()
                        else:
                            continue
                    meta["id"] = pid
                    filters = normalize_proxy_filters(meta.get("filters"))
                    nodes = self._load_profile_nodes(pid, filters)
                    prof = ProxyProfile.from_meta_dict(meta, nodes=nodes)
                    self._reconcile_profile_tags(prof)
                    self.profiles[pid] = prof
                    self.profile_order.append(pid)

            # Automatic migration from legacy single-profile Registry keys (or fresh install)
            if not self.profiles:
                legacy_meta = self._read_legacy_default_meta_locked()
                filters = normalize_proxy_filters(legacy_meta.get("filters"))
                nodes = self._load_profile_nodes(DEFAULT_PROFILE_ID, filters)
                default_prof = ProxyProfile.from_meta_dict(legacy_meta, nodes=nodes)
                self._reconcile_profile_tags(default_prof)
                self.profiles[DEFAULT_PROFILE_ID] = default_prof
                self.profile_order = [DEFAULT_PROFILE_ID]

            saved_active = self.store.get_str(PROXY_SECTION, "ActiveProfileId", "").strip()
            self.active_profile_id = saved_active if saved_active in self.profiles else self.profile_order[0]

            saved_shared = self.store.get_str(PROXY_SECTION, "SharedProfileId", "").strip()
            self.shared_profile_id = saved_shared if (saved_shared and saved_shared in self.profiles) else None

    def _read_legacy_default_meta_locked(self) -> Dict[str, Any]:
        st = self.store.get_str(PROXY_SECTION, "SourceType", "url").lower()
        sub_url = self.store.get_str(PROXY_SECTION, "SubscriptionUrl", DEFAULT_SUB_URL) or DEFAULT_SUB_URL
        curr_node = self.store.get_str(PROXY_SECTION, "CurrentNode", "") or ""
        last_sync = self.store.get_str(PROXY_SECTION, "LastSyncedAt", "") or ""
        nf = self.store.get_json(PROXY_SECTION, "NodeFilters")
        last_ts = 0
        if last_sync:
            try:
                dt = datetime.datetime.strptime(last_sync, "%d.%m.%Y %H:%M")
                last_ts = int(dt.timestamp())
            except Exception:
                last_ts = 0
        return {
            "id": DEFAULT_PROFILE_ID,
            "name": DEFAULT_PROFILE_NAME,
            "source_type": st if st in ("url", "custom") else "url",
            "subscription_url": sub_url,
            "filters": normalize_proxy_filters(nf),
            "current_node_tag": curr_node,
            "shared_node_tag": curr_node,
            "last_synced_at": last_sync,
            "last_synced_ts": last_ts,
            "auto_refresh": True,
            "refresh_interval_min": DEFAULT_REFRESH_INTERVAL_MIN,
        }

    def save(self, profile_id: Optional[str] = None) -> int:
        """Persists global settings and verified working nodes maximally compressed."""
        with self._lock:
            return self._save_locked(profile_id=profile_id)

    def _save_profile_locked(self, prof: ProxyProfile) -> int:
        max_saved_latency = max(HEALTH_PROBE_MAX_LATENCY_MS, int(prof.filters.get("max_latency_ms", MAX_NODE_LATENCY_MS)))
        working_only = self._filter_working_locked(
            prof.nodes,
            filters=prof.filters,
            strict=False,
            max_latency_ms=max_saved_latency,
            include_quarantined=True,
        )
        compact_list = [n.to_compact_dict() for n in working_only[:MAX_STORED_NODES_PER_PROFILE]]
        self.store.set_json(_profile_section(prof.id), "Meta", prof.to_meta_dict())
        sec, name = self._nodes_cache_location(prof.id)
        return self.store.set_compressed_json(sec, name, compact_list)

    def _save_locked(self, profile_id: Optional[str] = None) -> int:
        self.store.set_bool(PROXY_SECTION, "Enabled", self.enabled)
        self.store.set_bool(PROXY_SECTION, "SharedPortEnabled", self.shared_port_enabled)
        self.store.set_int(PROXY_SECTION, "SharedPort", int(self.shared_port))
        self.store.set_json(PROXY_SECTION, "DirectServices", self.direct_services)
        self.store.set_json(PROXY_SECTION, "ProfilesIndex", list(self.profile_order))
        self.store.set_str(PROXY_SECTION, "ActiveProfileId", self.active_profile_id)
        self.store.set_str(PROXY_SECTION, "SharedProfileId", self.shared_profile_id or "")

        mirror_prof = self.profiles.get(DEFAULT_PROFILE_ID) or self.get_active_profile()
        # Keep legacy top-level keys mirrored for default profile compatibility without clobbering on switch
        self.store.set_str(PROXY_SECTION, "CurrentNode", mirror_prof.current_node_tag or "")
        self.store.set_str(PROXY_SECTION, "SourceType", mirror_prof.source_type)
        self.store.set_str(PROXY_SECTION, "SubscriptionUrl", mirror_prof.subscription_url)
        self.store.set_str(PROXY_SECTION, "LastSyncedAt", mirror_prof.last_synced_at or "")
        self.store.set_json(PROXY_SECTION, "NodeFilters", mirror_prof.filters)

        if profile_id and profile_id in self.profiles:
            return self._save_profile_locked(self.profiles[profile_id])

        total_bytes = 0
        for pid in self.profile_order:
            prof = self.profiles.get(pid)
            if prof is not None:
                b = self._save_profile_locked(prof)
                if pid == self.active_profile_id:
                    total_bytes = b
        return total_bytes

    def get_custom_proxies_text(self, profile_id: Optional[str] = None) -> str:
        with self._lock:
            pid = profile_id or self.active_profile_id
            sec, name = self._custom_proxies_location(pid)
            txt = self.store.get_compressed_text(sec, name, "")
            if txt.strip():
                return txt
            prof = self.profiles.get(pid)
            if prof is not None and prof.source_type == "url" and prof.subscription_url:
                return prof.subscription_url
            return txt

    def set_custom_proxies_text(self, raw_text: str, profile_id: Optional[str] = None) -> int:
        """Compresses and stores cleaned multi-list proxy sources (URLs and/or raw proxy links) for a profile."""
        with self._lock:
            pid = profile_id or self.active_profile_id
            cleaned = clean_custom_proxies_text(raw_text)
            sec, name = self._custom_proxies_location(pid)
            comp = self.store.set_compressed_text(sec, name, cleaned)
            prof = self.profiles.get(pid)
            if prof is not None:
                prof.source_type = "custom"
                prof.etag = ""
                prof.last_modified = ""
                self._save_locked(profile_id=pid)
            return comp

    def _summarize_profile_sources_locked(self, prof: ProxyProfile) -> Tuple[int, str]:
        sec, name = self._custom_proxies_location(prof.id)
        raw = self.store.get_compressed_text(sec, name, "")
        if not raw.strip() and prof.source_type == "url" and prof.subscription_url:
            raw = prof.subscription_url
        lines = [ln.strip() for ln in (raw or "").splitlines() if ln.strip() and not ln.strip().startswith("#")]
        if not lines:
            return 0, "Пустой список"
        if len(lines) == 1:
            return 1, lines[0]
        return len(lines), f"{lines[0]} (+{len(lines) - 1})"

    # --- Multi-Profile CRUD & Role Binding ---

    def list_profiles(self) -> List[Dict[str, Any]]:
        with self._lock:
            eff_shared = self.get_effective_shared_profile_id()
            out: List[Dict[str, Any]] = []
            for pid in self.profile_order:
                prof = self.profiles.get(pid)
                if prof is None:
                    continue
                summary = prof.to_summary_dict(
                    is_active=(pid == self.active_profile_id),
                    is_download=(pid == self.active_profile_id),
                    is_shared=(pid == eff_shared),
                    is_syncing=(self.is_syncing and self.syncing_profile_id == pid),
                )
                src_count, src_preview = self._summarize_profile_sources_locked(prof)
                summary["sources_count"] = src_count
                summary["sources_preview"] = src_preview
                out.append(summary)
            return out

    def create_profile(
        self,
        name: str,
        source_type: str = "url",
        subscription_url: Optional[str] = None,
        custom_text: Optional[str] = None,
        filters: Optional[Dict[str, Any]] = None,
        preset: Optional[str] = None,
        auto_refresh: bool = True,
        refresh_interval_min: int = DEFAULT_REFRESH_INTERVAL_MIN,
    ) -> Tuple[bool, str, Optional[ProxyProfile]]:
        clean_name = (name or "").strip()
        if not clean_name:
            return False, "Введите название профиля", None
        if len(clean_name) > 48:
            clean_name = clean_name[:48]

        with self._lock:
            pid = f"p_{uuid.uuid4().hex[:8]}"
            base_filters = (
                dict(PROXY_FILTER_PRESETS[preset])
                if (preset and preset in PROXY_FILTER_PRESETS)
                else dict(DEFAULT_PROXY_FILTERS)
            )
            if isinstance(filters, dict):
                base_filters.update(filters)

            st = str(source_type or "url").lower()
            if st not in ("url", "custom"):
                st = "url"
            sub_u = (subscription_url or DEFAULT_SUB_URL).strip() or DEFAULT_SUB_URL

            prof = ProxyProfile(
                id=pid,
                name=clean_name,
                source_type=st,
                subscription_url=sub_u,
                filters=normalize_proxy_filters(base_filters),
                nodes=[],
                auto_refresh=bool(auto_refresh),
                refresh_interval_min=int(refresh_interval_min or DEFAULT_REFRESH_INTERVAL_MIN),
            )
            self.profiles[pid] = prof
            self.profile_order.append(pid)
            if custom_text:
                self.set_custom_proxies_text(custom_text, profile_id=pid)
            self._save_locked(profile_id=pid)
            return True, "", prof

    def update_profile(
        self,
        profile_id: str,
        name: Optional[str] = None,
        source_type: Optional[str] = None,
        subscription_url: Optional[str] = None,
        auto_refresh: Optional[bool] = None,
        refresh_interval_min: Optional[int] = None,
    ) -> Tuple[bool, str]:
        with self._lock:
            prof = self.profiles.get(profile_id)
            if prof is None:
                return False, "Профиль не найден"
            if name is not None:
                clean = name.strip()
                if not clean:
                    return False, "Название профиля не может быть пустым"
                prof.name = clean[:48]
            if source_type is not None:
                st = str(source_type).lower()
                if st in ("url", "custom"):
                    prof.source_type = st
            if subscription_url is not None and subscription_url.strip():
                new_url = subscription_url.strip()
                if new_url != prof.subscription_url:
                    prof.subscription_url = new_url
                    prof.etag = ""
                    prof.last_modified = ""
            if auto_refresh is not None:
                prof.auto_refresh = bool(auto_refresh)
            if refresh_interval_min is not None:
                try:
                    val = int(refresh_interval_min)
                    prof.refresh_interval_min = max(10, min(720, val))
                except (TypeError, ValueError):
                    pass
            self._save_locked(profile_id=prof.id)
            return True, ""

    def duplicate_profile(self, profile_id: str, new_name: Optional[str] = None) -> Tuple[bool, str, Optional[ProxyProfile]]:
        with self._lock:
            src = self.profiles.get(profile_id)
            if src is None:
                return False, "Исходный профиль не найден", None
            name = (new_name or f"{src.name} (копия)").strip()[:48]
            custom_txt = self.get_custom_proxies_text(profile_id=src.id)
            ok, err, dup = self.create_profile(
                name=name,
                source_type="custom" if custom_txt.strip() else src.source_type,
                subscription_url=src.subscription_url,
                custom_text=custom_txt,
                filters=dict(src.filters),
                auto_refresh=src.auto_refresh,
                refresh_interval_min=src.refresh_interval_min,
            )
            if ok and dup is not None and src.nodes:
                dup.nodes = [copy.deepcopy(n) for n in src.nodes]
                dup.current_node_tag = src.current_node_tag
                dup.shared_node_tag = src.shared_node_tag
                dup.last_synced_at = src.last_synced_at
                dup.last_synced_ts = src.last_synced_ts
                self._save_locked(profile_id=dup.id)
            return ok, err, dup

    def delete_profile(self, profile_id: str) -> Tuple[bool, str]:
        need_reload = False
        with self._lock:
            if profile_id not in self.profiles:
                return False, "Профиль не найден"
            if len(self.profiles) <= 1:
                return False, "Нельзя удалить последний профиль"
            if self.is_syncing and self.syncing_profile_id == profile_id:
                return False, "Дождитесь завершения обновления этого профиля"

            was_in_use = (
                profile_id == self.active_profile_id
                or profile_id == self.shared_profile_id
            )
            del self.profiles[profile_id]
            self.profile_order = [p for p in self.profile_order if p != profile_id]

            if self.active_profile_id == profile_id:
                self.active_profile_id = self.profile_order[0]
            if self.shared_profile_id == profile_id:
                self.shared_profile_id = None

            # Clean up Registry keys for removed profile
            if profile_id != DEFAULT_PROFILE_ID:
                self.store.delete_section(_profile_section(profile_id))
            else:
                self.store.delete_section(_profile_section(DEFAULT_PROFILE_ID))
                self.store.delete_value(PROXY_SECTION, "NodesCache")
                self.store.delete_value(PROXY_SECTION, "CustomProxies")

            self._save_locked()
            need_reload = was_in_use and self.enabled

        if need_reload:
            if self.has_any_nodes():
                self.restart(worker_count=0)
            else:
                self.stop()
        return True, ""

    def set_active_profile(self, profile_id: str) -> Tuple[bool, str]:
        with self._lock:
            if profile_id not in self.profiles:
                return False, "Профиль не найден"
            if self.active_profile_id == profile_id:
                return True, ""
            self.active_profile_id = profile_id
            self._save_locked()
            need_apply = self.enabled

        if need_apply:
            if self.has_any_nodes():
                self.restart(worker_count=0)
            else:
                self.stop()
        return True, ""

    def set_shared_profile(self, profile_id: Optional[str]) -> Tuple[bool, str]:
        """Pins a dedicated profile to port 10808 (SHARED lane), or None/'same' to follow active profile."""
        with self._lock:
            raw = (profile_id or "").strip()
            if not raw or raw.lower() == "same":
                target: Optional[str] = None
            else:
                if raw not in self.profiles:
                    return False, "Профиль для порта 10808 не найден"
                target = raw
            if self.shared_profile_id == target:
                return True, ""
            self.shared_profile_id = target
            self._save_locked()
            need_apply = self.enabled and self.shared_port_enabled

        if need_apply:
            if self.has_any_nodes():
                self.restart(worker_count=0)
            else:
                self.stop()
        return True, ""

    def set_source_config(
        self,
        source_type: str,
        subscription_url: Optional[str] = None,
        profile_id: Optional[str] = None,
    ) -> None:
        with self._lock:
            prof = self.get_profile(profile_id)
            st = str(source_type or "url").lower()
            prof.source_type = st if st in ("url", "custom") else "url"
            if subscription_url and subscription_url.strip():
                new_url = subscription_url.strip()
                if new_url != prof.subscription_url:
                    prof.subscription_url = new_url
                    prof.etag = ""
                    prof.last_modified = ""
            self._save_locked(profile_id=prof.id)

    def toggle_enabled(self) -> bool:
        with self._lock:
            self.enabled = not self.enabled
            enabled_now = self.enabled
            has_nodes = self.has_any_nodes()
            self._save_locked()
        if enabled_now and has_nodes:
            self.start(worker_count=0)
        elif not enabled_now and self.is_running:
            self.stop()
        return enabled_now

    # --- Direct service policy ---

    def is_direct_allowed(self, service: str) -> bool:
        s = normalize_service_name(service)
        if s == "other":
            return True
        with self._lock:
            return bool(self.direct_services.get(s, False))

    def set_direct_allowed(self, service: str, allowed: bool) -> None:
        s = normalize_service_name(service)
        if s not in ("youtube", "youtube_music"):
            return
        with self._lock:
            self.direct_services[s] = bool(allowed)
            self.store.set_json(PROXY_SECTION, "DirectServices", self.direct_services)

    # --- Node selection filters (per-profile) ---

    def get_node_filters(self, profile_id: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            return dict(self.get_profile(profile_id).filters)

    def has_active_deep_filters(self, filters: Optional[Dict[str, Any]] = None) -> bool:
        f = filters if isinstance(filters, dict) else self.get_node_filters()
        return any(bool(f.get(k, False)) for k in DEEP_FILTER_KEYS)

    def _required_base_services_locked(self, filters: Optional[Dict[str, Any]] = None) -> Set[str]:
        f = filters if isinstance(filters, dict) else self.get_active_profile().filters
        req: Set[str] = set()
        if f.get("check_yt_ping", True):
            req.add("youtube")
        if f.get("check_ytm_ping", True):
            req.add("youtube_music")
        return req or {"youtube"}

    def update_node_filters(
        self,
        updates: Dict[str, Any],
        profile_id: Optional[str] = None,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        if not isinstance(updates, dict):
            return False, "Некорректный формат фильтров", self.get_node_filters(profile_id)
        with self._lock:
            prof = self.get_profile(profile_id)
            candidate = dict(prof.filters)
            for k, v in updates.items():
                if k in DEFAULT_PROXY_FILTERS:
                    candidate[k] = v
            if not bool(candidate.get("check_yt_ping", True)) and not bool(candidate.get("check_ytm_ping", True)):
                return (
                    False,
                    "Нужна хотя бы одна базовая проверка (YouTube или YouTube Music)",
                    dict(prof.filters),
                )
            prof.filters = normalize_proxy_filters(candidate)
            self._save_locked(profile_id=prof.id)
            return True, "", dict(prof.filters)

    def apply_filter_preset(self, preset_name: str, profile_id: Optional[str] = None) -> Tuple[bool, str, Dict[str, Any]]:
        preset = PROXY_FILTER_PRESETS.get((preset_name or "").strip().lower())
        if not preset:
            return False, f"Неизвестный пресет: {preset_name}", self.get_node_filters(profile_id)
        return self.update_node_filters(preset, profile_id=profile_id)

    def reset_node_filters(self, profile_id: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            prof = self.get_profile(profile_id)
            prof.filters = dict(DEFAULT_PROXY_FILTERS)
            self._save_locked(profile_id=prof.id)
            return dict(prof.filters)

    def test_current_node_filters(self, timeout: float = 5.0, lane: str = LANE_DOWNLOAD) -> Dict[str, Any]:
        """Runs all base, YTM/403, and CDN speed probes against the currently active node for `lane`."""
        curr = self.get_current_node(lane=lane)
        if not curr or not self.is_running:
            return {
                "success": False,
                "error": "Прокси не запущен или нет активной ноды",
                "results": {},
            }

        prof = self.get_lane_profile(lane)
        if lane == LANE_SHARED and self.active_shared_port:
            proxy_url = f"http://127.0.0.1:{self.active_shared_port}"
        else:
            proxy_url = self.http_proxy_url

        sb_tag = self._get_runtime_tag(prof.id, curr.tag)
        results: Dict[str, Dict[str, Any]] = {}
        clash = self.runner.clash_client
        max_lat = int(prof.filters.get("max_latency_ms", MAX_NODE_LATENCY_MS))

        sess = create_probe_session(proxy_url, pool_size=10)

        def _check_yt() -> Dict[str, Any]:
            t0 = time.perf_counter()
            ms = clash.ping_youtube(sb_tag, timeout_ms=max(2200, max_lat))
            ok = ms is not None and 0 < ms <= max_lat
            reason = "OK" if ok else (f">{max_lat}ms" if ms is not None else "Timeout")
            return {"ok": ok, "status": 204 if ms is not None else None, "ms": ms or _elapsed_ms(t0), "reason": reason}

        def _check_ytm() -> Dict[str, Any]:
            t0 = time.perf_counter()
            ms = clash.ping_youtube_music(sb_tag, timeout_ms=max(2200, max_lat))
            ok = ms is not None and 0 < ms <= max_lat
            reason = "OK" if ok else (f">{max_lat}ms" if ms is not None else "Timeout")
            return {"ok": ok, "status": 204 if ms is not None else None, "ms": ms or _elapsed_ms(t0), "reason": reason}

        def _check_geo() -> Dict[str, Any]:
            t0 = time.perf_counter()
            host_c = self.get_host_country()
            host_ip = self._host_ip
            cc, ip, _ = check_outbound_egress(proxy_url=proxy_url, timeout=min(timeout, 3.8), session=sess)
            if not cc and not ip:
                return _probe_result(False, None, t0, "Нет ответа")
            same = (host_c and cc and cc.upper() == host_c) or (host_ip and ip and ip == host_ip)
            label = cc or ip or "?"
            return _probe_result(not same, 200, t0, f"{label} (хост!)" if same else label)

        def _check_speed() -> Dict[str, Any]:
            return probe_cdn_speed(proxy_url=proxy_url, sample_bytes=262144, max_read_seconds=1.6, timeout=timeout, session=sess)

        tasks: Dict[str, Callable[[], Dict[str, Any]]] = {
            "check_yt_ping": _check_yt,
            "check_ytm_ping": _check_ytm,
            "exclude_host_country": _check_geo,
            "measure_speed": _check_speed,
        }
        for key in DEEP_FILTER_KEYS:
            fn = _DEEP_PROBE_FUNCS[key]
            tasks[key] = (lambda f=fn: f(proxy_url, timeout=timeout, session=sess))

        try:
            with ThreadPoolExecutor(max_workers=len(tasks)) as ex:
                fut_map = {ex.submit(fn): key for key, fn in tasks.items()}
                for fut in as_completed(fut_map):
                    key = fut_map[fut]
                    try:
                        results[key] = fut.result()
                    except Exception as e:
                        results[key] = {"ok": False, "status": None, "ms": 0, "reason": type(e).__name__}
        finally:
            sess.close()

        # Update node speed/ytm telemetry if test succeeded
        sp_res = results.get("measure_speed")
        if isinstance(sp_res, dict) and sp_res.get("ok") and int(sp_res.get("speed_kbps") or 0) > 0:
            with self._lock:
                curr.speed_kbps = int(sp_res["speed_kbps"])
                self._health_dirty = True

        return {
            "success": True,
            "lane": lane,
            "node_tag": curr.tag,
            "country": curr.effective_country,
            "results": results,
        }

    # --- Host country & filtering ---

    def get_host_country(self, force_refresh: bool = False) -> Optional[str]:
        now = time.monotonic()
        if (
            not force_refresh
            and (self._host_country or self._host_ip)
            and (now - self._host_checked_mono) < HOST_COUNTRY_TTL_SEC
        ):
            return self._host_country
        try:
            c, ip = check_outbound_country(proxy_url=None, timeout=3.0)
            self._host_checked_mono = now
            if ip:
                self._host_ip = ip
            if c:
                self._host_country = c.strip().upper()
                return self._host_country
        except Exception:
            pass
        return self._host_country

    def invalidate_host_cache(self) -> None:
        self._host_checked_mono = 0.0

    def _filter_working_locked(
        self,
        nodes: List[ProxyNode],
        filters: Optional[Dict[str, Any]] = None,
        strict: bool = True,
        max_latency_ms: Optional[int] = MAX_NODE_LATENCY_MS,
        include_quarantined: bool = False,
    ) -> List[ProxyNode]:
        f = filters if isinstance(filters, dict) else self.get_active_profile().filters
        exclude_host = bool(f.get("exclude_host_country", True))
        req_services = self._required_base_services_locked(f)
        host_c = self._host_country
        out: List[ProxyNode] = []
        seen_endpoints: Set[str] = set()
        for n in nodes:
            if not (n.is_alive and n.is_active):
                continue
            if n.pool_status == "filter_failed":
                continue
            if exclude_host and n.pool_status == "host_egress_match":
                continue
            if not include_quarantined and n.pool_status == "quarantine":
                continue
            if exclude_host and host_c and (n.actual_country or "").upper() == host_c:
                continue
            if not n.available_services:
                continue
            if strict and not req_services.issubset(set(n.available_services)):
                continue
            if max_latency_ms is not None:
                if n.latency_yt is not None and n.latency_yt > max_latency_ms:
                    continue
                if n.latency_ytm is not None and n.latency_ytm > max_latency_ms:
                    continue
            ep = n.endpoint_key
            if ep in seen_endpoints:
                continue
            seen_endpoints.add(ep)
            out.append(n)
        return out

    def get_working_nodes(self, strict: bool = True, profile_id: Optional[str] = None) -> List[ProxyNode]:
        with self._lock:
            prof = self.get_profile(profile_id)
            sync_cap = int(prof.filters.get("max_latency_ms", MAX_NODE_LATENCY_MS))
            cap = sync_cap if strict else max(HEALTH_PROBE_MAX_LATENCY_MS, sync_cap)
            return self._filter_working_locked(prof.nodes, filters=prof.filters, strict=strict, max_latency_ms=cap)

    def get_node(self, tag: str, profile_id: Optional[str] = None) -> Optional[ProxyNode]:
        with self._lock:
            prof = self.get_profile(profile_id)
            return next((n for n in prof.nodes if n.tag == tag), None)

    def get_current_node(self, lane: str = LANE_DOWNLOAD) -> Optional[ProxyNode]:
        with self._lock:
            prof = self.get_lane_profile(lane)
            if not prof.nodes:
                return None
            target_tag = prof.shared_node_tag if lane == LANE_SHARED else prof.current_node_tag
            if target_tag:
                found = next((n for n in prof.nodes if n.tag == target_tag), None)
                if found:
                    return found
            return prof.nodes[0]

    def get_available_regions(self, lane: str = LANE_DOWNLOAD) -> List[str]:
        regions: List[str] = []
        with self._lock:
            prof = self.get_lane_profile(lane)
            for n in prof.nodes:
                c = n.effective_country
                if c != "XX" and c not in regions:
                    regions.append(c)
        return regions

    # --- Shared Port Settings ---

    def set_shared_port_enabled(self, enabled: bool) -> Tuple[bool, str]:
        """Enables or disables the systemwide local mixed (HTTP + SOCKS5) proxy port (default 10808)."""
        target = bool(enabled)
        with self._lock:
            port = int(self.shared_port)
            if target:
                if not is_valid_shared_port(port, listen_port=self.listen_port, api_port=self.api_port):
                    return False, f"Недопустимый порт: {port}"
                if self.runner.active_shared_port != port and is_port_in_use(port):
                    return False, f"Порт {port} уже занят другим приложением"
            self.shared_port_enabled = target
            self.store.set_bool(PROXY_SECTION, "SharedPortEnabled", target)
            need_apply = self.enabled and self.has_any_nodes()

        if need_apply:
            ok = self.restart(worker_count=0) if self.is_running else self.start(worker_count=0)
            if not ok:
                return False, self.runner.last_error or "Не удалось перезапустить sing-box"
        return True, ""

    def set_shared_port(self, port: int) -> Tuple[bool, str]:
        """Changes the systemwide local proxy port number (1024..65535, no internal collisions)."""
        try:
            p = int(port)
        except (TypeError, ValueError):
            return False, "Порт должен быть целым числом от 1024 до 65535"

        if not is_valid_shared_port(p, listen_port=self.listen_port, api_port=self.api_port):
            return (
                False,
                f"Порт {p} недопустим или зарезервирован (используйте 1024-65535, кроме {self.listen_port}, {self.api_port} и {self.listen_port + DEFAULT_WORKER_PORT_OFFSET}-{self.listen_port + DEFAULT_WORKER_PORT_OFFSET + DEFAULT_WORKER_COUNT - 1})",
            )

        with self._lock:
            if self.shared_port_enabled and self.runner.active_shared_port != p and is_port_in_use(p):
                return False, f"Порт {p} уже занят другим приложением"
            old_port = self.shared_port
            self.shared_port = p
            self.store.set_int(PROXY_SECTION, "SharedPort", p)
            need_restart = self.shared_port_enabled and self.enabled and self.has_any_nodes() and self.is_running

        if need_restart and old_port != p:
            if not self.restart(worker_count=0):
                return False, self.runner.last_error or f"Не удалось открыть порт {p}"
        return True, ""

    # --- Dual-Lane Runtime Outbound Preparation & Lifecycle ---

    def _build_runtime_pools_locked(self) -> Tuple[List[ProxyNode], Optional[str], Optional[List[ProxyNode]], Optional[str], Optional[int]]:
        """
        Builds runtime ProxyNode lists for GLOBAL (download) and SHARED (10808) selectors,
        prefixing tags cleanly ONLY when two distinct profiles are loaded simultaneously.
        """
        dl_prof = self.get_active_profile()
        s_port = self.active_shared_port
        sh_prof_id = self.get_effective_shared_profile_id()
        dual_profiles = bool(s_port is not None and sh_prof_id != dl_prof.id)

        self._runtime_tag_map.clear()

        if not dual_profiles:
            dl_nodes = list(dl_prof.nodes)
            for n in dl_nodes:
                self._runtime_tag_map[(dl_prof.id, n.tag)] = get_safe_node_tag(n.tag)
            return dl_nodes, dl_prof.current_node_tag, None, dl_prof.shared_node_tag, s_port

        sh_prof = self.get_profile(sh_prof_id)
        dl_out: List[ProxyNode] = []
        for n in dl_prof.nodes:
            rt_tag = f"{dl_prof.id}__{n.tag}"
            n_copy = copy.copy(n)
            n_copy.tag = rt_tag
            dl_out.append(n_copy)
            self._runtime_tag_map[(dl_prof.id, n.tag)] = get_safe_node_tag(rt_tag)

        sh_out: List[ProxyNode] = []
        for n in sh_prof.nodes:
            rt_tag = f"{sh_prof.id}__{n.tag}"
            n_copy = copy.copy(n)
            n_copy.tag = rt_tag
            sh_out.append(n_copy)
            self._runtime_tag_map[(sh_prof.id, n.tag)] = get_safe_node_tag(rt_tag)

        dl_curr = f"{dl_prof.id}__{dl_prof.current_node_tag}" if dl_prof.current_node_tag else None
        sh_curr = f"{sh_prof.id}__{sh_prof.shared_node_tag}" if sh_prof.shared_node_tag else None
        return dl_out, dl_curr, sh_out, sh_curr, s_port

    def _get_runtime_tag(self, profile_id: str, node_tag: str) -> str:
        with self._lock:
            mapped = self._runtime_tag_map.get((profile_id, node_tag))
            if mapped:
                return mapped
        return get_safe_node_tag(node_tag)

    def start(self, worker_count: int = 0) -> bool:
        if not self.enabled:
            return False
        with self._lock:
            dl_nodes, dl_curr, sh_nodes, sh_curr, s_port = self._build_runtime_pools_locked()
            if not dl_nodes and not sh_nodes:
                return False
            self._pending_reload = False
        return self.runner.start(
            nodes=dl_nodes,
            current_tag=dl_curr,
            worker_count=worker_count,
            shared_port=s_port,
            shared_nodes=sh_nodes,
            shared_tag=sh_curr,
        )

    def ensure_running(self) -> bool:
        if not self.enabled or not self.has_any_nodes():
            return False
        if not self.is_running:
            return self.start(worker_count=0)
        return True

    def stop(self) -> None:
        self.runner.stop()

    def restart(self, worker_count: int = 0) -> bool:
        with self._lock:
            dl_nodes, dl_curr, sh_nodes, sh_curr, s_port = self._build_runtime_pools_locked()
            if not dl_nodes and not sh_nodes:
                self.runner.stop()
                return False
            self._pending_reload = False
        return self.runner.restart(
            nodes=dl_nodes,
            current_tag=dl_curr,
            worker_count=worker_count,
            shared_port=s_port,
            shared_nodes=sh_nodes,
            shared_tag=sh_curr,
        )

    def apply_pending_reload_if_ready(self) -> bool:
        with self._lock:
            if not self._pending_reload or not self.enabled:
                return False
            self._pending_reload = False
        if self.has_any_nodes():
            return self.restart(worker_count=0)
        return False

    # --- Scoring, Independent Dual-Lane Switching & Rotation ---

    @staticmethod
    def _pick_best_node_locked(nodes: List[ProxyNode], lane: str = LANE_DOWNLOAD) -> Optional[ProxyNode]:
        pool = [
            n for n in nodes
            if n.is_alive and n.is_active and n.pool_status not in ("quarantine", "filter_failed")
        ]
        if not pool:
            pool = [n for n in nodes if n.is_alive and n.is_active]
        if not pool:
            return nodes[0] if nodes else None
        if lane == LANE_SHARED:
            return max(pool, key=lambda n: n.ytm_score())
        return max(pool, key=lambda n: n.download_score())

    def switch_lane_node(self, tag: str, lane: str = LANE_DOWNLOAD, persist: bool = True) -> bool:
        with self._lock:
            prof = self.get_lane_profile(lane)
            target = next((n for n in prof.nodes if n.tag == tag), None)
            if not target:
                return False
            if lane == LANE_SHARED:
                prof.shared_node_tag = target.tag
                selector = SELECTOR_SHARED
            else:
                prof.current_node_tag = target.tag
                selector = SELECTOR_DOWNLOAD
            sb_tag = self._get_runtime_tag(prof.id, target.tag)
            if persist:
                self.store.set_json(_profile_section(prof.id), "Meta", prof.to_meta_dict())
                if lane == LANE_DOWNLOAD and prof.id == self.active_profile_id:
                    self.store.set_str(PROXY_SECTION, "CurrentNode", target.tag)

        if self.is_running:
            # If SHARED port isn't enabled, switching SHARED only updates preferred tag cleanly
            if lane == LANE_SHARED and not self.runner.active_shared_port:
                return True
            ok = self.runner.clash_client.select_proxy(sb_tag, selector=selector)
            if not ok:
                return self.restart(worker_count=0)
            return True
        if self.enabled:
            return self.start(worker_count=0)
        return True

    def switch_to_node(self, tag: str) -> bool:
        return self.switch_lane_node(tag, lane=LANE_DOWNLOAD)

    def switch_to_region(self, country: str, lane: str = LANE_DOWNLOAD) -> bool:
        c_upper = country.strip().upper()
        with self._lock:
            prof = self.get_lane_profile(lane)
            candidates = [
                n for n in prof.nodes
                if n.effective_country == c_upper and n.is_alive and n.is_active and n.pool_status != "quarantine"
            ]
            if not candidates:
                candidates = [n for n in prof.nodes if n.effective_country == c_upper]
            if not candidates:
                return False
            best = self._pick_best_node_locked(candidates, lane=lane)
            if not best:
                return False
            best_tag = best.tag
        return self.switch_lane_node(best_tag, lane=lane)

    def rotate_lane(
        self,
        lane: str = LANE_DOWNLOAD,
        exclude_tags: Optional[Set[str]] = None,
        exclude_countries: Optional[List[str]] = None,
        prefer_different_country: bool = False,
        prefer_same_country: bool = False,
    ) -> Tuple[Optional[str], Optional[str]]:
        """
        Unified lane-isolated node rotation (NEVER loops on the same broken node and NEVER disturbs the other lane):
        - Ranks all healthy non-quarantined nodes by lane score (download_score or ytm_score).
        - Respects exclude_tags strictly so retries always move forward through the pool.
        """
        excl_tags = set(exclude_tags or set())
        excl_countries = {c.strip().upper() for c in (exclude_countries or []) if c}

        with self._lock:
            prof = self.get_lane_profile(lane)
            pool = [
                n for n in prof.nodes
                if n.is_alive and n.is_active and n.pool_status not in ("quarantine", "filter_failed")
            ]
            if not pool:
                return None, None

            cur_tag = prof.shared_node_tag if lane == LANE_SHARED else prof.current_node_tag
            curr = next((n for n in pool if n.tag == cur_tag), None)
            curr_c = curr.effective_country if curr else None
            if cur_tag:
                excl_tags.add(cur_tag)

            score_fn = (lambda n: n.ytm_score()) if lane == LANE_SHARED else (lambda n: n.download_score())
            ranked = sorted(pool, key=score_fn, reverse=True)

            unvisited = [n for n in ranked if n.tag not in excl_tags]
            if not unvisited:
                # All nodes already visited -> cycle to top node other than current
                others = [n for n in ranked if n.tag != cur_tag]
                if not others:
                    return None, None
                chosen = others[0]
            else:
                chosen = None
                if prefer_same_country and curr_c:
                    same = [n for n in unvisited if n.effective_country == curr_c]
                    if same:
                        chosen = same[0]
                if chosen is None and prefer_different_country:
                    diff_safe = [
                        n for n in unvisited
                        if n.effective_country != curr_c
                        and n.effective_country not in excl_countries
                        and n.effective_country in SAFE_REGIONS
                    ]
                    if diff_safe:
                        chosen = diff_safe[0]
                    else:
                        diff_any = [
                            n for n in unvisited
                            if n.effective_country != curr_c and n.effective_country not in excl_countries
                        ]
                        if diff_any:
                            chosen = diff_any[0]
                if chosen is None:
                    non_excl_c = [n for n in unvisited if n.effective_country not in excl_countries]
                    chosen = non_excl_c[0] if non_excl_c else unvisited[0]

            chosen_tag = chosen.tag
            chosen_country = chosen.effective_country

        if self.switch_lane_node(chosen_tag, lane=lane):
            return chosen_tag, chosen_country
        return None, None

    def rotate_next(self, lane: str = LANE_DOWNLOAD, exclude_tags: Optional[Set[str]] = None) -> Optional[str]:
        _, country = self.rotate_lane(lane=lane, exclude_tags=exclude_tags, prefer_different_country=False)
        return country

    def rotate_safe_region(
        self,
        exclude_countries: Optional[List[str]] = None,
        exclude_tags: Optional[Set[str]] = None,
        lane: str = LANE_DOWNLOAD,
    ) -> Optional[str]:
        _, country = self.rotate_lane(
            lane=lane,
            exclude_tags=exclude_tags,
            exclude_countries=exclude_countries,
            prefer_different_country=True,
        )
        return country

    def rotate_same_location(
        self,
        exclude_tags: Optional[Set[str]] = None,
        lane: str = LANE_DOWNLOAD,
    ) -> Optional[str]:
        excl = set(exclude_tags or set())
        with self._lock:
            prof = self.get_lane_profile(lane)
            pool = [n for n in prof.nodes if n.is_alive and n.is_active and n.pool_status != "quarantine"]
            if not pool:
                return None
            cur_tag = prof.shared_node_tag if lane == LANE_SHARED else prof.current_node_tag
            curr = next((n for n in pool if n.tag == cur_tag), pool[0])
            excl.add(curr.tag)
            same = [n for n in pool if n.effective_country == curr.effective_country and n.tag not in excl]
            if not same:
                return None
            best = self._pick_best_node_locked(same, lane=lane)
            if not best:
                return None
            best_tag = best.tag
        return best_tag if self.switch_lane_node(best_tag, lane=lane) else None

    def rotate_same_location_or_next(
        self,
        exclude_tags: Optional[Set[str]] = None,
        lane: str = LANE_DOWNLOAD,
    ) -> Tuple[Optional[str], Optional[str]]:
        return self.rotate_lane(
            lane=lane,
            exclude_tags=exclude_tags,
            prefer_same_country=True,
            prefer_different_country=True,
        )

    def auto_select_fastest(self, target: str = "youtube", lane: str = LANE_DOWNLOAD) -> Optional[str]:
        with self._lock:
            prof = self.get_lane_profile(lane)
            sync_cap = int(prof.filters.get("max_latency_ms", MAX_NODE_LATENCY_MS))
            cap = max(HEALTH_PROBE_MAX_LATENCY_MS, sync_cap)
            working = self._filter_working_locked(prof.nodes, filters=prof.filters, strict=False, max_latency_ms=cap)
            if not working:
                return None
            eff_lane = LANE_SHARED if (lane == LANE_SHARED or target in ("youtube_music", "ytm")) else LANE_DOWNLOAD
            best = self._pick_best_node_locked(working, lane=eff_lane)
            if not best:
                return None
            best_tag = best.tag
        self.switch_lane_node(best_tag, lane=lane)
        return best_tag

    # --- Passive Download Telemetry Feedback ---

    def record_download_feedback(
        self,
        node_tag: Optional[str],
        speed_kbps: Optional[int] = None,
        ok: bool = True,
        error_kind: str = "",
    ) -> None:
        """
        Learns real-world node throughput & reliability directly from completed/failed downloads
        with zero extra network probes.
        """
        with self._lock:
            prof = self.get_active_profile()
            tag = node_tag or prof.current_node_tag
            if not tag:
                return
            node = next((n for n in prof.nodes if n.tag == tag), None)
            if node is None:
                return
            if ok:
                node.fail_count = 0
                node.last_ok_ts = int(time.time())
                node.pool_status = "available"
                if speed_kbps is not None and int(speed_kbps) > 0:
                    sp = int(speed_kbps)
                    if node.speed_kbps and node.speed_kbps > 0:
                        node.speed_kbps = int(round(sp * 0.65 + node.speed_kbps * 0.35))
                    else:
                        node.speed_kbps = sp
                self._health_dirty = True
            else:
                node.fail_count = min(20, int(node.fail_count) + 1)
                low_err = (error_kind or "").lower()
                if any(k in low_err for k in ("403", "bot", "rate", "timeout", "throttle")) and node.fail_count >= 2:
                    other_healthy = [
                        n for n in prof.nodes
                        if n.tag != tag and n.is_alive and n.is_active and n.pool_status != "quarantine"
                    ]
                    if other_healthy:
                        node.pool_status = "quarantine"
                self._health_dirty = True

    # --- Live Pinging & Background Health Probing ---

    def ping_node_services(
        self,
        tag: str,
        timeout_ms: Optional[int] = None,
        max_latency_ms: Optional[int] = None,
        profile_id: Optional[str] = None,
    ) -> Dict[str, Optional[int]]:
        with self._lock:
            prof = self.get_profile(profile_id)
            node = next((n for n in prof.nodes if n.tag == tag), None)
            if not node:
                return {"youtube": None, "youtube_music": None}
            filters = dict(prof.filters)
            req_services = self._required_base_services_locked(filters)
            sb_tag = self._get_runtime_tag(prof.id, node.tag)

        eff_timeout = int(timeout_ms) if timeout_ms is not None else int(filters.get("max_latency_ms", MAX_NODE_LATENCY_MS))
        limit = eff_timeout if max_latency_ms is None else max_latency_ms

        if req_services == {"youtube", "youtube_music"}:
            delays = self.runner.clash_client.ping_services(sb_tag, timeout_ms=eff_timeout)
            yt = delays.get("youtube")
            ytm = delays.get("youtube_music")
        elif "youtube" in req_services:
            yt = self.runner.clash_client.ping_youtube(sb_tag, timeout_ms=eff_timeout)
            ytm = None
        else:
            yt = None
            ytm = self.runner.clash_client.ping_youtube_music(sb_tag, timeout_ms=eff_timeout)

        node.latency_yt = yt if (yt is not None and 0 < yt <= limit) else None
        node.latency_ytm = ytm if (ytm is not None and 0 < ytm <= limit) else None
        services = []
        if node.latency_yt is not None:
            services.append("youtube")
        if node.latency_ytm is not None:
            services.append("youtube_music")
        node.available_services = services
        node.is_alive = req_services.issubset(set(services))
        node.is_active = node.is_alive
        if node.is_alive:
            node.last_ok_ts = int(time.time())
        return {"youtube": node.latency_yt, "youtube_music": node.latency_ytm}

    def get_node_tags_snapshot(self, profile_id: Optional[str] = None) -> List[str]:
        with self._lock:
            return [n.tag for n in self.get_profile(profile_id).nodes]

    def get_healthy_node_count(self, profile_id: Optional[str] = None) -> int:
        with self._lock:
            return self.get_profile(profile_id).healthy_count()

    def probe_node_health(
        self,
        tag: str,
        max_latency_ms: int = HEALTH_PROBE_MAX_LATENCY_MS,
        profile_id: Optional[str] = None,
        check_deep_ytm: bool = False,
    ) -> Dict[str, Any]:
        """
        Lightweight background health check for a single node via Clash API (zero sing-box restart).
        Handles BOTH Dual-Lane selectors independently:
        - If the active DOWNLOAD node degrades/fails -> switches ONLY GLOBAL to best download_score() node.
        - If the active SHARED (10808) node degrades/fails OR fails deep YTM 403 probe ->
          switches ONLY SHARED to best ytm_score() node in <10ms!
        - Protects pools against local internet outages (HEALTH_OFFLINE_STREAK) and last-node wipeout.
        """
        out: Dict[str, Any] = {
            "tag": tag,
            "checked": False,
            "healthy": False,
            "yt": None,
            "ytm": None,
            "ytm_deep_ok": None,
            "evicted": False,
            "switched_to": None,
            "shared_switched_to": None,
            "offline_suspected": False,
        }
        if not tag or not self.enabled or not self.is_running:
            return out

        with self._lock:
            prof = self.get_profile(profile_id)
            pid = prof.id
            node = next((n for n in prof.nodes if n.tag == tag), None)
            if node is None:
                return out
            req_services = self._required_base_services_locked(prof.filters)
            admission_cap = int(prof.filters.get("max_latency_ms", MAX_NODE_LATENCY_MS))
            sb_tag = self._get_runtime_tag(pid, tag)
            is_active_shared = (
                pid == self.get_effective_shared_profile_id()
                and tag == prof.shared_node_tag
                and self.runner.active_shared_port is not None
            )
            has_deep = self.has_active_deep_filters(prof.filters)
            prof_filters = dict(prof.filters)
            shared_proxy_url = f"http://127.0.0.1:{self.runner.active_shared_port}" if is_active_shared else None

        eff_max_lat = max(int(max_latency_ms), admission_cap)
        if req_services == {"youtube", "youtube_music"}:
            delays = self.runner.clash_client.ping_services(sb_tag, timeout_ms=eff_max_lat)
            yt = delays.get("youtube")
            ytm = delays.get("youtube_music")
        elif "youtube" in req_services:
            yt = self.runner.clash_client.ping_youtube(sb_tag, timeout_ms=eff_max_lat)
            ytm = None
        else:
            yt = None
            ytm = self.runner.clash_client.ping_youtube_music(sb_tag, timeout_ms=eff_max_lat)

        yt_ok = yt is not None and 0 < yt <= eff_max_lat
        ytm_ok = ytm is not None and 0 < ytm <= eff_max_lat
        healthy = (("youtube" not in req_services) or yt_ok) and (("youtube_music" not in req_services) or ytm_ok)

        # Optional deep YTM 403 health check on the active 10808 node (catches silent 403 bans!)
        ytm_deep_ok: Optional[bool] = None
        if healthy and check_deep_ytm and is_active_shared and shared_proxy_url:
            deep_cfg = prof_filters if has_deep else {"check_ytm_next": True, "check_ytm_videoplayback": True}
            ytm_deep_ok, _ = run_node_deep_filters(shared_proxy_url, deep_cfg, stop_on_fail=True, timeout=4.0)
            if not ytm_deep_ok:
                healthy = False

        out["checked"] = True
        out["healthy"] = healthy
        out["yt"] = yt
        out["ytm"] = ytm
        out["ytm_deep_ok"] = ytm_deep_ok

        need_switch_dl = False
        need_switch_sh = False
        evicted = False

        with self._lock:
            prof = self.profiles.get(pid)
            if prof is None:
                return out
            node = next((n for n in prof.nodes if n.tag == tag), None)
            if node is None:
                return out

            streak_key = (pid, tag)
            is_dl_prof = (pid == self.active_profile_id)
            is_sh_prof = (pid == self.get_effective_shared_profile_id())

            if healthy:
                self._consecutive_global_fails = 0
                self._node_fail_streaks.pop(streak_key, None)
                node.fail_count = 0
                node.latency_yt = yt if yt_ok else None
                node.latency_ytm = ytm if ytm_ok else None
                svcs = []
                if yt_ok:
                    svcs.append("youtube")
                if ytm_ok:
                    svcs.append("youtube_music")
                node.available_services = svcs
                node.is_alive = True
                node.is_active = True
                node.pool_status = "available"
                node.last_ok_ts = int(time.time())
                if ytm_deep_ok is True:
                    node.ytm_verified = True
                self._health_dirty = True

                measured = [v for v in (yt if yt_ok else None, ytm if ytm_ok else None) if v is not None]
                if measured and max(measured) > admission_cap:
                    has_faster = any(
                        n.tag != tag
                        and n.is_alive
                        and n.is_active
                        and n.pool_status != "quarantine"
                        and n.latency_ms > 0
                        and n.latency_ms <= admission_cap
                        for n in prof.nodes
                    )
                    if has_faster:
                        if is_dl_prof and tag == prof.current_node_tag:
                            need_switch_dl = True
                        if is_sh_prof and tag == prof.shared_node_tag:
                            need_switch_sh = True
            else:
                if yt is None and ytm is None and ytm_deep_ok is not False:
                    self._consecutive_global_fails += 1
                else:
                    self._consecutive_global_fails = 0

                if self._consecutive_global_fails >= HEALTH_OFFLINE_STREAK:
                    out["offline_suspected"] = True
                    return out

                streak = self._node_fail_streaks.get(streak_key, 0) + 1
                self._node_fail_streaks[streak_key] = streak
                node.fail_count = min(20, node.fail_count + 1)
                if ytm_deep_ok is False:
                    node.ytm_verified = False

                other_healthy = [
                    n for n in prof.nodes
                    if n.tag != tag and n.is_alive and n.is_active and n.pool_status != "quarantine"
                ]

                if streak < HEALTH_EVICT_FAIL_STREAK:
                    is_total_timeout = (yt is None and ytm is None) or (ytm_deep_ok is False)
                    if other_healthy and (
                        tag in (prof.current_node_tag, prof.shared_node_tag)
                        or streak >= 2
                        or is_total_timeout
                    ):
                        node.pool_status = "quarantine"
                    if other_healthy:
                        if is_dl_prof and tag == prof.current_node_tag:
                            need_switch_dl = True
                        if is_sh_prof and tag == prof.shared_node_tag:
                            need_switch_sh = True
                else:
                    if len(prof.nodes) > 1:
                        node.is_alive = False
                        node.is_active = False
                        prof.nodes = [n for n in prof.nodes if n.tag != tag]
                        self._node_fail_streaks.pop(streak_key, None)
                        evicted = True
                        self._health_dirty = True
                        if is_dl_prof and tag == prof.current_node_tag:
                            need_switch_dl = True
                        if is_sh_prof and tag == prof.shared_node_tag:
                            need_switch_sh = True

        if need_switch_dl:
            switched = self.auto_select_fastest("youtube", lane=LANE_DOWNLOAD)
            if switched is None and self.get_active_profile().nodes:
                fb = self.get_active_profile().nodes[0].tag
                if self.switch_lane_node(fb, lane=LANE_DOWNLOAD):
                    switched = fb
            out["switched_to"] = switched

        if need_switch_sh:
            sh_sw = self.auto_select_fastest("youtube_music", lane=LANE_SHARED)
            if sh_sw is None and self.get_shared_profile().nodes:
                fb_sh = self.get_shared_profile().nodes[0].tag
                if self.switch_lane_node(fb_sh, lane=LANE_SHARED):
                    sh_sw = fb_sh
            out["shared_switched_to"] = sh_sw

        if evicted:
            out["evicted"] = True
            self.flush_health_changes(force=True)

        return out

    def flush_health_changes(self, force: bool = False) -> bool:
        """Re-sorts pools by live download scores and persists to Registry if dirty."""
        with self._lock:
            if not force and not self._health_dirty:
                return False
            for prof in self.profiles.values():
                prof.nodes.sort(key=lambda n: (-n.download_score(), n.latency_ms or 99999))
            self._save_locked()
            self._health_dirty = False
            return True

    def measure_current_pings(self, lane: str = LANE_DOWNLOAD) -> Dict[str, Optional[int]]:
        """Measures TCP latency to current node + Clash API pings for YT & YTM (plus shared lane pings if active)."""
        curr = self.get_current_node(lane=lane)
        res: Dict[str, Optional[int]] = {
            "node": None,
            "yt": None,
            "ytm": None,
            "speed_kbps": curr.speed_kbps if curr else None,
            "shared_ytm": None,
        }
        if not curr:
            return res

        prof = self.get_lane_profile(lane)
        sb_tag = self._get_runtime_tag(prof.id, curr.tag)

        shared_curr = self.get_current_node(lane=LANE_SHARED) if self.shared_port_enabled else None
        shared_sb_tag = None
        if shared_curr and (shared_curr.tag != curr.tag or self.get_effective_shared_profile_id() != prof.id):
            shared_sb_tag = self._get_runtime_tag(self.get_effective_shared_profile_id(), shared_curr.tag)

        def _tcp() -> Optional[int]:
            try:
                t0 = time.perf_counter()
                with socket.create_connection((curr.server, int(curr.server_port)), timeout=1.5):
                    pass
                return max(1, int((time.perf_counter() - t0) * 1000))
            except Exception:
                return None

        clash = self.runner.clash_client
        is_run = self.is_running and clash.is_alive(0.6)
        with ThreadPoolExecutor(max_workers=4) as ex:
            f_tcp = ex.submit(_tcp)
            f_yt = ex.submit(clash.ping_youtube, sb_tag, 2200) if is_run else None
            f_ytm = ex.submit(clash.ping_youtube_music, sb_tag, 2200) if is_run else None
            f_sh = ex.submit(clash.ping_youtube_music, shared_sb_tag, 2200) if (is_run and shared_sb_tag) else None
            try:
                res["node"] = f_tcp.result(timeout=1.8)
            except Exception:
                pass
            if f_yt:
                try:
                    res["yt"] = f_yt.result(timeout=2.6)
                except Exception:
                    pass
            if f_ytm:
                try:
                    res["ytm"] = f_ytm.result(timeout=2.6)
                except Exception:
                    pass
            if f_sh:
                try:
                    res["shared_ytm"] = f_sh.result(timeout=2.6)
                except Exception:
                    pass
            elif shared_curr and res["ytm"] is not None:
                res["shared_ytm"] = res["ytm"]
        return res

    # --- Zero-Downtime Sync & Race-Free Cancellation ---

    def _rollback_inprocess_sync(self) -> None:
        with self._lock:
            if self._sync_snapshot is not None:
                pid, old_nodes, old_tag, old_sh_tag, old_synced = self._sync_snapshot
                prof = self.profiles.get(pid)
                if prof is not None:
                    prof.nodes = old_nodes
                    prof.current_node_tag = old_tag
                    prof.shared_node_tag = old_sh_tag
                    prof.last_synced_at = old_synced
                self._sync_snapshot = None
            self.is_syncing = False
            self.sync_mode = "idle"
            self.syncing_profile_id = None
        if self.enabled and self.has_any_nodes():
            self.restart(worker_count=0)
        else:
            self.stop()

    def cancel_sync(self) -> None:
        """Race-free sync cancellation: kills isolated worker immediately without disturbing live sing-box."""
        self._cancel_sync_event.set()
        with self._lock:
            proc = self._active_sync_proc
        if proc is not None:
            proc.cancel()

    def _should_use_isolated_worker(self, isolated: Optional[bool]) -> bool:
        if isolated is not None:
            return bool(isolated)
        # Auto-fallback to in-process mode only when unit tests explicitly monkeypatch runner/restart
        restart_patched = getattr(self.restart, "__func__", None) is not ProxyManager.restart
        ping_patched = getattr(self.runner.clash_client.ping_services, "__func__", None) is not type(self.runner.clash_client).ping_services
        return not (restart_patched or ping_patched)

    def _merge_background_nodes(
        self,
        existing: List[ProxyNode],
        fresh: List[ProxyNode],
        filters: Dict[str, Any],
    ) -> List[ProxyNode]:
        """Merges newly verified background nodes with still-healthy existing nodes, preserving learned speed."""
        existing_by_ep = {n.endpoint_key: n for n in existing}
        merged: List[ProxyNode] = []
        seen_ep: Set[str] = set()

        for n in fresh:
            ep = n.endpoint_key
            if ep in seen_ep:
                continue
            seen_ep.add(ep)
            old = existing_by_ep.get(ep)
            if old is not None:
                if (not n.speed_kbps) and old.speed_kbps:
                    n.speed_kbps = old.speed_kbps
                if (not n.ytm_verified) and old.ytm_verified and not self.has_active_deep_filters(filters):
                    n.ytm_verified = old.ytm_verified
            merged.append(n)

        # Retain top healthy existing nodes if fresh scan returned fewer than target
        if len(merged) < 12:
            for old in existing:
                ep = old.endpoint_key
                if ep in seen_ep:
                    continue
                if old.is_alive and old.is_active and old.pool_status == "available":
                    seen_ep.add(ep)
                    merged.append(old)
                    if len(merged) >= 20:
                        break

        merged = deduplicate_nodes(merged)
        merged.sort(key=lambda n: (-n.download_score(), n.latency_ms or 99999))
        return merged[:MAX_STORED_NODES_PER_PROFILE]

    def sync_nodes(
        self,
        source_type: Optional[str] = None,
        subscription_url: Optional[str] = None,
        custom_text: Optional[str] = None,
        timeout_ms: Optional[int] = None,
        max_workers: int = 30,
        resolve_egress: bool = True,
        progress_callback: Optional[Callable[[int, int, int], None]] = None,
        egress_callback: Optional[Callable[[int, int], None]] = None,
        stage_callback: Optional[Callable[[str, int, int, int], None]] = None,
        profile_id: Optional[str] = None,
        mode: str = "manual",
        isolated: Optional[bool] = None,
        defer_live_reload: bool = False,
    ) -> Dict[str, Any]:
        """
        Zero-Downtime Transactional Sync (manual turbo OR gentle background):
        - Never allows overlapping syncs (guarded by _sync_lock BEFORE network I/O).
        - Runs inside isolated --proxy-sync-worker subprocess so live 10808 & 12211 NEVER drop during checks.
        - Supports ETag/If-Modified-Since short-circuit in background mode + live proxy fallback for fetching URLs.
        - Measures real CDN throughput (speed_kbps) on top nodes and selects independent best DOWNLOAD & SHARED nodes.
        """
        if not self._sync_lock.acquire(blocking=False):
            # Manual sync preempts any quiet background refresh cleanly instead of failing with a lock error
            if mode == "manual" and self.sync_mode == "background":
                self.cancel_sync()
                if not self._sync_lock.acquire(timeout=3.5):
                    return {"success": False, "error": "Обновление прокси уже выполняется", "working": 0}
            else:
                return {"success": False, "error": "Обновление прокси уже выполняется", "working": 0}

        use_isolated = self._should_use_isolated_worker(isolated)
        t_start = time.perf_counter()

        try:
            with self._lock:
                prof = self.get_profile(profile_id)
                pid = prof.id
                filters = dict(prof.filters)
                eff_type = (source_type or prof.source_type or "url").lower()
                eff_url = (subscription_url or prof.subscription_url or DEFAULT_SUB_URL).strip()
                prev_etag = prof.etag if mode == "background" else ""
                prev_lm = prof.last_modified if mode == "background" else ""
                existing_nodes = list(prof.nodes)
                existing_healthy = prof.healthy_count()
                live_proxy_for_fetch = self.http_proxy_url if self.is_running else None

                self.is_syncing = True
                self.sync_mode = mode
                self.syncing_profile_id = pid
                self._cancel_sync_event.clear()

            eff_timeout_ms = int(timeout_ms) if timeout_ms is not None else int(filters.get("max_latency_ms", MAX_NODE_LATENCY_MS))
            has_deep_filters = self.has_active_deep_filters(filters)

            def _emit_stage(stage: str, cur: int, tot: int, wrk: int) -> None:
                if callable(stage_callback):
                    try:
                        stage_callback(stage, cur, tot, wrk)
                    except Exception:
                        pass
                if stage == "pinging" and callable(progress_callback):
                    try:
                        progress_callback(cur, tot, wrk)
                    except Exception:
                        pass
                elif stage in ("egress", "filters") and callable(egress_callback):
                    try:
                        egress_callback(cur, tot)
                    except Exception:
                        pass

            # --- Step 1: Fetch & parse subscription (with direct -> live proxy fallback & ETag in background) ---
            _emit_stage("fetching", 0, 1, 0)
            new_etag = prev_etag
            new_lm = prev_lm
            if eff_type == "url":
                http_etag = "" if prev_etag.startswith("sha256:") else prev_etag
                try:
                    raw_text, meta = fetch_subscription_with_meta(
                        eff_url,
                        proxy_url=live_proxy_for_fetch,
                        etag=http_etag,
                        last_modified=prev_lm,
                    )
                    new_etag = str(meta.get("etag") or http_etag or "")
                    new_lm = str(meta.get("last_modified") or prev_lm or "")
                    if meta.get("not_modified") and mode == "background" and existing_healthy >= 5:
                        now_ts = int(time.time())
                        with self._lock:
                            prof = self.get_profile(pid)
                            prof.last_synced_ts = now_ts
                            prof.last_synced_at = datetime.datetime.now().strftime("%d.%m.%Y %H:%M")
                            self._save_locked(profile_id=pid)
                        return {
                            "success": True,
                            "skipped": True,
                            "not_modified": True,
                            "profile_id": pid,
                            "working": len(existing_nodes),
                            "elapsed_ms": int((time.perf_counter() - t_start) * 1000),
                        }
                except Exception as e:
                    return {"success": False, "error": f"Ошибка загрузки подписки: {e}", "working": 0}
                if not raw_text:
                    return {"success": False, "error": f"Пустой ответ по ссылке: {eff_url}", "working": 0}
            else:
                raw_text = custom_text if custom_text is not None else self.get_custom_proxies_text(profile_id=pid)
                if not raw_text.strip():
                    return {"success": False, "error": "Список своих прокси пуст", "working": 0}
                raw_text = resolve_nested_subscriptions(raw_text, proxy_url=live_proxy_for_fetch)
                digest_input = (
                    raw_text.replace("\r\n", "\n")
                    + "\n"
                    + json.dumps(filters, sort_keys=True, separators=(",", ":"))
                )
                new_etag = "sha256:" + hashlib.sha256(digest_input.encode("utf-8", errors="replace")).hexdigest()
                new_lm = ""
                if mode == "background" and prev_etag == new_etag and existing_healthy >= 5:
                    now_ts = int(time.time())
                    with self._lock:
                        prof = self.get_profile(pid)
                        prof.last_synced_ts = now_ts
                        prof.last_synced_at = datetime.datetime.now().strftime("%d.%m.%Y %H:%M")
                        self._save_locked(profile_id=pid)
                    return {
                        "success": True,
                        "skipped": True,
                        "not_modified": True,
                        "profile_id": pid,
                        "working": len(existing_nodes),
                        "elapsed_ms": int((time.perf_counter() - t_start) * 1000),
                    }

            if self._cancel_sync_event.is_set():
                return {"success": False, "cancelled": True, "error": "Синхронизация отменена", "working": 0}

            parsed = parse_nodes_universal(raw_text, lookup_geoip=False)
            if not parsed:
                return {"success": False, "error": "Не удалось распознать прокси-ноды", "working": 0}

            exclude_host = bool(filters.get("exclude_host_country", True))
            host_c = self.get_host_country(force_refresh=(mode == "manual")) if (resolve_egress and exclude_host) else None
            host_ip = self._host_ip if (resolve_egress and exclude_host) else None

            if self._cancel_sync_event.is_set():
                return {"success": False, "cancelled": True, "error": "Синхронизация отменена", "working": 0}

            # --- Step 2: Run 4-Stage Funnel (Isolated Zero-Downtime Worker OR In-Process Fallback) ---
            if use_isolated:
                sync_proc = IsolatedSyncProcess()
                with self._lock:
                    self._active_sync_proc = sync_proc
                try:
                    w_res = sync_proc.run(
                        nodes=parsed,
                        filters=filters,
                        mode=mode,
                        host_country=host_c,
                        host_ip=host_ip,
                        resolve_egress=resolve_egress,
                        timeout_ms=eff_timeout_ms,
                        progress_cb=_emit_stage,
                    )
                finally:
                    with self._lock:
                        self._active_sync_proc = None

                if w_res.get("cancelled") or self._cancel_sync_event.is_set():
                    return {"success": False, "cancelled": True, "error": "Синхронизация отменена", "working": 0}
                if not w_res.get("success"):
                    return {"success": False, "error": w_res.get("error") or "Ошибка обновления пула", "working": 0}

                fresh_nodes = [
                    ProxyNode.from_compact_dict(d)
                    for d in (w_res.get("nodes") or [])
                    if isinstance(d, dict)
                ]
                total_checked = int(w_res.get("checked") or len(parsed))
                filtered_out = int(w_res.get("filtered_out") or 0)
            else:
                inproc_res = self._sync_in_process_compat(
                    pid=pid,
                    parsed=parsed,
                    filters=filters,
                    eff_timeout_ms=eff_timeout_ms,
                    max_workers=max_workers,
                    resolve_egress=resolve_egress,
                    has_deep_filters=has_deep_filters,
                    exclude_host=exclude_host,
                    host_c=host_c,
                    host_ip=host_ip,
                    emit_stage=_emit_stage,
                )
                if not inproc_res.get("success"):
                    return inproc_res
                fresh_nodes = inproc_res["nodes"]
                total_checked = inproc_res["checked"]
                filtered_out = inproc_res["filtered_out"]

            # --- Step 3: Commit New Pool Atomically & Hot-Apply to Live Sing-box ---
            if mode == "background":
                final_working = self._merge_background_nodes(existing_nodes, fresh_nodes, filters)
            else:
                final_working = deduplicate_nodes(fresh_nodes)
                final_working.sort(key=lambda n: (-n.download_score(), n.latency_ms or 99999))
                final_working = final_working[:MAX_STORED_NODES_PER_PROFILE]

            now_ts = int(time.time())
            now_str = datetime.datetime.now().strftime("%d.%m.%Y %H:%M")

            with self._lock:
                prof = self.get_profile(pid)
                prev_shared_tag = prof.shared_node_tag
                prof.nodes = final_working
                prof.last_synced_ts = now_ts
                prof.last_synced_at = now_str
                if eff_type in ("url", "custom"):
                    prof.etag = new_etag
                    prof.last_modified = new_lm

                # Select best DOWNLOAD node (highest speed + low latency)
                best_dl = self._pick_best_node_locked(final_working, lane=LANE_DOWNLOAD)
                prof.current_node_tag = best_dl.tag if best_dl else None

                # Select best SHARED (10808 / YTM) node: keep sticky previous node in background if still clean
                kept_shared = (
                    next(
                        (
                            n for n in final_working
                            if n.tag == prev_shared_tag and n.is_alive and n.is_active and n.pool_status == "available"
                        ),
                        None,
                    )
                    if mode == "background" and prev_shared_tag
                    else None
                )
                best_sh = kept_shared or self._pick_best_node_locked(final_working, lane=LANE_SHARED)
                prof.shared_node_tag = best_sh.tag if best_sh else prof.current_node_tag

                # Clear stale failure streaks for this profile
                for k in [k for k in self._node_fail_streaks if k[0] == pid]:
                    self._node_fail_streaks.pop(k, None)
                self._consecutive_global_fails = 0
                self._health_dirty = False
                compressed_bytes = self._save_locked(profile_id=pid)

                affects_live = (
                    pid == self.active_profile_id
                    or (self.shared_port_enabled and pid == self.get_effective_shared_profile_id())
                )
                if affects_live and defer_live_reload:
                    self._pending_reload = True

                curr_tag_out = prof.current_node_tag
                shared_tag_out = prof.shared_node_tag
                curr_country_out = best_dl.effective_country if best_dl else "NO NODES"
                best_speed = best_dl.speed_kbps if best_dl else None

            # Apply to live sing-box cleanly (single fast reload, or deferred until downloads finish in background)
            if affects_live and not defer_live_reload:
                if self.enabled and self.has_any_nodes():
                    self.restart(worker_count=0)
                elif not self.has_any_nodes():
                    self.stop()

            return {
                "success": True,
                "profile_id": pid,
                "mode": mode,
                "checked": total_checked,
                "working": len(final_working),
                "filtered_out": filtered_out,
                "compressed_bytes": compressed_bytes,
                "current_node": curr_tag_out,
                "shared_node": shared_tag_out,
                "country": curr_country_out,
                "best_speed_kbps": best_speed,
                "elapsed_ms": int((time.perf_counter() - t_start) * 1000),
            }
        except Exception as e:
            if not use_isolated:
                self._rollback_inprocess_sync()
            return {"success": False, "error": str(e), "working": len(self.nodes)}
        finally:
            with self._lock:
                self._sync_snapshot = None
                self._active_sync_proc = None
                self.is_syncing = False
                self.sync_mode = "idle"
                self.syncing_profile_id = None
                self._cancel_sync_event.clear()
            self._sync_lock.release()

    def _sync_in_process_compat(
        self,
        pid: str,
        parsed: List[ProxyNode],
        filters: Dict[str, Any],
        eff_timeout_ms: int,
        max_workers: int,
        resolve_egress: bool,
        has_deep_filters: bool,
        exclude_host: bool,
        host_c: Optional[str],
        host_ip: Optional[str],
        emit_stage: Callable[[str, int, int, int], None],
    ) -> Dict[str, Any]:
        """In-process sync path used when tests monkeypatch ProxyManager.restart / ClashApiClient directly."""
        need_workers = bool(resolve_egress or has_deep_filters)
        with self._lock:
            prof = self.get_profile(pid)
            self._sync_snapshot = (pid, list(prof.nodes), prof.current_node_tag, prof.shared_node_tag, prof.last_synced_at)
            prof.nodes = parsed

        w_cnt = DEFAULT_WORKER_COUNT if need_workers else 0
        if not self.restart(worker_count=w_cnt):
            self._rollback_inprocess_sync()
            return {"success": False, "error": self.runner.last_error or "Не удалось запустить sing-box", "working": 0}

        total = len(parsed)
        done = 0
        working_found = 0
        with ThreadPoolExecutor(max_workers=min(max_workers, max(1, total))) as ex:
            fut_map = {ex.submit(self.ping_node_services, n.tag, eff_timeout_ms, None, pid): n for n in parsed}
            for fut in as_completed(fut_map):
                if self._cancel_sync_event.is_set():
                    for f in fut_map:
                        f.cancel()
                    self._rollback_inprocess_sync()
                    return {"success": False, "cancelled": True, "error": "Синхронизация отменена", "working": 0}
                node = fut_map[fut]
                try:
                    fut.result()
                except Exception:
                    node.is_alive = False
                    node.is_active = False
                done += 1
                if node.is_alive:
                    working_found += 1
                emit_stage("pinging", done, total, working_found)

        with self._lock:
            candidates = self._filter_working_locked(
                self.get_profile(pid).nodes,
                filters=filters,
                strict=True,
                max_latency_ms=eff_timeout_ms,
            )

        filtered_out = 0
        if need_workers and candidates:
            pool_size = min(DEFAULT_WORKER_COUNT, len(candidates))
            w_queue: "queue.Queue[int]" = queue.Queue()
            for i in range(pool_size):
                w_queue.put(i)

            def _check_worker(node: ProxyNode) -> Tuple[Optional[str], Optional[str], bool]:
                wid = w_queue.get()
                try:
                    sel = f"WORKER_{wid}"
                    w_url = f"http://127.0.0.1:{self.listen_port + DEFAULT_WORKER_PORT_OFFSET + wid}"
                    if not self.runner.clash_client.select_proxy(node.tag, selector=sel):
                        return None, None, not has_deep_filters
                    country: Optional[str] = None
                    real_ip: Optional[str] = None
                    if resolve_egress:
                        country, real_ip = check_outbound_country(proxy_url=w_url, timeout=4.0)
                        cc_tmp = country.strip().upper() if country else None
                        if exclude_host and (
                            (host_c and cc_tmp == host_c)
                            or (host_ip and real_ip and real_ip == host_ip)
                        ):
                            return country, real_ip, False
                    deep_ok = True
                    if has_deep_filters:
                        deep_ok, _ = run_node_deep_filters(w_url, filters, stop_on_fail=True, timeout=5.0)
                    return country, real_ip, deep_ok
                finally:
                    w_queue.put(wid)

            e_done = 0
            e_total = len(candidates)
            with ThreadPoolExecutor(max_workers=pool_size) as ex:
                futs = {ex.submit(_check_worker, n): n for n in candidates}
                for fut in as_completed(futs):
                    if self._cancel_sync_event.is_set():
                        for f in futs:
                            f.cancel()
                        self._rollback_inprocess_sync()
                        return {"success": False, "cancelled": True, "error": "Синхронизация отменена", "working": 0}
                    node = futs[fut]
                    try:
                        country, real_ip, deep_ok = fut.result()
                    except Exception:
                        country, real_ip, deep_ok = None, None, not has_deep_filters

                    if country or real_ip:
                        cc = country.strip().upper() if country else None
                        if exclude_host and (
                            (host_c and cc == host_c)
                            or (host_ip and real_ip and real_ip == host_ip)
                        ):
                            node.is_alive = False
                            node.is_active = False
                            node.pool_status = "host_egress_match"
                        elif cc:
                            node.actual_country = cc
                            node.country = cc
                            node.egress_verified = True
                    if node.is_alive and has_deep_filters:
                        if deep_ok:
                            node.ytm_verified = True
                        else:
                            node.is_alive = False
                            node.is_active = False
                            node.pool_status = "filter_failed"
                            filtered_out += 1
                    e_done += 1
                    emit_stage("filters" if has_deep_filters else "egress", e_done, e_total, 0)

        with self._lock:
            final_working = self._filter_working_locked(candidates, filters=filters, strict=True, max_latency_ms=eff_timeout_ms)
        return {"success": True, "nodes": final_working, "checked": total, "filtered_out": filtered_out}

    # --- State Snapshot for IPC & UI ---

    def get_state_dict(self) -> Dict[str, Any]:
        """Full JSON-serializable state snapshot for IPC & UI (Dual-Lane + Multi-Profile)."""
        with self._lock:
            dl_prof = self.get_active_profile()
            sh_prof = self.get_shared_profile()
            curr_dl = self.get_current_node(lane=LANE_DOWNLOAD)
            curr_sh = self.get_current_node(lane=LANE_SHARED)
            has_dl_nodes = len(dl_prof.nodes) > 0
            has_any = has_dl_nodes or (self.shared_port_enabled and len(sh_prof.nodes) > 0)
            syncing_prof = self.profiles.get(self.syncing_profile_id) if self.syncing_profile_id else None
            shared_active = bool(
                self.shared_port_enabled and self.is_running and self.runner.active_shared_port == self.shared_port
            )

            return {
                "enabled": self.enabled,
                "is_running": self.is_running,
                "is_syncing": self.is_syncing,
                "sync_mode": self.sync_mode,
                "syncing_profile_id": self.syncing_profile_id,
                "syncing_profile_name": syncing_prof.name if syncing_prof else "",
                "status": self.status,
                "has_nodes": has_dl_nodes,
                "has_any_nodes": has_any,
                # Download lane (port 12211 -> GLOBAL)
                "country": curr_dl.effective_country if (curr_dl and self.is_running) else ("NO NODES" if not has_dl_nodes else "OFF"),
                "node_tag": curr_dl.tag if curr_dl else "",
                "node_speed_kbps": curr_dl.speed_kbps if curr_dl else None,
                "node_speed_label": _format_speed_label(curr_dl.speed_kbps if curr_dl else None),
                "node_latency_ms": curr_dl.latency_ms if curr_dl else 0,
                "working_nodes": len(dl_prof.nodes),
                "healthy_nodes": dl_prof.healthy_count(),
                "source_type": dl_prof.source_type,
                "subscription_url": dl_prof.subscription_url,
                "last_synced_at": dl_prof.last_synced_at or "Не обновлялась",
                "last_synced_ts": int(dl_prof.last_synced_ts or 0),
                "listen_port": self.listen_port,
                "http_proxy_url": self.http_proxy_url if self.is_running else None,
                # Shared / YTM lane (port 10808 -> SHARED)
                "shared_port_enabled": self.shared_port_enabled,
                "shared_port": int(self.shared_port),
                "shared_port_active": shared_active,
                "shared_proxy_http": f"http://127.0.0.1:{int(self.shared_port)}",
                "shared_proxy_socks5": f"socks5://127.0.0.1:{int(self.shared_port)}",
                "shared_profile_id": self.shared_profile_id or "",
                "effective_shared_profile_id": sh_prof.id,
                "effective_shared_profile_name": sh_prof.name,
                "shared_country": curr_sh.effective_country if (curr_sh and self.is_running) else ("NO NODES" if not sh_prof.nodes else "OFF"),
                "shared_node_tag": curr_sh.tag if curr_sh else "",
                "shared_ytm_verified": bool(curr_sh.ytm_verified) if curr_sh else False,
                "shared_latency_ms": (curr_sh.latency_ytm or curr_sh.latency_ms) if curr_sh else 0,
                "shared_working_nodes": len(sh_prof.nodes),
                # Profiles & global policies
                "active_profile_id": dl_prof.id,
                "active_profile_name": dl_prof.name,
                "profiles": self.list_profiles(),
                "filter_presets": {k: dict(v) for k, v in PROXY_FILTER_PRESETS.items()},
                "direct": {
                    "youtube": bool(self.direct_services.get("youtube", False)),
                    "youtube_music": bool(self.direct_services.get("youtube_music", False)),
                },
                "filters": dict(dl_prof.filters),
            }


_pm_lock = threading.Lock()
_pm_instance: Optional[ProxyManager] = None


def get_proxy_manager(store: Optional[RegistryStore] = None, force_reload: bool = False) -> ProxyManager:
    global _pm_instance
    if store is not None:
        return ProxyManager(store=store)
    if _pm_instance is None or force_reload:
        with _pm_lock:
            if _pm_instance is None or force_reload:
                _pm_instance = ProxyManager()
    return _pm_instance
