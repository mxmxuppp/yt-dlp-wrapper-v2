# -*- coding: utf-8 -*-
"""
network/proxy_probe.py
High-speed, keep-alive proxy probing, TCP pre-filtering, egress GeoIP,
deep YouTube Music / 403 verification, and real googlevideo.com CDN speed benchmarking.
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import ipaddress
import json
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple, Union

from .models import ProxyNode
from .singbox_config import build_node_outbound


def _is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(getattr(exc, "reason", None), (TimeoutError, socket.timeout)):
        return True
    return any(cls.__name__ == "Timeout" for cls in type(exc).__mro__)

GOOGLE_SW_DATA_URLS = [
    "https://music.youtube.com/sw.js_data",
    "https://www.youtube.com/sw.js_data",
]

AWS_CHECKIP_URLS = [
    "https://checkip.amazonaws.com",
    "http://checkip.amazonaws.com",
]

HOST_COUNTRY_FALLBACK_URLS = [
    "https://api.country.is/",
]

PROBE_CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
PROBE_VISIONOS_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 15_7_3) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.0 Safari/605.1.15"
)
PROBE_YTM_WEB_REMIX_VERSION = "1.20260707.12.00"
PROBE_YTM_NEXT_URL = "https://music.youtube.com/youtubei/v1/next?prettyPrint=false&alt=json"
PROBE_YTM_BROWSE_URL = "https://music.youtube.com/youtubei/v1/browse?prettyPrint=false&alt=json"
PROBE_YTM_HOME_URL = "https://music.youtube.com/"
PROBE_GENIUS_SONG_URL = "https://genius.com/api/search/song?q=Daft+Punk+Get+Lucky&page=1&per_page=1"
PROBE_YT_VISITOR_URL = "https://www.youtube.com/youtubei/v1/visitor_id"
PROBE_YT_PLAYER_URL = "https://www.youtube.com/youtubei/v1/player?prettyPrint=false"
PROBE_NEXT_VIDEO_ID = "dQw4w9WgXcQ"
PROBE_PLAYBACK_VIDEO_ID = "jNQXAC9IVRw"

DEEP_FILTER_KEYS: Tuple[str, ...] = (
    "check_ytm_region",
    "check_ytm_next",
    "check_ytm_browse",
    "check_ytm_song",
    "check_ytm_videoplayback",
)

UDP_PROXY_TYPES: Set[str] = {"hysteria2", "hy2", "tuic", "wireguard"}

# EU YouTube consent cookie so EU proxy nodes (DE/NL/FR/SE/PL) receive the actual YTM page instead of consent wall
_YT_CONSENT_COOKIE = "SOCS=CAESEwgDEgk0ODE3Nzk3MjQaAmVuIAEaBgiA_LyaBg"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_SHARED_SSL_CTX_LOCK = threading.Lock()
_SHARED_SSL_CTX: Optional[ssl.SSLContext] = None


def _get_shared_ssl_context() -> ssl.SSLContext:
    """Caches the immutable default SSLContext to avoid re-enumerating Windows cert stores per node."""
    global _SHARED_SSL_CTX
    ctx = _SHARED_SSL_CTX
    if ctx is not None:
        return ctx
    with _SHARED_SSL_CTX_LOCK:
        if _SHARED_SSL_CTX is None:
            _SHARED_SSL_CTX = ssl.create_default_context()
        return _SHARED_SSL_CTX


class StdlibProbeResponse:
    """Lightweight requests.Response-compatible wrapper backed by stdlib urllib/http.client."""

    def __init__(
        self,
        status_code: int,
        url: str,
        headers: Any,
        raw_fp: Any = None,
        content: Optional[bytes] = None,
    ) -> None:
        self.status_code = int(status_code)
        self.url = str(url or "")
        self.headers = headers
        self._fp = raw_fp
        self._content: Optional[bytes] = content
        self._text: Optional[str] = None

    def _decode_bytes(self, raw: bytes) -> bytes:
        enc = ""
        if self.headers is not None:
            enc = str(self.headers.get("Content-Encoding") or "").strip().lower()
        if not raw or not enc:
            return raw
        try:
            if "gzip" in enc:
                return gzip.decompress(raw)
            if "deflate" in enc:
                try:
                    return zlib.decompress(raw)
                except zlib.error:
                    return zlib.decompress(raw, -zlib.MAX_WBITS)
        except Exception:
            return raw
        return raw

    @property
    def content(self) -> bytes:
        if self._content is None:
            if self._fp is None:
                self._content = b""
            else:
                try:
                    self._content = self._decode_bytes(self._fp.read())
                finally:
                    self.close()
        return self._content

    @property
    def text(self) -> str:
        if self._text is None:
            self._text = self.content.decode("utf-8", errors="replace")
        return self._text

    def json(self) -> Any:
        return json.loads(self.text)

    def iter_content(self, chunk_size: int = 32768) -> Iterator[bytes]:
        size = max(1024, int(chunk_size or 32768))
        if self._content is not None:
            data = self._content
            for i in range(0, len(data), size):
                yield data[i:i + size]
            return
        if self._fp is None:
            return
        enc = ""
        if self.headers is not None:
            enc = str(self.headers.get("Content-Encoding") or "").strip().lower()
        decomp = None
        if "gzip" in enc:
            decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif "deflate" in enc:
            decomp = zlib.decompressobj()
        try:
            while True:
                chunk = self._fp.read(size)
                if not chunk:
                    if decomp is not None:
                        tail = decomp.flush()
                        if tail:
                            yield tail
                    break
                if decomp is not None:
                    out = decomp.decompress(chunk)
                    if out:
                        yield out
                else:
                    yield chunk
        finally:
            self.close()

    def close(self) -> None:
        fp = self._fp
        self._fp = None
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass


class StdlibProbeSession:
    """
    Zero-requests, thread-safe HTTP probe session using Python stdlib urllib.request:
    - Explicitly bypasses Windows system proxies (ProxyHandler({}) when proxy_url is None).
    - Zero cookie storage / bleed across concurrent probes.
    - Supports GET/POST, JSON payloads, gzip/deflate, redirects, streaming iter_content, and timeouts.
    """

    def __init__(self, proxy_url: Optional[str] = None, pool_size: int = 12) -> None:
        self.proxy_url = proxy_url
        self.pool_size = max(1, int(pool_size))
        self._ssl_ctx = _get_shared_ssl_context()
        proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else {}
        proxy_handler = urllib.request.ProxyHandler(proxies)
        https_handler = urllib.request.HTTPSHandler(context=self._ssl_ctx)
        self._opener = urllib.request.build_opener(proxy_handler, https_handler)
        self._no_redirect_opener = urllib.request.build_opener(
            proxy_handler,
            https_handler,
            _NoRedirectHandler(),
        )

    @staticmethod
    def _normalize_timeout(timeout: Union[float, int, Tuple[float, float], None]) -> float:
        if timeout is None:
            return 4.0
        if isinstance(timeout, (tuple, list)) and len(timeout) >= 2:
            vals = [float(x) for x in timeout if x is not None]
            return max(0.2, max(vals)) if vals else 4.0
        return max(0.2, float(timeout))

    def _request(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        json_body: Any = None,
        timeout: Union[float, int, Tuple[float, float], None] = 4.0,
        allow_redirects: bool = True,
        stream: bool = False,
    ) -> StdlibProbeResponse:
        req_headers: Dict[str, str] = {}
        if headers:
            req_headers.update({str(k): str(v) for k, v in headers.items()})
        if not any(k.lower() == "accept-encoding" for k in req_headers):
            req_headers["Accept-Encoding"] = "gzip, deflate"

        data_bytes: Optional[bytes] = None
        if json_body is not None:
            data_bytes = json.dumps(json_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if not any(k.lower() == "content-type" for k in req_headers):
                req_headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data_bytes, headers=req_headers, method=method)
        opener = self._opener if allow_redirects else self._no_redirect_opener
        eff_timeout = self._normalize_timeout(timeout)

        try:
            raw = opener.open(req, timeout=eff_timeout)
        except urllib.error.HTTPError as err:
            try:
                body = err.read() if err.fp is not None else b""
            except Exception:
                body = b""
            finally:
                try:
                    err.close()
                except Exception:
                    pass
            resp = StdlibProbeResponse(
                status_code=err.code,
                url=err.geturl() or url,
                headers=err.headers,
                content=None,
            )
            resp._content = resp._decode_bytes(body)
            return resp
        except urllib.error.URLError as err:
            if isinstance(err.reason, (TimeoutError, socket.timeout)):
                raise TimeoutError(str(err.reason)) from err
            raise

        status = getattr(raw, "status", None) or raw.getcode() or 200
        final_url = raw.geturl() or url
        resp = StdlibProbeResponse(
            status_code=status,
            url=final_url,
            headers=raw.headers,
            raw_fp=raw,
        )
        if not stream:
            _ = resp.content
        return resp

    def get(
        self,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        timeout: Union[float, int, Tuple[float, float], None] = 4.0,
        allow_redirects: bool = True,
        stream: bool = False,
    ) -> StdlibProbeResponse:
        return self._request(
            "GET",
            url,
            headers=headers,
            timeout=timeout,
            allow_redirects=allow_redirects,
            stream=stream,
        )

    def post(
        self,
        url: str,
        *,
        json: Any = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Union[float, int, Tuple[float, float], None] = 4.0,
        allow_redirects: bool = True,
        stream: bool = False,
    ) -> StdlibProbeResponse:
        return self._request(
            "POST",
            url,
            headers=headers,
            json_body=json,
            timeout=timeout,
            allow_redirects=allow_redirects,
            stream=stream,
        )

    def close(self) -> None:
        pass


def create_probe_session(proxy_url: Optional[str] = None, pool_size: int = 12) -> StdlibProbeSession:
    """
    Creates an isolated zero-requests stdlib HTTP probe session:
    - Explicitly ignores Windows system proxy (e.g. 127.0.0.1:10808) so probes never loop.
    - Stateless cookie handling (thread-safe across concurrent probes, zero cookie bleed).
    - Sends Accept-Encoding: gzip, deflate automatically without pulling in requests/urllib3/charset_normalizer.
    """
    return StdlibProbeSession(proxy_url=proxy_url, pool_size=pool_size)


def _elapsed_ms(t0: float) -> int:
    return max(1, int((time.perf_counter() - t0) * 1000))


def _probe_result(
    ok: bool,
    status: Optional[int],
    t0: float,
    reason: str = "",
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "ok": bool(ok),
        "status": int(status) if status is not None else None,
        "ms": _elapsed_ms(t0),
        "reason": reason,
    }
    if extra:
        out.update(extra)
    return out


# ==========================================
# 1. Stage 1: Fast Async TCP Reachability Pre-Filter
# ==========================================

def tcp_prefilter_nodes(
    nodes: List[ProxyNode],
    concurrency: int = 150,
    timeout: float = 1.0,
    batch_sleep: float = 0.0,
    cancel_event: Optional[threading.Event] = None,
    progress_callback: Optional[Callable[[int, int, int], None]] = None,
) -> Tuple[List[ProxyNode], Dict[str, int]]:
    """
    Ultra-fast non-blocking TCP pre-filter before spinning up sing-box:
    - Drops nodes with invalid sing-box outbound configs immediately.
    - Passes UDP protocols (hysteria2, tuic, wireguard) straight through.
    - Tests unique (server, port) TCP endpoints concurrently via asyncio (~1s for 1000 nodes).
    Returns (surviving_nodes_sorted_by_tcp_rtt, {node_tag: tcp_ms}).
    """
    valid_nodes = [n for n in nodes if build_node_outbound(n) is not None]
    if not valid_nodes:
        return [], {}

    udp_nodes: List[ProxyNode] = []
    tcp_nodes: List[ProxyNode] = []
    for n in valid_nodes:
        if n.type.lower().strip() in UDP_PROXY_TYPES:
            udp_nodes.append(n)
        else:
            tcp_nodes.append(n)

    if not tcp_nodes:
        return list(udp_nodes), {}

    # Deduplicate (server, port) so multiple nodes sharing an endpoint do 1 TCP connect
    endpoint_to_nodes: Dict[Tuple[str, int], List[ProxyNode]] = {}
    for n in tcp_nodes:
        key = ((n.server or "").strip("[] ").lower(), int(n.server_port))
        endpoint_to_nodes.setdefault(key, []).append(n)

    endpoints = list(endpoint_to_nodes.keys())
    total_nodes = len(valid_nodes)
    tcp_rtts: Dict[Tuple[str, int], Optional[int]] = {}
    done_nodes = len(udp_nodes)
    alive_nodes = len(udp_nodes)

    async def _run_all() -> None:
        nonlocal done_nodes, alive_nodes
        sem = asyncio.Semaphore(max(1, int(concurrency)))

        async def _probe_ep(ep: Tuple[str, int]) -> Tuple[Tuple[str, int], Optional[int]]:
            if cancel_event and cancel_event.is_set():
                return ep, None
            host, port = ep
            async with sem:
                if cancel_event and cancel_event.is_set():
                    return ep, None
                t0 = time.perf_counter()
                try:
                    reader, writer = await asyncio.wait_for(
                        asyncio.open_connection(host, port),
                        timeout=timeout,
                    )
                    rtt = _elapsed_ms(t0)
                    writer.close()
                    try:
                        await asyncio.wait_for(writer.wait_closed(), timeout=0.15)
                    except Exception:
                        pass
                    del reader
                    if batch_sleep > 0:
                        await asyncio.sleep(batch_sleep)
                    return ep, rtt
                except Exception:
                    if batch_sleep > 0:
                        await asyncio.sleep(batch_sleep)
                    return ep, None

        tasks = [asyncio.create_task(_probe_ep(ep)) for ep in endpoints]
        for coro in asyncio.as_completed(tasks):
            if cancel_event and cancel_event.is_set():
                for t in tasks:
                    t.cancel()
                break
            try:
                ep, rtt = await coro
            except asyncio.CancelledError:
                break
            except Exception:
                continue
            tcp_rtts[ep] = rtt
            cnt = len(endpoint_to_nodes[ep])
            done_nodes += cnt
            if rtt is not None:
                alive_nodes += cnt
            if progress_callback:
                try:
                    progress_callback(min(done_nodes, total_nodes), total_nodes, alive_nodes)
                except Exception:
                    pass

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_run_all())
    finally:
        try:
            loop.close()
        except Exception:
            pass

    if cancel_event and cancel_event.is_set():
        return [], {}

    survivors: List[Tuple[int, ProxyNode]] = []
    tag_rtts: Dict[str, int] = {}
    for ep, group in endpoint_to_nodes.items():
        rtt = tcp_rtts.get(ep)
        if rtt is not None:
            for n in group:
                tag_rtts[n.tag] = rtt
                survivors.append((rtt, n))

    survivors.sort(key=lambda item: item[0])
    # UDP nodes (QUIC/Hysteria2/TUIC) go near the front since they are often the fastest
    ordered = list(udp_nodes) + [n for _, n in survivors]
    return ordered, tag_rtts


# ==========================================
# 2. Egress GeoIP + VisitorData (Combined Single Request)
# ==========================================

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


def _parse_visitor_data_country(visitor_data: str) -> Optional[str]:
    """
    Extracts Google's true GeoIP 2-letter country code from YouTube VisitorData protobuf
    (outer field 6 -> inner field 1).
    """
    if not visitor_data or not isinstance(visitor_data, str):
        return None
    try:
        unquoted = urllib.parse.unquote(visitor_data.strip())
        padded = unquoted + "=" * ((4 - len(unquoted) % 4) % 4)
        data = base64.urlsafe_b64decode(padded)
    except Exception:
        return None

    def _read_varint(buf: bytes, pos: int) -> Tuple[int, int]:
        val = 0
        shift = 0
        while pos < len(buf):
            b = buf[pos]
            pos += 1
            val |= (b & 0x7F) << shift
            if not (b & 0x80):
                return val, pos
            shift += 7
            if shift > 63:
                break
        raise ValueError("truncated varint")

    def _iter_fields(buf: bytes):
        pos = 0
        n = len(buf)
        while pos < n:
            tag, pos = _read_varint(buf, pos)
            field_num = tag >> 3
            wire_type = tag & 0x07
            if wire_type == 0:
                val, pos = _read_varint(buf, pos)
                yield field_num, wire_type, val
            elif wire_type == 1:
                if pos + 8 > n:
                    break
                yield field_num, wire_type, buf[pos:pos + 8]
                pos += 8
            elif wire_type == 2:
                length, pos = _read_varint(buf, pos)
                if pos + length > n:
                    break
                yield field_num, wire_type, buf[pos:pos + length]
                pos += length
            elif wire_type == 5:
                if pos + 4 > n:
                    break
                yield field_num, wire_type, buf[pos:pos + 4]
                pos += 4
            else:
                break

    try:
        for fnum, wtype, val in _iter_fields(data):
            if fnum == 6 and wtype == 2 and isinstance(val, bytes):
                for sub_num, sub_wtype, sub_val in _iter_fields(val):
                    if sub_num == 1 and sub_wtype == 2 and isinstance(sub_val, bytes):
                        c = sub_val.decode("ascii", errors="ignore").strip().upper()
                        if len(c) == 2 and c.isalpha():
                            return c
    except Exception:
        return None
    return None


def parse_google_sw_data_full(text: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """
    Parses Google/YouTube's perceived (country_code, egress_ip, visitor_data) from /sw.js_data.
    Prefers VisitorData protobuf GeoIP country (inner[13]) over UI storefront country (inner[1]).
    """
    if not text:
        return None, None, None
    idx = text.find("[[")
    if idx == -1:
        return None, None, None
    try:
        arr = json.loads(text[idx:])
        inner = arr[0][2][0][0]
        if not isinstance(inner, list):
            return None, None, None
        country = None
        ip = None
        visitor_data = None
        if len(inner) > 13 and isinstance(inner[13], str) and inner[13].strip():
            visitor_data = inner[13].strip()
            country = _parse_visitor_data_country(visitor_data)
        if not country and len(inner) > 1 and isinstance(inner[1], str):
            c = inner[1].strip().upper()
            if len(c) == 2 and c.isalpha():
                country = c
        if len(inner) > 3 and isinstance(inner[3], str):
            ip = parse_plain_ip(inner[3])
        return country, ip, visitor_data
    except Exception:
        return None, None, None


def parse_google_sw_data(text: str) -> Tuple[Optional[str], Optional[str]]:
    """Backward-compatible wrapper returning (country, egress_ip) from /sw.js_data."""
    country, ip, _ = parse_google_sw_data_full(text)
    return country, ip


def check_outbound_egress(
    proxy_url: Optional[str] = None,
    timeout: float = 3.5,
    session: Optional[Any] = None,
    allow_non_google_geo: bool = False,
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """
    Resolves outbound (country, egress_ip, visitor_data) using keep-alive requests.Session:
    1. Google/YouTube (/sw.js_data) — true country, egress IP & visitorData in 1 request.
    2. Fallback: AWS checkip (egress IP) + api.country.is (only when allow_non_google_geo=True, e.g. direct host from DPI-blocked ISP).
    """
    close_sess = False
    if session is None:
        sess = create_probe_session(proxy_url)
        close_sess = True
    else:
        sess = session

    headers = {"User-Agent": PROBE_CHROME_UA, "Accept-Encoding": "gzip, deflate"}
    country: Optional[str] = None
    ip: Optional[str] = None
    visitor_data: Optional[str] = None

    try:
        for url in GOOGLE_SW_DATA_URLS:
            try:
                resp = sess.get(url, headers=headers, timeout=timeout)
                if resp.status_code == 200 and resp.text:
                    g_country, g_ip, g_vd = parse_google_sw_data_full(resp.text[:32768])
                    if g_country and not country:
                        country = g_country
                    if g_ip and not ip:
                        ip = g_ip
                    if g_vd and not visitor_data:
                        visitor_data = g_vd
                    if country and ip:
                        return country, ip, visitor_data
            except Exception:
                continue

        if allow_non_google_geo and (not country or not ip):
            for url in HOST_COUNTRY_FALLBACK_URLS:
                try:
                    resp = sess.get(url, headers=headers, timeout=min(timeout, 2.5))
                    if resp.status_code == 200:
                        j = resp.json()
                        if isinstance(j, dict):
                            if not country and isinstance(j.get("country"), str):
                                cc = j["country"].strip().upper()
                                if len(cc) == 2 and cc.isalpha():
                                    country = cc
                            if not ip and isinstance(j.get("ip"), str):
                                ip = parse_plain_ip(j["ip"])
                            if country and ip:
                                return country, ip, visitor_data
                except Exception:
                    continue

        if not ip:
            for url in AWS_CHECKIP_URLS:
                try:
                    resp = sess.get(url, headers=headers, timeout=min(timeout, 2.5))
                    if resp.status_code == 200:
                        aws_ip = parse_plain_ip(resp.text[:256])
                        if aws_ip:
                            ip = aws_ip
                            break
                except Exception:
                    continue
    finally:
        if close_sess:
            sess.close()

    return country, ip, visitor_data


def check_outbound_country(
    proxy_url: Optional[str] = None,
    timeout: float = 3.5,
    session: Optional[Any] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Resolves outbound (country, egress_ip). Uses non-Google GeoIP fallback when checking direct host."""
    country, ip, _ = check_outbound_egress(
        proxy_url=proxy_url,
        timeout=timeout,
        session=session,
        allow_non_google_geo=(proxy_url is None),
    )
    return country, ip


