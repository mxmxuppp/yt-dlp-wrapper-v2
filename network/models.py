# -*- coding: utf-8 -*-
"""
network/models.py
Proxy node models and Cloudflare/Anycast filters (YouTube & YouTube Music only).
Includes ultra-compact serialization (to_compact_dict / from_compact_dict) to store
only working nodes with minimal footprint in Windows Registry.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from typing import Optional, Dict, Any, List

CLOUDFLARE_IPV4_NETWORKS = [
    ipaddress.ip_network("173.245.48.0/20"),
    ipaddress.ip_network("103.21.244.0/22"),
    ipaddress.ip_network("103.22.200.0/22"),
    ipaddress.ip_network("103.31.4.0/22"),
    ipaddress.ip_network("141.101.64.0/18"),
    ipaddress.ip_network("108.162.192.0/18"),
    ipaddress.ip_network("190.93.240.0/20"),
    ipaddress.ip_network("188.114.96.0/20"),
    ipaddress.ip_network("197.234.240.0/22"),
    ipaddress.ip_network("198.41.128.0/17"),
    ipaddress.ip_network("162.158.0.0/15"),
    ipaddress.ip_network("104.16.0.0/12"),
    ipaddress.ip_network("172.64.0.0/13"),
    ipaddress.ip_network("131.0.72.0/22"),
]

CLOUDFLARE_IPV6_NETWORKS = [
    ipaddress.ip_network("2400:cb00::/32"),
    ipaddress.ip_network("2606:4700::/32"),
    ipaddress.ip_network("2803:f800::/32"),
    ipaddress.ip_network("2405:b500::/32"),
    ipaddress.ip_network("2405:8100::/32"),
    ipaddress.ip_network("2a06:98c0::/29"),
    ipaddress.ip_network("2c0f:f248::/32"),
]

CLOUDFLARE_ANYCAST_KEYWORDS = (
    "cloudflare",
    "workers.dev",
    "pages.dev",
    "trycloudflare",
    "ccwu.cc",
    "cf-ipfs.com",
    "cloudflare-dns.com",
    "anycast",
    "fastly",
    "cloudfront",
)


def is_ip_in_cloudflare(ip_str: Optional[str]) -> bool:
    if not ip_str:
        return False
    ip_raw = ip_str.strip()
    if "[" in ip_raw and "]" in ip_raw:
        clean = ip_raw.split("[", 1)[1].split("]", 1)[0].strip()
    elif ip_raw.count(":") == 1:
        clean = ip_raw.split(":", 1)[0].strip()
    else:
        clean = ip_raw.strip("[] ")
    try:
        addr = ipaddress.ip_address(clean)
        if addr.version == 4:
            return any(addr in net for net in CLOUDFLARE_IPV4_NETWORKS)
        return any(addr in net for net in CLOUDFLARE_IPV6_NETWORKS)
    except ValueError:
        return False


def is_cloudflare_or_anycast(node: "ProxyNode", real_ip: Optional[str] = None) -> bool:
    if is_ip_in_cloudflare(node.server) or is_ip_in_cloudflare(node.ip):
        return True
    if real_ip and is_ip_in_cloudflare(real_ip):
        return True

    fields = [
        node.server or "",
        node.tag or "",
        str(node.extra.get("sni") or ""),
        str(node.extra.get("host") or ""),
        str(node.extra.get("server_name") or ""),
        str(node.extra.get("path") or ""),
    ]
    combined = " ".join(fields).lower()
    for kw in CLOUDFLARE_ANYCAST_KEYWORDS:
        if kw in combined:
            return True

    srv = (node.server or "").lower()
    if srv.startswith("cf.") or ".cf." in srv or srv.startswith("cf-"):
        return True

    sni = str(node.extra.get("sni") or "").lower()
    if sni.startswith("cf.") or ".cf." in sni or sni.startswith("cf-"):
        return True

    return False


class ProxyStatus:
    RUNNING = "running"
    STOPPED = "stopped"
    ERROR = "error"
    NO_BINARY = "no_binary"
    NO_NODES = "no_nodes"


PRIORITY_COUNTRIES: List[str] = [
    "US", "DE", "GB", "NL", "SG", "FR", "SE", "PL", "FI", "CA", "JP", "AU", "ES", "KR", "BR",
]

SAFE_REGIONS: List[str] = ["US", "NL", "GB", "CA", "SE"]


@dataclass
class ProxyNode:
    """Single proxy node (VLESS, Hysteria2, Shadowsocks, Trojan, VMess, SOCKS5, HTTP)."""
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
        if self.extra:
            clean_extra = {
                k: v for k, v in self.extra.items()
                if v not in (None, "", False) and k != "raw_outbound"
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
        services = []
        if ly is not None:
            services.append("youtube")
        if lm is not None:
            services.append("youtube_music")
        if not services:
            services = ["youtube", "youtube_music"]
        return cls(
            tag=str(d.get("t", "")),
            type=str(d.get("y", "socks5")).lower(),
            server=str(d.get("s", "")),
            server_port=int(d.get("p", 0)),
            country=c,
            actual_country=c if c != "XX" else None,
            username=d.get("u"),
            password=d.get("w"),
            latency_yt=int(ly) if ly is not None else None,
            latency_ytm=int(lm) if lm is not None else None,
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
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ProxyNode":
        tag = data.get("tag") or data.get("name") or f"Node-{data.get('server')}:{data.get('server_port')}"
        return cls(
            tag=str(tag),
            type=str(data.get("type", "socks5")).lower(),
            server=str(data.get("server", "")),
            server_port=int(data.get("server_port") or data.get("port", 1080)),
            country=str(data.get("country", "XX")).upper(),
            actual_country=str(data.get("actual_country")).upper() if data.get("actual_country") else None,
            ip=data.get("ip"),
            username=data.get("username"),
            password=data.get("password"),
            latency_yt=data.get("latency_yt"),
            latency_ytm=data.get("latency_ytm"),
            available_services=[s for s in data.get("available_services", []) if s in ("youtube", "youtube_music")],
            is_alive=bool(data.get("is_alive", True)),
            is_active=bool(data.get("is_active", True)),
            extra=data.get("extra") if isinstance(data.get("extra"), dict) else {},
        )
