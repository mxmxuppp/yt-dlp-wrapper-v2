# -*- coding: utf-8 -*-
"""
network/proxy_manager.py
Single-owner ProxyManager (lives inside Resident Daemon):
- Backed strictly by Windows Registry (HKCU\\Software\\yt-dlp-wrapper\\Proxy).
- Stores ONLY verified working nodes (YouTube + YouTube Music, non-Cloudflare, non-host egress),
  serialized in ultra-compact JSON + zlib level 9 REG_BINARY.
- Never creates fake 127.0.0.1:1080/1081 default nodes (honest NO_NODES / OFF status).
- Uses 1 mixed port in idle mode, opens 8 worker ports only during subscription sync.
- Transactional in-memory rollback on sync cancellation or failure (no temp files on disk).
"""

from __future__ import annotations

import time
import json
import queue
import datetime
import ipaddress
import threading
import urllib.error
import urllib.request
from typing import List, Dict, Any, Optional, Tuple, Set, Callable
from concurrent.futures import ThreadPoolExecutor, as_completed

from core.registry_store import RegistryStore, get_registry_store
from core.config import DEFAULT_SUBSCRIPTION_URL, normalize_service_name
from .models import (
    ProxyNode,
    ProxyStatus,
    PRIORITY_COUNTRIES,
    SAFE_REGIONS,
    is_cloudflare_or_anycast,
    is_ip_in_cloudflare,
)
from .singbox_runner import SingboxRunner, is_port_in_use
from .singbox_config import (
    DEFAULT_LISTEN_PORT,
    DEFAULT_SHARED_PORT,
    DEFAULT_CLASH_API_PORT,
    DEFAULT_WORKER_COUNT,
    DEFAULT_WORKER_PORT_OFFSET,
    get_safe_node_tag,
    is_valid_shared_port,
)
from .subscription import fetch_subscription_text, parse_nodes_universal

PROXY_SECTION = "Proxy"
DEFAULT_SUB_URL = DEFAULT_SUBSCRIPTION_URL
MAX_NODE_LATENCY_MS = 800           # admission cap during full subscription sync
HEALTH_PROBE_MAX_LATENCY_MS = 1500  # background health hysteresis cap (avoids cold-TLS false timeouts)
HEALTH_EVICT_FAIL_STREAK = 4        # consecutive probe failures required before permanent eviction
HEALTH_OFFLINE_STREAK = 5
ACTIVE_NEXT_CHECK_INTERVAL = 60.0   # re-verify active node YTM /next cleanliness at most once/min

YTM_NEXT_PROBE_URL = "https://music.youtube.com/youtubei/v1/next?prettyPrint=false&alt=json"
YTM_NEXT_PROBE_BODY = json.dumps({
    "context": {
        "client": {
            "clientName": "WEB_REMIX",
            "clientVersion": "1.20260707.12.00",
            "hl": "en",
            "gl": "US",
        }
    },
    "videoId": "dQw4w9WgXcQ",
}).encode("utf-8")

GOOGLE_SW_DATA_URLS = [
    "https://www.youtube.com/sw.js_data",
    "https://music.youtube.com/sw.js_data",
]

CLOUDFLARE_TRACE_URLS = [
    "https://cloudflare.com/cdn-cgi/trace",
    "https://1.1.1.1/cdn-cgi/trace",
    "http://cloudflare.com/cdn-cgi/trace",
    "http://1.1.1.1/cdn-cgi/trace",
    "https://1.0.0.1/cdn-cgi/trace",
    "http://1.0.0.1/cdn-cgi/trace",
]

AWS_CHECKIP_URLS = [
    "https://checkip.amazonaws.com",
    "http://checkip.amazonaws.com",
]


def parse_plain_ip(text: str) -> Optional[str]:
    """Validates and extracts a plain IPv4/IPv6 string (e.g. from checkip.amazonaws.com)."""
    if not text:
        return None
    for line in text.splitlines():
        cand = line.strip()
        if not cand:
            continue
        try:
            return str(ipaddress.ip_address(cand))
        except ValueError:
            continue
    return None


def parse_google_sw_data(text: str) -> Tuple[Optional[str], Optional[str]]:
    """
    Parses Google/YouTube's perceived country code and egress IP from /sw.js_data:
    )]}'\\n\\n[["yt.sw.adr",null,[[["en","NL",null,"1.2.3.4",...]]]]
    """
    if not text:
        return None, None
    idx = text.find("[[")
    if idx == -1:
        return None, None
    try:
        arr = json.loads(text[idx:])
        inner = arr[0][2][0][0]
        if not isinstance(inner, list):
            return None, None
        country = None
        ip = None
        if len(inner) > 1 and isinstance(inner[1], str):
            c = inner[1].strip().upper()
            if len(c) == 2 and c.isalpha():
                country = c
        if len(inner) > 3 and isinstance(inner[3], str):
            ip = parse_plain_ip(inner[3])
        return country, ip
    except Exception:
        return None, None


def parse_cloudflare_trace(text: str) -> Tuple[Optional[str], Optional[str]]:
    country = None
    ip = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("loc="):
            c = line[4:].strip().upper()
            if len(c) == 2 and c.isalpha():
                country = c
        elif line.startswith("ip="):
            val = parse_plain_ip(line[3:].strip())
            if val:
                ip = val
    return country, ip