# ==========================================
# 3. Deep YouTube Music / 403 / CDN Probes (Keep-Alive + Gzip)
# ==========================================

def probe_ytm_region(
    proxy_url: Optional[str],
    timeout: float = 4.0,
    session: Optional[Any] = None,
) -> Dict[str, Any]:
    """Checks that music.youtube.com is regionally available (handles EU consent wall, rejects 403/sorry/coming-soon)."""
    t0 = time.perf_counter()
    close_sess = False
    sess = session if session is not None else create_probe_session(proxy_url)
    if session is None:
        close_sess = True
    try:
        resp = sess.get(
            PROBE_YTM_HOME_URL,
            headers={
                "User-Agent": PROBE_CHROME_UA,
                "Accept-Language": "en-US,en;q=0.9",
                "Cookie": _YT_CONSENT_COOKIE,
            },
            timeout=timeout,
            allow_redirects=True,
        )
        status = resp.status_code
        final_url = (resp.url or "").lower()
        body = (resp.text or "")[:65536]
        low = body.lower()

        if status != 200:
            return _probe_result(False, status, t0, f"HTTP {status}")
        if "sorry.google.com" in final_url or "/sorry" in final_url:
            return _probe_result(False, 429, t0, "Google Sorry / Captcha")
        if "/coming-soon" in final_url or "coming_soon" in final_url:
            return _probe_result(False, status, t0, "Регион недоступен")
        if "consent.youtube.com" in final_url:
            # EU IP hit consent wall despite SOCS cookie -> region IS supported (EU has YTM), not geo-blocked
            return _probe_result(True, status, t0, "OK (EU)")
        if (
            "not available in your area" in low
            or "youtube music is not available" in low
            or "sorry, youtube music is not optimized" in low
        ):
            return _probe_result(False, status, t0, "Регион недоступен")
        if len(body) < 4000 and "ytcfg" not in low:
            return _probe_result(False, status, t0, "Пустой ответ YTM")
        return _probe_result(True, status, t0, "OK")
    except Exception as e:
        if _is_timeout_error(e):
            return _probe_result(False, None, t0, "Timeout")
        return _probe_result(False, None, t0, type(e).__name__)
    finally:
        if close_sess:
            sess.close()


