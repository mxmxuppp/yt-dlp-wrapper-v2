# -*- coding: utf-8 -*-
"""
network/models.py
Proxy node and multi-profile models (YouTube & YouTube Music).
Includes ultra-compact serialization (to_compact_dict / from_compact_dict) to store
verified working nodes with speed/YTM metrics in minimal Windows Registry footprint.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, Dict, Any, List

from core.config import DEFAULT_SUBSCRIPTION_URL, DEFAULT_PROXY_FILTERS, normalize_proxy_filters


class ProxyStatus:
    RUNNING = "running"
    STOPPED = "stopped"
    ERROR = "error"
    NO_BINARY = "no_binary"
    NO_NODES = "no_nodes"


PRIORITY_COUNTRIES: List[str] = [
    "NL", "DE", "FI", "SE", "GB", "CH", "FR", "PL", "AT", "NO", "US", "CA", "SG", "JP", "ES", "KR", "AU", "BR",
]

SAFE_REGIONS: List[str] = [
    "US", "NL", "DE", "GB", "CA", "SE", "CH", "FI", "FR", "PL", "AT", "NO",
]

DEFAULT_PROFILE_ID = "default"
DEFAULT_PROFILE_NAME = "Основной"
DEFAULT_REFRESH_INTERVAL_MIN = 45
MIN_REFRESH_INTERVAL_MIN = 10
MAX_REFRESH_INTERVAL_MIN = 720


@dataclass
class ProxyNode:
    """Single proxy node (VLESS, Hysteria2, TUIC, Shadowsocks, Trojan, VMess, SOCKS5, HTTP)."""
    tag: str
    type: str
    server: str
    server_port: int
    country: str = "XX"
    actual_country: Optional[str] = None
    ip: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    latency_yt: Optional[int] = None
    latency_ytm: Optional[int] = None
    speed_kbps: Optional[int] = None
    ytm_verified: bool = False
    egress_verified: bool = False
    fail_count: int = 0
    last_ok_ts: int = 0
    available_services: List[str] = field(default_factory=list)
    is_alive: bool = True
    is_active: bool = True
    extra: Dict[str, Any] = field(default_factory=dict)
    pool_status: str = "available"

    def __post_init__(self) -> None:
        if self.extra is None:
            self.extra = {}
        if self.available_services is None:
            self.available_services = []
        if self.tag:
            self.tag = self.tag.replace("/", "-").replace("\\", "-").strip()

    @property
    def effective_country(self) -> str:
        return (self.actual_country or self.country or "XX").upper()

    @property
    def latency_ms(self) -> int:
        lats = [l for l in (self.latency_yt, self.latency_ytm) if l is not None and l > 0]
        return min(lats) if lats else 0

    @property
    def endpoint_key(self) -> str:
        """Canonical deduplication key for identical proxy endpoints."""
        cred = (
            self.username
            or str(self.extra.get("uuid") or "")
            or self.password
            or str(self.extra.get("password") or "")
        )
        path = str(self.extra.get("path") or "")
        return f"{self.type.lower()}:{(self.server or '').lower()}:{int(self.server_port)}:{cred}:{path}"

    def download_score(self) -> float:
        """
        Higher is better for high-speed downloads (port 12211):
        - Heavily weights real measured CDN throughput (speed_kbps).
        - Uses low latency as a secondary signal (and primary fallback when speed is unmeasured).
        - Penalizes quarantined or error-prone nodes without artificial country lockouts.
        """
        if not (self.is_alive and self.is_active) or self.pool_status == "filter_failed":
            return -1e9
        lat = float(self.latency_yt or self.latency_ms or 1500)
        lat_score = max(0.0, 1500.0 - lat) * 0.4
        if self.speed_kbps is not None and self.speed_kbps > 0:
            # 1 MB/s (1024 KB/s) ~ +1024 points; dominates pure ping so 25 MB/s node beats 100 KB/s low-ping node
            base = float(self.speed_kbps) + lat_score
        else:
            # Unmeasured speed: rank cleanly by latency, slightly below verified fast nodes
            base = max(10.0, 2000.0 - lat) * 0.65
        if self.pool_status == "quarantine":
            base -= 50000.0
        base -= float(self.fail_count) * 400.0
        return base

    def ytm_score(self) -> float:
        """
        Higher is better for stable YouTube Music streaming (port 10808):
        - Strongly prefers nodes that passed deep YTM/403 verification and have YTM service healthy.
        - Prefers verified non-host regions, low YTM latency, and zero recent failures.
        """
        if not (self.is_alive and self.is_active) or self.pool_status == "filter_failed":
            return -1e9
        score = 0.0
        if self.ytm_verified:
            score += 5000.0
        if "youtube_music" in self.available_services:
            score += 2000.0
        if self.egress_verified and self.effective_country != "XX":
            score += 400.0
        if self.effective_country in SAFE_REGIONS:
            score += 150.0
        lat = float(self.latency_ytm or self.latency_ms or 1500)
        score += max(0.0, 2000.0 - lat)
        if self.speed_kbps is not None and self.speed_kbps > 0:
            # Mild bandwidth bonus so YTM audio streams buffer instantly (capped so stability still leads)
            score += min(600.0, float(self.speed_kbps) * 0.15)
        if self.pool_status == "quarantine":
            score -= 50000.0
        score -= float(self.fail_count) * 600.0
        return score

    def to_compact_dict(self) -> Dict[str, Any]:
        """Minimal representation for zlib-compressed Registry storage (working nodes only)."""
        c = self.effective_country
        d: Dict[str, Any] = {
            "t": self.tag,
            "y": self.type,
            "s": self.server,
            "p": int(self.server_port),
            "c": c,
        }
        if self.username:
            d["u"] = self.username
        if self.password:
            d["w"] = self.password
        if self.latency_yt is not None:
            d["ly"] = int(self.latency_yt)
        if self.latency_ytm is not None:
            d["lm"] = int(self.latency_ytm)
        if self.speed_kbps is not None and self.speed_kbps > 0:
            d["sp"] = int(self.speed_kbps)
        if self.ytm_verified:
            d["yv"] = 1
        if self.egress_verified or (self.actual_country and self.actual_country != "XX"):
            d["ev"] = 1
        else:
            d["ev"] = 0
        if self.last_ok_ts > 0:
            d["ok"] = int(self.last_ok_ts)
        if self.extra:
            clean_extra = {
                k: v for k, v in self.extra.items()
                if v is not None and v is not False and v != "" and v != [] and k != "raw_outbound"
            }
            if clean_extra:
                d["e"] = clean_extra
        return d

    @classmethod
    def from_compact_dict(cls, d: Dict[str, Any]) -> "ProxyNode":
        """Restores verified working ProxyNode from compact Registry entry."""
        if "tag" in d or "server" in d:
            return cls.from_dict(d)
        c = str(d.get("c", "XX")).upper()
        ly = d.get("ly")
        lm = d.get("lm")
        sp = d.get("sp")
        services = []
        if ly is not None:
            services.append("youtube")
        if lm is not None:
            services.append("youtube_music")
        if not services:
            services = ["youtube", "youtube_music"]
        # Legacy compact dicts without "ev" treated non-XX "c" as actual_country
        has_ev = "ev" in d
        egress_verified = bool(d.get("ev")) if has_ev else (c != "XX")
        actual_c = c if (egress_verified and c != "XX") else None
        return cls(
            tag=str(d.get("t", "")),
            type=str(d.get("y", "socks5")).lower(),
            server=str(d.get("s", "")),
            server_port=int(d.get("p", 0)),
            country=c,
            actual_country=actual_c,
            username=d.get("u"),
            password=d.get("w"),
            latency_yt=int(ly) if ly is not None else None,
            latency_ytm=int(lm) if lm is not None else None,
            speed_kbps=int(sp) if (sp is not None and int(sp) > 0) else None,
            ytm_verified=bool(d.get("yv", False)),
            egress_verified=egress_verified,
            last_ok_ts=int(d.get("ok") or 0),
            available_services=services,
            is_alive=True,
            is_active=True,
            extra=d.get("e") if isinstance(d.get("e"), dict) else {},
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tag": self.tag,
            "type": self.type,
            "server": self.server,
            "server_port": self.server_port,
            "country": self.country.upper(),
            "actual_country": self.actual_country.upper() if self.actual_country else None,
            "is_alive": self.is_alive,
            "is_active": self.is_active,
            "available_services": list(self.available_services),
            "latency_yt": self.latency_yt,
            "latency_ytm": self.latency_ytm,
            "speed_kbps": self.speed_kbps,
            "ytm_verified": self.ytm_verified,
            "egress_verified": self.egress_verified,
            "pool_status": self.pool_status,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ProxyNode":
        tag = data.get("tag") or data.get("name") or f"Node-{data.get('server')}:{data.get('server_port')}"
        sp_raw = data.get("speed_kbps")
        actual_c = str(data.get("actual_country")).upper() if data.get("actual_country") else None
        return cls(
            tag=str(tag),
            type=str(data.get("type", "socks5")).lower(),
            server=str(data.get("server", "")),
            server_port=int(data.get("server_port") or data.get("port", 1080)),
            country=str(data.get("country", "XX")).upper(),
            actual_country=actual_c,
            ip=data.get("ip"),
            username=data.get("username"),
            password=data.get("password"),
            latency_yt=data.get("latency_yt"),
            latency_ytm=data.get("latency_ytm"),
            speed_kbps=int(sp_raw) if (sp_raw is not None and int(sp_raw) > 0) else None,
            ytm_verified=bool(data.get("ytm_verified", False)),
            egress_verified=bool(data.get("egress_verified", bool(actual_c))),
            fail_count=int(data.get("fail_count") or 0),
            last_ok_ts=int(data.get("last_ok_ts") or 0),
            available_services=[s for s in data.get("available_services", []) if s in ("youtube", "youtube_music")],
            is_alive=bool(data.get("is_alive", True)),
            is_active=bool(data.get("is_active", True)),
            extra=data.get("extra") if isinstance(data.get("extra"), dict) else {},
            pool_status=str(data.get("pool_status") or "available"),
        )


@dataclass
class ProxyProfile:
    """Self-contained proxy profile with its own source, filters, node pool, and refresh schedule."""
    id: str = DEFAULT_PROFILE_ID
    name: str = DEFAULT_PROFILE_NAME
    source_type: str = "url"  # "url" | "custom"
    subscription_url: str = DEFAULT_SUBSCRIPTION_URL
    filters: Dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_PROXY_FILTERS))
    nodes: List[ProxyNode] = field(default_factory=list)
    current_node_tag: Optional[str] = None
    shared_node_tag: Optional[str] = None
    last_synced_at: Optional[str] = None
    last_synced_ts: int = 0
    etag: str = ""
    last_modified: str = ""
    auto_refresh: bool = True
    refresh_interval_min: int = DEFAULT_REFRESH_INTERVAL_MIN

    def __post_init__(self) -> None:
        self.id = str(self.id or DEFAULT_PROFILE_ID).strip()
        self.name = str(self.name or self.id).strip() or DEFAULT_PROFILE_NAME
        self.source_type = self.source_type.lower() if self.source_type.lower() in ("url", "custom") else "url"
        if not self.subscription_url:
            self.subscription_url = DEFAULT_SUBSCRIPTION_URL
        self.filters = normalize_proxy_filters(self.filters)
        self.refresh_interval_min = max(
            MIN_REFRESH_INTERVAL_MIN,
            min(MAX_REFRESH_INTERVAL_MIN, int(self.refresh_interval_min or DEFAULT_REFRESH_INTERVAL_MIN)),
        )

    def healthy_count(self) -> int:
        return sum(
            1 for n in self.nodes
            if n.is_alive and n.is_active and n.pool_status not in ("quarantine", "filter_failed")
        )

    def ytm_clean_count(self) -> int:
        return sum(
            1 for n in self.nodes
            if n.is_alive and n.is_active and n.pool_status not in ("quarantine", "filter_failed") and n.ytm_verified
        )

    def best_speed_kbps(self) -> int:
        speeds = [
            int(n.speed_kbps) for n in self.nodes
            if n.is_alive and n.is_active and n.pool_status != "quarantine" and n.speed_kbps
        ]
        return max(speeds) if speeds else 0

    def to_meta_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "source_type": self.source_type,
            "subscription_url": self.subscription_url,
            "filters": dict(self.filters),
            "current_node_tag": self.current_node_tag or "",
            "shared_node_tag": self.shared_node_tag or "",
            "last_synced_at": self.last_synced_at or "",
            "last_synced_ts": int(self.last_synced_ts or 0),
            "etag": self.etag or "",
            "last_modified": self.last_modified or "",
            "auto_refresh": bool(self.auto_refresh),
            "refresh_interval_min": int(self.refresh_interval_min),
        }

    @classmethod
    def from_meta_dict(cls, data: Dict[str, Any], nodes: Optional[List[ProxyNode]] = None) -> "ProxyProfile":
        return cls(
            id=str(data.get("id") or DEFAULT_PROFILE_ID),
            name=str(data.get("name") or data.get("id") or DEFAULT_PROFILE_NAME),
            source_type=str(data.get("source_type") or "url"),
            subscription_url=str(data.get("subscription_url") or DEFAULT_SUBSCRIPTION_URL),
            filters=normalize_proxy_filters(data.get("filters")),
            nodes=list(nodes or []),
            current_node_tag=str(data.get("current_node_tag") or "") or None,
            shared_node_tag=str(data.get("shared_node_tag") or "") or None,
            last_synced_at=str(data.get("last_synced_at") or "") or None,
            last_synced_ts=int(data.get("last_synced_ts") or 0),
            etag=str(data.get("etag") or ""),
            last_modified=str(data.get("last_modified") or ""),
            auto_refresh=bool(data.get("auto_refresh", True)),
            refresh_interval_min=int(data.get("refresh_interval_min") or DEFAULT_REFRESH_INTERVAL_MIN),
        )

    def to_summary_dict(
        self,
        is_download: bool = False,
        is_shared: bool = False,
        is_active: bool = False,
        is_syncing: bool = False,
    ) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "source_type": self.source_type,
            "subscription_url": self.subscription_url,
            "working_nodes": len(self.nodes),
            "healthy_nodes": self.healthy_count(),
            "ytm_clean_nodes": self.ytm_clean_count(),
            "best_speed_kbps": self.best_speed_kbps(),
            "last_synced_at": self.last_synced_at or "Не обновлялась",
            "last_synced_ts": int(self.last_synced_ts or 0),
            "auto_refresh": bool(self.auto_refresh),
            "refresh_interval_min": int(self.refresh_interval_min),
            "filters": dict(self.filters),
            "is_active": bool(is_active),
            "is_download": bool(is_download),
            "is_shared": bool(is_shared),
            "is_syncing": bool(is_syncing),
        }