def check_outbound_country(
    proxy_url: Optional[str] = f"http://127.0.0.1:{DEFAULT_LISTEN_PORT}",
    timeout: float = 3.5,
    service_offset: int = 0,
    max_retries: int = 2,
) -> Tuple[Optional[str], Optional[str]]:
    """
    Resolves outbound (country, egress_ip) using:
    1. Google/YouTube (/sw.js_data) — true country & IP as seen by Google/YouTube itself.
    2. Cloudflare (/cdn-cgi/trace) — fast fallback for country & IP.
    3. Amazon AWS (checkip.amazonaws.com) — reliable fallback for egress IP.
    """
    handlers = []
    if proxy_url:
        handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
    opener = urllib.request.build_opener(*handlers)
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

    country: Optional[str] = None
    ip: Optional[str] = None

    # 1. Primary: Google / YouTube view (gives both country & egress IP)
    for url in GOOGLE_SW_DATA_URLS:
        try:
            req = urllib.request.Request(url, headers=headers)
            with opener.open(req, timeout=timeout) as resp:
                raw_text = resp.read(32768).decode("utf-8", errors="replace")
                g_country, g_ip = parse_google_sw_data(raw_text)
                if g_country and not country:
                    country = g_country
                if g_ip and not ip:
                    ip = g_ip
                if country and ip:
                    return country, ip
        except Exception:
            continue

    # 2. Fallback: Cloudflare trace (country + IP)
    if not country or not ip:
        urls = list(CLOUDFLARE_TRACE_URLS)
        if service_offset:
            off = service_offset % len(urls)
            urls = urls[off:] + urls[:off]
        urls = urls[:max(1, max_retries)]

        for url in urls:
            try:
                req = urllib.request.Request(url, headers=headers)
                with opener.open(req, timeout=timeout) as resp:
                    raw_text = resp.read(4096).decode("utf-8", errors="replace")
                    cf_country, cf_ip = parse_cloudflare_trace(raw_text)
                    if cf_country and not country:
                        country = cf_country
                    if cf_ip and not ip:
                        ip = cf_ip
                    if country and ip:
                        return country, ip
            except Exception:
                continue

    # 3. Fallback: Amazon AWS checkip (egress IP)
    if not ip:
        for url in AWS_CHECKIP_URLS:
            try:
                req = urllib.request.Request(url, headers=headers)
                with opener.open(req, timeout=timeout) as resp:
                    raw_text = resp.read(256).decode("utf-8", errors="replace")
                    aws_ip = parse_plain_ip(raw_text)
                    if aws_ip:
                        ip = aws_ip
                        break
            except Exception:
                continue

    return country, ip