def probe_ytm_next(
    proxy_url: Optional[str],
    timeout: float = 4.0,
    session: Optional[Any] = None,
) -> Dict[str, Any]:
    """Checks music.youtube.com/youtubei/v1/next (rejects 403 queue/list blocks without faking gl=US)."""
    t0 = time.perf_counter()
    close_sess = False
    sess = session if session is not None else create_probe_session(proxy_url)
    if session is None:
        close_sess = True
    payload = {
        "context": {
            "client": {
                "clientName": "WEB_REMIX",
                "clientVersion": PROBE_YTM_WEB_REMIX_VERSION,
                "hl": "en",
            }
        },
        "videoId": PROBE_NEXT_VIDEO_ID,
        "playlistId": f"RDAMVM{PROBE_NEXT_VIDEO_ID}",
        "isAudioOnly": True,
    }
    try:
        resp = sess.post(
            PROBE_YTM_NEXT_URL,
            json=payload,
            headers={
                "User-Agent": PROBE_CHROME_UA,
                "Origin": "https://music.youtube.com",
                "Referer": "https://music.youtube.com/",
                "X-YouTube-Client-Name": "67",
                "X-YouTube-Client-Version": PROBE_YTM_WEB_REMIX_VERSION,
            },
            timeout=timeout,
        )
        status = resp.status_code
        if status != 200:
            return _probe_result(False, status, t0, f"HTTP {status}")
        data = resp.json()
        if not isinstance(data, dict) or "error" in data:
            return _probe_result(False, status, t0, "API error")
        if "contents" in data or "currentVideoEndpoint" in data:
            return _probe_result(True, status, t0, "OK")
        return _probe_result(False, status, t0, "Нет contents")
    except Exception as e:
        if _is_timeout_error(e):
            return _probe_result(False, None, t0, "Timeout")
        return _probe_result(False, None, t0, type(e).__name__)
    finally:
        if close_sess:
            sess.close()


def probe_ytm_browse(
    proxy_url: Optional[str],
    timeout: float = 4.0,
    session: Optional[Any] = None,
) -> Dict[str, Any]:
    """Checks music.youtube.com/youtubei/v1/browse (FEmusic_home, rejects 403 / empty browse)."""
    t0 = time.perf_counter()
    close_sess = False
    sess = session if session is not None else create_probe_session(proxy_url)
    if session is None:
        close_sess = True
    payload = {
        "context": {
            "client": {
                "clientName": "WEB_REMIX",
                "clientVersion": PROBE_YTM_WEB_REMIX_VERSION,
                "hl": "en",
            }
        },
        "browseId": "FEmusic_home",
    }
    try:
        resp = sess.post(
            PROBE_YTM_BROWSE_URL,
            json=payload,
            headers={
                "User-Agent": PROBE_CHROME_UA,
                "Origin": "https://music.youtube.com",
                "Referer": "https://music.youtube.com/",
                "X-YouTube-Client-Name": "67",
                "X-YouTube-Client-Version": PROBE_YTM_WEB_REMIX_VERSION,
            },
            timeout=timeout,
        )
        status = resp.status_code
        if status != 200:
            return _probe_result(False, status, t0, f"HTTP {status}")
        data = resp.json()
        if isinstance(data, dict) and "error" not in data and "contents" in data:
            return _probe_result(True, status, t0, "OK")
        return _probe_result(False, status, t0, "Нет contents")
    except Exception as e:
        if _is_timeout_error(e):
            return _probe_result(False, None, t0, "Timeout")
        return _probe_result(False, None, t0, type(e).__name__)
    finally:
        if close_sess:
            sess.close()