def check_ytm_next_clean(
    proxy_url: Optional[str] = f"http://127.0.0.1:{DEFAULT_LISTEN_PORT}",
    timeout: float = 8.5,
) -> Optional[bool]:
    """
    Verifies that a proxy node's egress IP is NOT hit by Google Sorry / anti-bot 403/429
    on YouTube Music's /youtubei/v1/next endpoint (generate_204 passes even on banned IPs).
    Note: Google Sorry frequently tarpit-delays 403 responses by ~6-7s, so default timeout is 8.5s
    (clean nodes still return 200 JSON in ~0.3-1.5s).
    Returns:
      - True:  HTTP 200 with JSON response (clean IP for YTM queue/next).
      - False: HTTP 403/429, HTML Sorry/captcha page, or tarpit read timeout.
      - None:  Local proxy unreachable / connection refused (inconclusive).
    """
    handlers = []
    if proxy_url:
        handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(
        YTM_NEXT_PROBE_URL,
        data=YTM_NEXT_PROBE_BODY,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
            "Origin": "https://music.youtube.com",
            "Referer": "https://music.youtube.com/",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            ctype = str(resp.headers.get("Content-Type") or "").lower()
            if "json" in ctype:
                return True
            snippet = resp.read(1024).decode("utf-8", errors="replace").lower()
            if "text/html" in ctype or "sorry" in snippet or "automated queries" in snippet or "captcha" in snippet:
                return False
            return True
    except urllib.error.HTTPError as e:
        if e.code in (403, 429):
            return False
        return None
    except TimeoutError:
        return False
    except urllib.error.URLError as e:
        if isinstance(getattr(e, "reason", None), TimeoutError):
            return False
        return None
    except Exception:
        return None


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


class ProxyManager:
    """Single-owner proxy controller backed strictly by RegistryStore."""

    def __init__(
        self,
        store: Optional[RegistryStore] = None,
        listen_port: int = DEFAULT_LISTEN_PORT,
        api_port: int = DEFAULT_CLASH_API_PORT,
        auto_start: bool = False,
    ):
        self.store = store or get_registry_store()
        self.listen_port = listen_port
        self.api_port = api_port
        self._lock = threading.RLock()
        self.runner = SingboxRunner(listen_port=self.listen_port, api_port=self.api_port)

        self.nodes: List[ProxyNode] = []
        self.current_node_tag: Optional[str] = None
        self.enabled: bool = True
        self.auto_rotate: bool = True
        self.source_type: str = "url"  # "url" | "custom"
        self.subscription_url: str = DEFAULT_SUB_URL
        self.last_synced_at: Optional[str] = None
        self.shared_port_enabled: bool = False
        self.shared_port: int = DEFAULT_SHARED_PORT
        self.direct_services: Dict[str, bool] = {"youtube": False, "youtube_music": False}

        self._host_country: Optional[str] = None
        self._host_ip: Optional[str] = None
        self.is_syncing: bool = False
        self._cancel_sync_event = threading.Event()
        self._sync_snapshot: Optional[Tuple[List[ProxyNode], Optional[str], Optional[str]]] = None
        self._node_fail_streaks: Dict[str, int] = {}
        self._consecutive_global_fails: int = 0
        self._health_dirty: bool = False
        self._last_next_check_ts: Dict[str, float] = {}

        self.load()

        if auto_start and self.enabled and self.nodes and not self.is_running:
            try:
                self.start()
            except Exception:
                pass

    # --- Properties ---

    @property
    def is_running(self) -> bool:
        return self.runner.is_running

    @property
    def status(self) -> str:
        if not self.enabled:
            return ProxyStatus.STOPPED
        if not self.nodes:
            return ProxyStatus.NO_NODES
        return self.runner.status

    @property
    def current_country(self) -> str:
        curr = self.get_current_node()
        if not curr:
            return "NO NODES" if not self.nodes else "OFF"
        return curr.effective_country

    @property
    def proxy_url(self) -> str:
        return f"socks5://127.0.0.1:{self.listen_port}"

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

    # --- Registry Load / Save (Working nodes ONLY, compressed zlib level 9) ---

    def load(self) -> None:
        with self._lock:
            self.nodes.clear()
            self.enabled = self.store.get_bool(PROXY_SECTION, "Enabled", True)
            self.current_node_tag = self.store.get_str(PROXY_SECTION, "CurrentNode", "") or None
            self.auto_rotate = self.store.get_bool(PROXY_SECTION, "AutoRotate", True)
            st = self.store.get_str(PROXY_SECTION, "SourceType", "url").lower()
            self.source_type = st if st in ("url", "custom") else "url"
            self.subscription_url = self.store.get_str(PROXY_SECTION, "SubscriptionUrl", DEFAULT_SUB_URL) or DEFAULT_SUB_URL
            self.last_synced_at = self.store.get_str(PROXY_SECTION, "LastSyncedAt", "") or None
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
            self._last_next_check_ts.clear()

            raw_nodes = self.store.get_compressed_json(PROXY_SECTION, "NodesCache", [])
            if isinstance(raw_nodes, list):
                for item in raw_nodes:
                    if isinstance(item, dict):
                        node = ProxyNode.from_compact_dict(item)
                        if not (node.server and node.server_port > 0 and not is_cloudflare_or_anycast(node)):
                            continue
                        if (node.latency_yt is not None and node.latency_yt > HEALTH_PROBE_MAX_LATENCY_MS) or (
                            node.latency_ytm is not None and node.latency_ytm > HEALTH_PROBE_MAX_LATENCY_MS
                        ):
                            continue
                        self.nodes.append(node)

            if self.nodes:
                if not self.current_node_tag or not any(n.tag == self.current_node_tag for n in self.nodes):
                    self.current_node_tag = self.nodes[0].tag
            else:
                self.current_node_tag = None

    def save(self) -> int:
        """Persists settings and ONLY verified working nodes maximally compressed."""
        with self._lock:
            return self._save_locked()

    def _save_locked(self) -> int:
        working_only = self._filter_working_locked(
            self.nodes,
            strict=False,
            max_latency_ms=HEALTH_PROBE_MAX_LATENCY_MS,
            include_quarantined=True,
        )
        compact_list = [n.to_compact_dict() for n in working_only]

        self.store.set_bool(PROXY_SECTION, "Enabled", self.enabled)
        self.store.set_str(PROXY_SECTION, "CurrentNode", self.current_node_tag or "")
        self.store.set_bool(PROXY_SECTION, "AutoRotate", self.auto_rotate)
        self.store.set_str(PROXY_SECTION, "SourceType", self.source_type)
        self.store.set_str(PROXY_SECTION, "SubscriptionUrl", self.subscription_url)
        self.store.set_str(PROXY_SECTION, "LastSyncedAt", self.last_synced_at or "")
        self.store.set_bool(PROXY_SECTION, "SharedPortEnabled", self.shared_port_enabled)
        self.store.set_int(PROXY_SECTION, "SharedPort", int(self.shared_port))
        self.store.set_json(PROXY_SECTION, "DirectServices", self.direct_services)
        return self.store.set_compressed_json(PROXY_SECTION, "NodesCache", compact_list)

    def get_custom_proxies_text(self) -> str:
        return self.store.get_compressed_text(PROXY_SECTION, "CustomProxies", "")

    def set_custom_proxies_text(self, raw_text: str) -> int:
        """Compresses and stores cleaned custom proxy list (no blank lines, comments, or duplicates)."""
        cleaned = clean_custom_proxies_text(raw_text)
        return self.store.set_compressed_text(PROXY_SECTION, "CustomProxies", cleaned)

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

    # --- Host country & filtering ---

    def get_host_country(self, force_refresh: bool = False) -> Optional[str]:
        if (self._host_country or self._host_ip) and not force_refresh:
            return self._host_country
        try:
            c, ip = check_outbound_country(proxy_url=None, timeout=3.0)
            if ip:
                self._host_ip = ip
            if c:
                self._host_country = c.strip().upper()
                return self._host_country
        except Exception:
            pass
        return self._host_country

    def _filter_working_locked(
        self,
        nodes: List[ProxyNode],
        strict: bool = True,
        max_latency_ms: Optional[int] = MAX_NODE_LATENCY_MS,
        include_quarantined: bool = False,
    ) -> List[ProxyNode]:
        host_c = self._host_country
        out: List[ProxyNode] = []
        seen_endpoints: Set[str] = set()
        for n in nodes:
            if not (n.is_alive and n.is_active):
                continue
            if n.pool_status in ("host_egress_match", "ytm_blocked"):
                continue
            if not include_quarantined and n.pool_status == "quarantine":
                continue
            if is_cloudflare_or_anycast(n):
                continue
            if host_c and (n.actual_country or "").upper() == host_c:
                continue
            if not n.available_services:
                continue
            if strict and not {"youtube", "youtube_music"}.issubset(set(n.available_services)):
                continue
            if max_latency_ms is not None:
                if n.latency_yt is not None and n.latency_yt > max_latency_ms:
                    continue
                if n.latency_ytm is not None and n.latency_ytm > max_latency_ms:
                    continue
            ep = f"{n.type}:{n.server}:{n.server_port}:{n.username or ''}"
            if ep in seen_endpoints:
                continue
            seen_endpoints.add(ep)
            out.append(n)
        return out

    def get_working_nodes(self, strict: bool = True) -> List[ProxyNode]:
        with self._lock:
            cap = MAX_NODE_LATENCY_MS if strict else HEALTH_PROBE_MAX_LATENCY_MS
            return self._filter_working_locked(self.nodes, strict=strict, max_latency_ms=cap)

    def get_node(self, tag: str) -> Optional[ProxyNode]:
        with self._lock:
            return next((n for n in self.nodes if n.tag == tag), None)

    def get_current_node(self) -> Optional[ProxyNode]:
        with self._lock:
            if not self.nodes:
                return None
            if self.current_node_tag:
                found = next((n for n in self.nodes if n.tag == self.current_node_tag), None)
                if found:
                    return found
            return self.nodes[0]

    def get_available_regions(self) -> List[str]:
        regions: List[str] = []
        with self._lock:
            for n in self.nodes:
                c = n.effective_country
                if c != "XX" and c not in regions:
                    regions.append(c)
        return regions

    def set_shared_port_enabled(self, enabled: bool) -> Tuple[bool, str]:
        """Enables or disables the systemwide local mixed (HTTP + SOCKS5) proxy port."""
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
            need_apply = self.enabled and bool(self.nodes) and not self.is_syncing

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
            need_restart = self.shared_port_enabled and self.enabled and bool(self.nodes) and self.is_running and not self.is_syncing

        if need_restart and old_port != p:
            if not self.restart(worker_count=0):
                return False, self.runner.last_error or f"Не удалось открыть порт {p}"
        return True, ""

    # --- Lifecycle ---

    def start(self, worker_count: int = 0) -> bool:
        if not self.enabled:
            return False
        with self._lock:
            if not self.nodes:
                return False
            nodes_copy = list(self.nodes)
            curr_tag = self.current_node_tag
            s_port = self.active_shared_port
        return self.runner.start(
            nodes=nodes_copy,
            current_tag=curr_tag,
            worker_count=worker_count,
            shared_port=s_port,
        )

    def ensure_running(self) -> bool:
        if not self.enabled or not self.nodes:
            return False
        if not self.is_running:
            return self.start(worker_count=0)
        return True

    def stop(self) -> None:
        self.runner.stop()

    def restart(self, worker_count: int = 0) -> bool:
        with self._lock:
            if not self.nodes:
                self.runner.stop()
                return False
            nodes_copy = list(self.nodes)
            curr_tag = self.current_node_tag
            s_port = self.active_shared_port
        return self.runner.restart(
            nodes=nodes_copy,
            current_tag=curr_tag,
            worker_count=worker_count,
            shared_port=s_port,
        )

    # --- Node switching & rotation ---

    def switch_to_node(self, tag: str) -> bool:
        with self._lock:
            target = next((n for n in self.nodes if n.tag == tag), None)
            if not target:
                return False
            self.current_node_tag = target.tag
            self._last_next_check_ts.pop(target.tag, None)
            self.store.set_str(PROXY_SECTION, "CurrentNode", target.tag)

        if self.is_running:
            ok = self.runner.clash_client.select_proxy(target.tag, selector="GLOBAL")
            if not ok:
                return self.restart(worker_count=0)
            return True
        if self.enabled:
            return self.start(worker_count=0)
        return True

    def switch_to_region(self, country: str) -> bool:
        c_upper = country.strip().upper()
        with self._lock:
            candidates = [n for n in self.nodes if n.effective_country == c_upper and n.is_alive and n.is_active]
            if not candidates:
                candidates = [n for n in self.nodes if n.effective_country == c_upper]
            if not candidates:
                return False
            best = min(candidates, key=lambda n: n.latency_ms or 99999)
            best_tag = best.tag
        return self.switch_to_node(best_tag)

    def rotate_next(self) -> Optional[str]:
        with self._lock:
            pool = [n for n in self.nodes if n.is_alive and n.is_active and n.pool_status != "quarantine"]
            if not pool:
                return None
            by_country: Dict[str, List[ProxyNode]] = {}
            for n in pool:
                by_country.setdefault(n.effective_country, []).append(n)
            for lst in by_country.values():
                lst.sort(key=lambda n: n.latency_ms or 99999)

            ordered = [c for c in PRIORITY_COUNTRIES if c in by_country]
            ordered += sorted(c for c in by_country if c not in PRIORITY_COUNTRIES)
            if not ordered:
                return None

            curr = next((n for n in pool if n.tag == self.current_node_tag), None)
            curr_c = curr.effective_country if curr else None
            if len(ordered) == 1:
                c_nodes = by_country[ordered[0]]
                idx = next((i for i, n in enumerate(c_nodes) if n.tag == self.current_node_tag), -1)
                next_node = c_nodes[(idx + 1) % len(c_nodes)]
                next_country = ordered[0]
            else:
                next_idx = (ordered.index(curr_c) + 1) % len(ordered) if curr_c in ordered else 0
                next_country = ordered[next_idx]
                next_node = by_country[next_country][0]
            next_tag = next_node.tag

        return next_country if self.switch_to_node(next_tag) else None

    def rotate_same_location(self, exclude_tags: Optional[Set[str]] = None) -> Optional[str]:
        exclude = set(exclude_tags or set())
        with self._lock:
            pool = [n for n in self.nodes if n.is_alive and n.is_active and n.pool_status != "quarantine"]
            if not pool:
                return None
            curr = next((n for n in pool if n.tag == self.current_node_tag), pool[0])
            curr_c = curr.effective_country
            exclude.add(curr.tag)
            same = [n for n in pool if n.effective_country == curr_c and n.tag not in exclude]
            if not same:
                return None
            same.sort(key=lambda n: n.latency_ms or 99999)
            next_tag = same[0].tag
        return next_tag if self.switch_to_node(next_tag) else None

    def rotate_safe_region(self, exclude_countries: Optional[List[str]] = None) -> Optional[str]:
        exclude_set = {c.strip().upper() for c in (exclude_countries or [])}
        with self._lock:
            pool = [n for n in self.nodes if n.is_alive and n.is_active and n.pool_status != "quarantine"]
            if not pool:
                return None
            curr = next((n for n in pool if n.tag == self.current_node_tag), None)
            curr_c = curr.effective_country if curr else None

            by_country: Dict[str, List[ProxyNode]] = {}
            for n in pool:
                c = n.effective_country
                if c in SAFE_REGIONS and c not in exclude_set:
                    by_country.setdefault(c, []).append(n)
            if not by_country:
                for n in pool:
                    c = n.effective_country
                    if c in SAFE_REGIONS and c != curr_c:
                        by_country.setdefault(c, []).append(n)
            if not by_country:
                return self.rotate_next()

            for lst in by_country.values():
                lst.sort(key=lambda n: n.latency_ms or 99999)
            ordered_safe = [c for c in SAFE_REGIONS if c in by_country]
            next_idx = (ordered_safe.index(curr_c) + 1) % len(ordered_safe) if curr_c in ordered_safe else 0
            next_c = ordered_safe[next_idx]
            chosen_tag = by_country[next_c][0].tag

        return next_c if self.switch_to_node(chosen_tag) else None

    def rotate_same_location_or_next(self, exclude_tags: Optional[Set[str]] = None) -> Tuple[Optional[str], Optional[str]]:
        tag = self.rotate_same_location(exclude_tags=exclude_tags)
        if tag:
            node = self.get_node(tag)
            return tag, (node.effective_country if node else None)
        next_c = self.rotate_safe_region() or self.rotate_next()
        curr = self.get_current_node()
        return (curr.tag if curr else None), next_c

    def auto_select_fastest(self, target: str = "youtube") -> Optional[str]:
        working = self.get_working_nodes(strict=False)
        if not working:
            return None

        def get_delay(n: ProxyNode) -> int:
            if target in ("youtube_music", "ytm") and n.latency_ytm is not None:
                return n.latency_ytm
            if n.latency_yt is not None:
                return n.latency_yt
            return n.latency_ms or 99999

        priority = [n for n in working if n.effective_country in PRIORITY_COUNTRIES]
        pool = priority or working
        fastest = min(pool, key=get_delay)
        self.switch_to_node(fastest.tag)
        return fastest.tag

    # --- Pinging & Transactional Sync (keeps ONLY working nodes) ---

    def ping_node_services(
        self,
        tag: str,
        timeout_ms: int = MAX_NODE_LATENCY_MS,
        max_latency_ms: Optional[int] = None,
    ) -> Dict[str, Optional[int]]:
        node = self.get_node(tag)
        if not node:
            return {"youtube": None, "youtube_music": None}
        if is_cloudflare_or_anycast(node):
            node.is_alive = False
            node.is_active = False
            node.available_services = []
            return {"youtube": None, "youtube_music": None}

        limit = timeout_ms if max_latency_ms is None else max_latency_ms
        delays = self.runner.clash_client.ping_services(node.tag, timeout_ms=timeout_ms)
        yt = delays.get("youtube")
        ytm = delays.get("youtube_music")
        node.latency_yt = yt if (yt is not None and 0 < yt <= limit) else None
        node.latency_ytm = ytm if (ytm is not None and 0 < ytm <= limit) else None
        services = []
        if node.latency_yt is not None:
            services.append("youtube")
        if node.latency_ytm is not None:
            services.append("youtube_music")
        node.available_services = services
        node.is_alive = len(services) == 2
        node.is_active = node.is_alive
        return {"youtube": node.latency_yt, "youtube_music": node.latency_ytm}

    def get_node_tags_snapshot(self) -> List[str]:
        with self._lock:
            return [n.tag for n in self.nodes]

    def get_healthy_node_count(self) -> int:
        with self._lock:
            return sum(
                1 for n in self.nodes
                if n.is_alive and n.is_active and n.pool_status != "quarantine"
            )

    def _check_ytm_next_clean(self, proxy_url: Optional[str], timeout: float = 8.5) -> Optional[bool]:
        return check_ytm_next_clean(proxy_url=proxy_url, timeout=timeout)

    def probe_node_health(
        self,
        tag: str,
        max_latency_ms: int = HEALTH_PROBE_MAX_LATENCY_MS,
    ) -> Dict[str, Any]:
        """
        Lightweight background health check for a single node via Clash API (no port changes, no restart).
        Uses hysteresis (HEALTH_PROBE_MAX_LATENCY_MS > MAX_NODE_LATENCY_MS) so normal cold-TLS jitter
        never evicts healthy nodes:
        - Updates live YT/YTM latencies on success and clears quarantine.
        - Periodically checks YTM /youtubei/v1/next on the active node to catch Google Sorry 403/429 IPs
          that still pass generate_204, switching away immediately.
        - If the active node degrades into (MAX_NODE_LATENCY_MS, max_latency_ms], switches to a faster
          available node without quarantining or evicting it.
        - On transient failures (< HEALTH_EVICT_FAIL_STREAK): switches away if active, keeps last valid
          latencies intact, and quarantines only when repeated or unreachable.
        - On HEALTH_EVICT_FAIL_STREAK consecutive failures: evicts dead/unresponsive node (never wiping
          the last remaining node so low-pool resync can replenish cleanly).
        - Protects the pool from being wiped during local network outages (HEALTH_OFFLINE_STREAK).
        """
        out: Dict[str, Any] = {
            "tag": tag,
            "checked": False,
            "healthy": False,
            "yt": None,
            "ytm": None,
            "ytm_blocked": False,
            "evicted": False,
            "switched_to": None,
            "offline_suspected": False,
        }
        if not tag or not self.enabled or self.is_syncing or not self.is_running:
            return out

        with self._lock:
            node = next((n for n in self.nodes if n.tag == tag), None)
            if node is None:
                return out
            is_active_node = (tag == self.current_node_tag)
            last_next_ts = self._last_next_check_ts.get(tag, 0.0)

        delays = self.runner.clash_client.ping_services(tag, timeout_ms=max_latency_ms)
        yt = delays.get("youtube")
        ytm = delays.get("youtube_music")
        yt_ok = yt is not None and 0 < yt <= max_latency_ms
        ytm_ok = ytm is not None and 0 < ytm <= max_latency_ms
        healthy = yt_ok and ytm_ok

        # Check active node for Google Sorry 403/429 on YTM /next (throttled to once/min per node)
        ytm_blocked = False
        if healthy and is_active_node and (time.monotonic() - last_next_ts) >= ACTIVE_NEXT_CHECK_INTERVAL:
            next_clean = self._check_ytm_next_clean(self.http_proxy_url, timeout=8.5)
            with self._lock:
                self._last_next_check_ts[tag] = time.monotonic()
            if next_clean is False:
                healthy = False
                ytm_blocked = True

        out["checked"] = True
        out["healthy"] = healthy
        out["yt"] = yt
        out["ytm"] = ytm
        out["ytm_blocked"] = ytm_blocked

        need_switch = False
        evicted = False

        with self._lock:
            if self.is_syncing:
                return out
            node = next((n for n in self.nodes if n.tag == tag), None)
            if node is None:
                return out

            if healthy:
                self._consecutive_global_fails = 0
                self._node_fail_streaks.pop(tag, None)
                node.latency_yt = yt
                node.latency_ytm = ytm
                node.available_services = ["youtube", "youtube_music"]
                node.is_alive = True
                node.is_active = True
                node.pool_status = "available"
                self._health_dirty = True
                if tag == self.current_node_tag and max(yt, ytm) > MAX_NODE_LATENCY_MS:
                    has_faster = any(
                        n.tag != tag
                        and n.is_alive
                        and n.is_active
                        and n.pool_status != "quarantine"
                        and n.latency_ms is not None
                        and n.latency_ms <= MAX_NODE_LATENCY_MS
                        for n in self.nodes
                    )
                    if has_faster:
                        need_switch = True
            else:
                if yt is None and ytm is None:
                    self._consecutive_global_fails += 1
                else:
                    # Node responded (partial or slow), so local internet is up.
                    self._consecutive_global_fails = 0

                if self._consecutive_global_fails >= HEALTH_OFFLINE_STREAK:
                    out["offline_suspected"] = True
                    return out

                streak = self._node_fail_streaks.get(tag, 0) + 1
                self._node_fail_streaks[tag] = streak

                other_healthy = [
                    n for n in self.nodes
                    if n.tag != tag and n.is_alive and n.is_active and n.pool_status != "quarantine"
                ]

                if streak < HEALTH_EVICT_FAIL_STREAK:
                    is_total_timeout = yt is None and ytm is None
                    if other_healthy and (tag == self.current_node_tag or streak >= 2 or is_total_timeout):
                        node.pool_status = "quarantine"
                    if tag == self.current_node_tag and other_healthy:
                        need_switch = True
                else:
                    # Never evict the last surviving node; let low-pool resync replace the pool cleanly.
                    if len(self.nodes) > 1:
                        node.is_alive = False
                        node.is_active = False
                        self.nodes = [n for n in self.nodes if n.tag != tag]
                        self._node_fail_streaks.pop(tag, None)
                        evicted = True
                        self._health_dirty = True
                        if tag == self.current_node_tag:
                            need_switch = True

        if need_switch:
            switched = self.auto_select_fastest("youtube")
            if switched is None and self.nodes:
                fallback_tag = self.nodes[0].tag
                if self.switch_to_node(fallback_tag):
                    switched = fallback_tag
            out["switched_to"] = switched

        if evicted:
            out["evicted"] = True
            self.flush_health_changes(force=True)

        return out

    def flush_health_changes(self, force: bool = False) -> bool:
        """Re-sorts pool by fresh live latencies and persists to Registry if dirty."""
        with self._lock:
            if self.is_syncing:
                return False
            if not force and not self._health_dirty:
                return False
            self.nodes.sort(key=lambda n: (1 if n.pool_status == "quarantine" else 0, n.latency_ms or 99999))
            self._save_locked()
            self._health_dirty = False
            return True

    def measure_current_pings(self) -> Dict[str, Optional[int]]:
        """Measures TCP latency to current node + Clash API pings for YT & YTM."""
        curr = self.get_current_node()
        res: Dict[str, Optional[int]] = {"node": None, "yt": None, "ytm": None}
        if not curr:
            return res

        def _tcp() -> Optional[int]:
            import socket
            try:
                t0 = time.perf_counter()
                with socket.create_connection((curr.server, int(curr.server_port)), timeout=1.8):
                    pass
                return max(1, int((time.perf_counter() - t0) * 1000))
            except Exception:
                return None

        clash = self.runner.clash_client
        is_run = self.is_running and clash.is_alive(0.6)
        with ThreadPoolExecutor(max_workers=3) as ex:
            f_tcp = ex.submit(_tcp)
            f_yt = ex.submit(clash.ping_youtube, curr.tag, 2200) if is_run else None
            f_ytm = ex.submit(clash.ping_youtube_music, curr.tag, 2200) if is_run else None
            try:
                res["node"] = f_tcp.result(timeout=2.0)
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
        return res

    def _rollback_sync(self) -> None:
        with self._lock:
            if self._sync_snapshot is not None:
                old_nodes, old_tag, old_synced = self._sync_snapshot
                self.nodes = old_nodes
                self.current_node_tag = old_tag
                self.last_synced_at = old_synced
                self._sync_snapshot = None
            self.is_syncing = False
            self._cancel_sync_event.clear()
        if self.enabled and self.nodes:
            self.restart(worker_count=0)
        else:
            self.stop()

    def cancel_sync(self) -> None:
        self._cancel_sync_event.set()
        if self.is_syncing:
            self._rollback_sync()

    def sync_nodes(
        self,
        source_type: Optional[str] = None,
        subscription_url: Optional[str] = None,
        custom_text: Optional[str] = None,
        timeout_ms: int = MAX_NODE_LATENCY_MS,
        max_workers: int = 60,
        resolve_egress: bool = True,
        progress_callback: Optional[Callable[[int, int, int], None]] = None,
        egress_callback: Optional[Callable[[int, int], None]] = None,
    ) -> Dict[str, Any]:
        """
        Transactional sync:
        1. Fetches subscription URL or reads CustomProxies from Registry.
        2. Temporarily starts sing-box with 8 worker ports for fast testing + egress resolution.
        3. Drops ALL dead, Cloudflare/Anycast, duplicate, and host-egress nodes.
        4. Compresses & persists ONLY verified working nodes in Registry.
        5. Restarts sing-box cleanly with worker_count=0 (1 idle port) and fastest node selected.
        """
        eff_type = (source_type or self.source_type or "url").lower()
        if eff_type == "url":
            url = (subscription_url or self.subscription_url or DEFAULT_SUB_URL).strip()
            try:
                raw_text = fetch_subscription_text(url)
            except Exception as e:
                return {"success": False, "error": f"Ошибка загрузки подписки: {e}", "working": 0}
            if not raw_text:
                return {"success": False, "error": f"Пустой ответ по ссылке: {url}", "working": 0}
        else:
            raw_text = custom_text if custom_text is not None else self.get_custom_proxies_text()
            if not raw_text.strip():
                return {"success": False, "error": "Список своих прокси пуст", "working": 0}

        parsed = parse_nodes_universal(raw_text, lookup_geoip=False, filter_cloudflare=True)
        if not parsed:
            return {"success": False, "error": "Не удалось распознать прокси-ноды", "working": 0}

        with self._lock:
            self._sync_snapshot = (list(self.nodes), self.current_node_tag, self.last_synced_at)
            self.is_syncing = True
            self._cancel_sync_event.clear()
            self.nodes = parsed

        try:
            # 1. Start sing-box with candidate nodes and worker ports
            w_cnt = DEFAULT_WORKER_COUNT if resolve_egress else 0
            if not self.restart(worker_count=w_cnt):
                self._rollback_sync()
                return {"success": False, "error": self.runner.last_error or "Не удалось запустить sing-box", "working": 0}

            # 2. Parallel YouTube + YouTube Music ping
            total = len(parsed)
            done = 0
            working_found = 0
            with ThreadPoolExecutor(max_workers=min(max_workers, max(1, total))) as ex:
                fut_map = {ex.submit(self.ping_node_services, n.tag, timeout_ms): n for n in parsed}
                for fut in as_completed(fut_map):
                    if self._cancel_sync_event.is_set():
                        for f in fut_map:
                            f.cancel()
                        self._rollback_sync()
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
                    if progress_callback:
                        try:
                            progress_callback(done, total, working_found)
                        except Exception:
                            pass

            # Keep ONLY nodes that passed both YT & YTM within timeout_ms
            with self._lock:
                candidates = self._filter_working_locked(self.nodes, strict=True, max_latency_ms=timeout_ms)

            # 3. Parallel Egress GeoIP + YTM /next cleanliness check via isolated worker ports
            if resolve_egress and candidates:
                host_c = self.get_host_country()
                host_ip = self._host_ip
                pool_size = min(DEFAULT_WORKER_COUNT, len(candidates))
                w_queue: queue.Queue = queue.Queue()
                for i in range(pool_size):
                    w_queue.put(i)

                def _check_egress(node: ProxyNode) -> Tuple[Optional[str], Optional[str], Optional[bool]]:
                    wid = w_queue.get()
                    try:
                        sel = f"WORKER_{wid}"
                        w_url = f"http://127.0.0.1:{self.listen_port + DEFAULT_WORKER_PORT_OFFSET + wid}"
                        if not self.runner.clash_client.select_proxy(node.tag, selector=sel):
                            return None, None, None
                        c, ip = check_outbound_country(proxy_url=w_url, timeout=4.0)
                        cc = c.strip().upper() if c else None
                        if (
                            (host_c and cc == host_c)
                            or (host_ip and ip and ip == host_ip)
                            or (ip and is_ip_in_cloudflare(ip))
                        ):
                            return c, ip, None
                        next_clean = self._check_ytm_next_clean(w_url, timeout=8.5)
                        return c, ip, next_clean
                    finally:
                        w_queue.put(wid)

                e_done = 0
                e_total = len(candidates)
                with ThreadPoolExecutor(max_workers=pool_size) as ex:
                    futs = {ex.submit(_check_egress, n): n for n in candidates}
                    for fut in as_completed(futs):
                        if self._cancel_sync_event.is_set():
                            for f in futs:
                                f.cancel()
                            self._rollback_sync()
                            return {"success": False, "cancelled": True, "error": "Синхронизация отменена", "working": 0}
                        node = futs[fut]
                        try:
                            country, real_ip, next_clean = fut.result()
                        except Exception:
                            country, real_ip, next_clean = None, None, None

                        if country or real_ip:
                            cc = country.strip().upper() if country else None
                            if (
                                (host_c and cc == host_c)
                                or (host_ip and real_ip and real_ip == host_ip)
                                or (real_ip and is_ip_in_cloudflare(real_ip))
                            ):
                                node.is_alive = False
                                node.is_active = False
                                node.pool_status = "host_egress_match"
                            elif cc:
                                node.actual_country = cc
                                node.country = cc
                        if node.is_alive and next_clean is False:
                            node.pool_status = "ytm_blocked"
                        e_done += 1
                        if egress_callback:
                            try:
                                egress_callback(e_done, e_total)
                            except Exception:
                                pass

            # 4. Final pruning: keep ONLY verified working & clean nodes, sorted by latency
            with self._lock:
                final_working = self._filter_working_locked(candidates, strict=True, max_latency_ms=timeout_ms)
                if not final_working:
                    # Safety net: if every surviving node got YTM /next 403, keep them as degraded fallback
                    # instead of wiping the entire pool to NO NODES.
                    for n in candidates:
                        if n.pool_status == "ytm_blocked":
                            n.pool_status = "available"
                    final_working = self._filter_working_locked(candidates, strict=True, max_latency_ms=timeout_ms)
                final_working.sort(key=lambda n: n.latency_ms or 99999)
                self.nodes = final_working
                self.last_synced_at = datetime.datetime.now().strftime("%d.%m.%Y %H:%M")
                self.current_node_tag = final_working[0].tag if final_working else None
                self._sync_snapshot = None
                self._node_fail_streaks.clear()
                self._consecutive_global_fails = 0
                self._health_dirty = False
                self._last_next_check_ts.clear()
                self.is_syncing = False
                compressed_bytes = self._save_locked()

            # 5. Restart sing-box in clean 1-port idle mode with ONLY working nodes
            if self.enabled and self.nodes:
                self.restart(worker_count=0)
                self.auto_select_fastest("youtube")
            else:
                self.stop()

            return {
                "success": True,
                "checked": total,
                "working": len(self.nodes),
                "compressed_bytes": compressed_bytes,
                "current_node": self.current_node_tag,
                "country": self.current_country,
            }
        except Exception as e:
            self._rollback_sync()
            return {"success": False, "error": str(e), "working": len(self.nodes)}

    def get_state_dict(self) -> Dict[str, Any]:
        """Full JSON-serializable state snapshot for IPC & UI."""
        with self._lock:
            curr = self.get_current_node()
            has_nodes = len(self.nodes) > 0
            return {
                "enabled": self.enabled,
                "is_running": self.is_running,
                "is_syncing": self.is_syncing,
                "status": self.status,
                "has_nodes": has_nodes,
                "country": curr.effective_country if (curr and self.is_running) else ("NO NODES" if not has_nodes else "OFF"),
                "node_tag": curr.tag if curr else "",
                "working_nodes": len(self.nodes),
                "source_type": self.source_type,
                "subscription_url": self.subscription_url,
                "last_synced_at": self.last_synced_at or "Не обновлялась",
                "listen_port": self.listen_port,
                "http_proxy_url": self.http_proxy_url if self.is_running else None,
                "shared_port_enabled": self.shared_port_enabled,
                "shared_port": int(self.shared_port),
                "shared_port_active": bool(
                    self.shared_port_enabled and self.is_running and self.runner.active_shared_port == self.shared_port
                ),
                "shared_proxy_http": f"http://127.0.0.1:{int(self.shared_port)}",
                "shared_proxy_socks5": f"socks5://127.0.0.1:{int(self.shared_port)}",
                "direct": {
                    "youtube": bool(self.direct_services.get("youtube", False)),
                    "youtube_music": bool(self.direct_services.get("youtube_music", False)),
                },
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