def probe_ytm_song(
    proxy_url: Optional[str],
    timeout: float = 4.5,
    session: Optional[Any] = None,
) -> Dict[str, Any]:
    """Checks genius.com/api/search/song?q=... (rejects Cloudflare 403 / 429 on lyrics/song lookups)."""
    t0 = time.perf_counter()
    close_sess = False
    sess = session if session is not None else create_probe_session(proxy_url)
    if session is None:
        close_sess = True
    try:
        resp = sess.get(
            PROBE_GENIUS_SONG_URL,
            headers={
                "User-Agent": PROBE_CHROME_UA,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "en-US,en;q=0.9",
                "Referer": "https://genius.com/",
            },
            timeout=timeout,
        )
        status = resp.status_code
        if status != 200:
            return _probe_result(False, status, t0, f"HTTP {status}")
        try:
            data = resp.json()
        except Exception:
            return _probe_result(False, status, t0, "Не JSON (WAF)")
        if isinstance(data, dict) and data.get("meta", {}).get("status") == 200 and "response" in data:
            return _probe_result(True, status, t0, "OK")
        return _probe_result(False, status, t0, "Некорректный ответ")
    except Exception as e:
        if _is_timeout_error(e):
            return _probe_result(False, None, t0, "Timeout")
        return _probe_result(False, None, t0, type(e).__name__)
    finally:
        if close_sess:
            sess.close()


def _fetch_playback_stream_url(
    sess: Any,
    timeout: float = 4.0,
    visitor_data: Optional[str] = None,
) -> Tuple[Optional[str], Optional[int], str]:
    """
    Resolves a direct googlevideo.com/videoplayback URL via InnerTube VISIONOS player.
    Reuses visitor_data (from /sw.js_data) when supplied to eliminate an extra roundtrip.
    Returns (stream_url, http_status, error_reason).
    """
    vd = visitor_data
    if not vd:
        try:
            v_resp = sess.post(
                PROBE_YT_VISITOR_URL,
                json={"context": {"client": {"clientName": "WEB", "clientVersion": "2.20260708.00.00"}}},
                headers={"User-Agent": PROBE_CHROME_UA, "Origin": "https://www.youtube.com"},
                timeout=min(timeout, 2.2),
            )
            if v_resp.status_code == 403:
                return None, 403, "HTTP 403 (visitor)"
            if v_resp.status_code == 200:
                v_json = v_resp.json()
                cand_vd = v_json.get("responseContext", {}).get("visitorData")
                if isinstance(cand_vd, str) and cand_vd:
                    vd = cand_vd
        except Exception:
            pass

    vis_ctx: Dict[str, Any] = {
        "clientName": "VISIONOS",
        "clientVersion": "1.02",
        "deviceMake": "Apple",
        "deviceModel": "RealityDevice17,1",
        "userAgent": PROBE_VISIONOS_UA,
        "osName": "visionOS",
        "osVersion": "26.5.23O471",
        "hl": "en",
        "gl": "US",
    }
    if vd:
        vis_ctx["visitorData"] = vd
    sts = int(time.time() / 86400)
    p_payload = {
        "context": {"client": vis_ctx},
        "videoId": PROBE_PLAYBACK_VIDEO_ID,
        "contentCheckOk": True,
        "racyCheckOk": True,
        "playbackContext": {
            "contentPlaybackContext": {
                "html5Preference": "HTML5_PREF_WANTS",
                "signatureTimestamp": sts if sts > 20000 else 20724,
            }
        },
    }
    try:
        p_resp = sess.post(
            PROBE_YT_PLAYER_URL,
            json=p_payload,
            headers={
                "User-Agent": PROBE_VISIONOS_UA,
                "X-YouTube-Client-Name": "101",
                "X-YouTube-Client-Version": "1.02",
                "Origin": "https://www.youtube.com",
            },
            timeout=min(timeout, 3.5),
        )
        if p_resp.status_code != 200:
            return None, p_resp.status_code, f"HTTP {p_resp.status_code} (player)"
        p_data = p_resp.json()
    except Exception as e:
        if _is_timeout_error(e):
            return None, None, "Timeout"
        return None, None, type(e).__name__

    playability = p_data.get("playabilityStatus", {}) if isinstance(p_data, dict) else {}
    play_st = str(playability.get("status", "")).upper()
    if play_st != "OK":
        return None, 200, play_st or "UNPLAYABLE"

    sd = p_data.get("streamingData", {}) if isinstance(p_data, dict) else {}
    fmts = [f for f in (sd.get("adaptiveFormats", []) + sd.get("formats", [])) if isinstance(f, dict) and f.get("url")]
    audio_fmts = [f for f in fmts if "audio" in str(f.get("mimeType", "")).lower()]
    # Prefer larger format so CDN speed probe has enough bytes for a clean 256-512 KB range read
    pool = audio_fmts or fmts
    if not pool:
        return None, 200, "Нет потока"
    chosen = max(pool, key=lambda f: int(f.get("contentLength") or f.get("bitrate") or 0))
    return str(chosen["url"]), 200, "OK"


def probe_ytm_videoplayback(
    proxy_url: Optional[str],
    timeout: float = 4.5,
    session: Optional[Any] = None,
    visitor_data: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Verifies real media streaming via InnerTube player (VISIONOS) + ranged GET on googlevideo.com/videoplayback.
    Reuses visitor_data if provided and returns stream_url for zero-overhead speed benchmarking.
    """
    t0 = time.perf_counter()
    close_sess = False
    sess = session if session is not None else create_probe_session(proxy_url)
    if session is None:
        close_sess = True
    try:
        stream_url, st, err = _fetch_playback_stream_url(sess, timeout=timeout, visitor_data=visitor_data)
        if not stream_url:
            return _probe_result(False, st, t0, err)

        pb_resp = sess.get(
            stream_url,
            headers={
                "User-Agent": PROBE_VISIONOS_UA,
                "Range": "bytes=0-1023",
            },
            timeout=min(timeout, 3.0),
        )
        pb_status = pb_resp.status_code
        if pb_status in (200, 206) and len(pb_resp.content) > 0:
            return _probe_result(True, pb_status, t0, "OK", extra={"stream_url": stream_url})
        return _probe_result(False, pb_status, t0, f"HTTP {pb_status}")
    except Exception as e:
        if _is_timeout_error(e):
            return _probe_result(False, None, t0, "Timeout")
        return _probe_result(False, None, t0, type(e).__name__)
    finally:
        if close_sess:
            sess.close()


def probe_cdn_speed(
    proxy_url: Optional[str],
    sample_bytes: int = 524288,
    max_read_seconds: float = 1.8,
    timeout: float = 4.0,
    session: Optional[Any] = None,
    stream_url: Optional[str] = None,
    visitor_data: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Measures real sustained download throughput (KB/s) from googlevideo.com/videoplayback.
    - Fast 20 MB/s node reads 512 KB in ~25ms.
    - Slow 100 KB/s node stops cleanly at max_read_seconds (1.8s) and reports accurate throughput.
    """
    t0 = time.perf_counter()
    close_sess = False
    sess = session if session is not None else create_probe_session(proxy_url)
    if session is None:
        close_sess = True
    try:
        url = stream_url
        if not url:
            url, st, err = _fetch_playback_stream_url(sess, timeout=timeout, visitor_data=visitor_data)
            if not url:
                return _probe_result(False, st, t0, err, extra={"speed_kbps": 0})

        end_byte = max(65535, int(sample_bytes) - 1)
        req_start = time.perf_counter()
        resp = sess.get(
            url,
            headers={
                "User-Agent": PROBE_VISIONOS_UA,
                "Range": f"bytes=0-{end_byte}",
            },
            stream=True,
            timeout=(min(timeout, 2.5), min(timeout, 2.5)),
        )
        try:
            st = resp.status_code
            if st not in (200, 206):
                return _probe_result(False, st, t0, f"HTTP {st}", extra={"speed_kbps": 0})

            got_bytes = 0
            first_byte_t: Optional[float] = None
            deadline = time.perf_counter() + max(0.5, float(max_read_seconds))
            for chunk in resp.iter_content(chunk_size=32768):
                if not chunk:
                    continue
                now = time.perf_counter()
                if first_byte_t is None:
                    first_byte_t = now
                got_bytes += len(chunk)
                if got_bytes >= sample_bytes or now >= deadline:
                    break

            if got_bytes <= 0:
                return _probe_result(False, st, t0, "0 bytes", extra={"speed_kbps": 0})

            end_t = time.perf_counter()
            # Blend total transfer time (penalizing terrible TTFB slightly) with sustained stream time
            total_dt = max(0.015, end_t - req_start)
            stream_dt = max(0.01, end_t - (first_byte_t or req_start))
            eff_dt = (total_dt * 0.35) + (stream_dt * 0.65)
            speed_kbps = max(1, int(round((got_bytes / 1024.0) / eff_dt)))
            return _probe_result(
                True,
                st,
                t0,
                f"{speed_kbps / 1024.0:.1f} MB/s" if speed_kbps >= 1024 else f"{speed_kbps} KB/s",
                extra={"speed_kbps": speed_kbps, "bytes_read": got_bytes},
            )
        finally:
            resp.close()
    except Exception as e:
        if _is_timeout_error(e):
            return _probe_result(False, None, t0, "Timeout", extra={"speed_kbps": 0})
        return _probe_result(False, None, t0, type(e).__name__, extra={"speed_kbps": 0})
    finally:
        if close_sess:
            sess.close()


_DEEP_PROBE_FUNCS: Dict[str, Callable[..., Dict[str, Any]]] = {
    "check_ytm_region": probe_ytm_region,
    "check_ytm_next": probe_ytm_next,
    "check_ytm_browse": probe_ytm_browse,
    "check_ytm_song": probe_ytm_song,
    "check_ytm_videoplayback": probe_ytm_videoplayback,
}


def run_node_deep_filters(
    proxy_url: Optional[str],
    filters: Dict[str, Any],
    stop_on_fail: bool = True,
    timeout: float = 4.2,
    session: Optional[Any] = None,
    visitor_data: Optional[str] = None,
) -> Tuple[bool, Dict[str, Dict[str, Any]]]:
    """
    Runs all enabled deep YouTube Music / 403 probes CONCURRENTLY through proxy_url
    using a shared keep-alive session (3-5x faster than sequential probing).
    """
    enabled_keys = [k for k in DEEP_FILTER_KEYS if bool(filters.get(k, False))]
    if not enabled_keys:
        return True, {}

    close_sess = False
    sess = session if session is not None else create_probe_session(proxy_url, pool_size=len(enabled_keys) + 2)
    if session is None:
        close_sess = True

    results: Dict[str, Dict[str, Any]] = {}
    all_ok = True

    def _run_one(key: str) -> Dict[str, Any]:
        fn = _DEEP_PROBE_FUNCS[key]
        if key == "check_ytm_videoplayback":
            return fn(proxy_url, timeout=timeout, session=sess, visitor_data=visitor_data)
        # Banned datacenter IPs tarpit /youtubei/v1/next for 6-9s before returning 403 Sorry;
        # clean nodes reply in <1.5s, so cap timeout tightly when filtering pools.
        if key == "check_ytm_next" and stop_on_fail:
            return fn(proxy_url, timeout=min(timeout, 3.2), session=sess)
        return fn(proxy_url, timeout=timeout, session=sess)

    try:
        if len(enabled_keys) == 1:
            k = enabled_keys[0]
            res = _run_one(k)
            results[k] = res
            return bool(res.get("ok")), results

        ex = ThreadPoolExecutor(max_workers=len(enabled_keys))
        try:
            fut_map = {ex.submit(_run_one, k): k for k in enabled_keys}
            for fut in as_completed(fut_map):
                key = fut_map[fut]
                try:
                    res = fut.result()
                except Exception as e:
                    res = {"ok": False, "status": None, "ms": 0, "reason": type(e).__name__}
                results[key] = res
                if not res.get("ok"):
                    all_ok = False
                    if stop_on_fail:
                        for other in fut_map:
                            other.cancel()
                        return False, results
        finally:
            ex.shutdown(wait=not (stop_on_fail and not all_ok), cancel_futures=True)
    finally:
        if close_sess:
            # Delay close only if detached futures are still finishing; otherwise close cleanly now
            if not (stop_on_fail and not all_ok):
                sess.close()

    return all_ok, results
