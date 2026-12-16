# -*- coding: utf-8 -*-
"""
network/clash_client.py
Lightweight stdlib keep-alive REST API client for sing-box Clash controller (http://127.0.0.1:9090).
Uses http.client directly (zero requests/urllib3/OpenSSL/charset_normalizer RAM overhead in Daemon)
and connects strictly to loopback so Windows system proxies (e.g. 127.0.0.1:10808) NEVER intercept it.
"""

from __future__ import annotations

import http.client
import json
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from typing import Optional, Dict, Any, Tuple, Set

from .singbox_config import get_safe_node_tag

_RETRYABLE_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    http.client.CannotSendRequest,
    http.client.ResponseNotReady,
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
)


class ClashApiClient:
    def __init__(self, api_port: int = 9090, host: str = "127.0.0.1", pool_size: int = 8):
        self.api_port = int(api_port)
        self.host = host
        self.base_url = f"http://{host}:{self.api_port}"
        self._pool_size = max(1, int(pool_size))
        self._tls = threading.local()
        self._conns_lock = threading.Lock()
        self._conns: Set[http.client.HTTPConnection] = set()
        self._ping_pool: Optional[ThreadPoolExecutor] = None

    def _get_conn(self, timeout: float) -> http.client.HTTPConnection:
        conn: Optional[http.client.HTTPConnection] = getattr(self._tls, "conn", None)
        if conn is not None:
            conn.timeout = timeout
            if conn.sock is not None:
                try:
                    conn.sock.settimeout(timeout)
                except OSError:
                    self._drop_conn(conn)
                    conn = None
        if conn is None:
            conn = http.client.HTTPConnection(self.host, self.api_port, timeout=timeout)
            self._tls.conn = conn
            with self._conns_lock:
                self._conns.add(conn)
        return conn

    def _drop_conn(self, conn: Optional[http.client.HTTPConnection]) -> None:
        if conn is None:
            return
        if getattr(self._tls, "conn", None) is conn:
            self._tls.conn = None
        with self._conns_lock:
            self._conns.discard(conn)
        try:
            conn.close()
        except Exception:
            pass

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: Optional[bytes] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: float = 2.0,
    ) -> Tuple[int, bytes]:
        req_headers = {"Connection": "keep-alive"}
        if headers:
            req_headers.update(headers)

        last_exc: Optional[Exception] = None
        for attempt in range(2):
            conn = self._get_conn(timeout)
            try:
                conn.request(method, path, body=body, headers=req_headers)
                resp = conn.getresponse()
                data = resp.read()
                status = resp.status
                if resp.will_close:
                    self._drop_conn(conn)
                return status, data
            except _RETRYABLE_ERRORS as exc:
                self._drop_conn(conn)
                last_exc = exc
                if attempt == 0:
                    continue
                raise
            except Exception:
                self._drop_conn(conn)
                raise
        if last_exc is not None:
            raise last_exc
        raise ConnectionError("Clash API request failed")

    def _get_ping_pool(self) -> ThreadPoolExecutor:
        pool = self._ping_pool
        if pool is not None:
            return pool
        with self._conns_lock:
            if self._ping_pool is None:
                workers = min(32, max(4, self._pool_size * 2))
                self._ping_pool = ThreadPoolExecutor(
                    max_workers=workers,
                    thread_name_prefix="ClashPing",
                )
            return self._ping_pool

    def close(self) -> None:
        with self._conns_lock:
            conns = list(self._conns)
            self._conns.clear()
            pool = self._ping_pool
            self._ping_pool = None
        self._tls = threading.local()
        if pool is not None:
            try:
                pool.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass

    def is_alive(self, timeout: float = 0.8) -> bool:
        try:
            status, _ = self._request("GET", "/version", timeout=timeout)
            return status in (200, 204)
        except Exception:
            return False

    def get_proxies(self, timeout: float = 2.0) -> Dict[str, Any]:
        try:
            status, data = self._request("GET", "/proxies", timeout=timeout)
            if status == 200 and data:
                parsed = json.loads(data.decode("utf-8", errors="replace"))
                return parsed if isinstance(parsed, dict) else {}
        except Exception:
            pass
        return {}

    def get_current_proxy(self, selector: str = "GLOBAL") -> Optional[str]:
        proxies = self.get_proxies().get("proxies", {})
        return proxies.get(selector, {}).get("now")

    def select_proxy(self, node_tag: str, selector: str = "GLOBAL", timeout: float = 2.0) -> bool:
        safe_tag = get_safe_node_tag(node_tag)
        quoted_sel = urllib.parse.quote(selector, safe="")
        path = f"/proxies/{quoted_sel}"
        payload = json.dumps({"name": safe_tag}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            status, _ = self._request(
                "PUT",
                path,
                body=payload,
                headers={"Content-Type": "application/json"},
                timeout=timeout,
            )
            return status in (200, 204)
        except Exception:
            return False

    def ping_proxy(
        self,
        node_tag: str,
        target_url: str = "https://www.youtube.com/generate_204",
        timeout_ms: int = 2500,
    ) -> Optional[int]:
        safe_tag = get_safe_node_tag(node_tag)
        encoded_url = urllib.parse.quote(target_url, safe="")
        quoted_tag = urllib.parse.quote(safe_tag, safe="")
        path = f"/proxies/{quoted_tag}/delay?url={encoded_url}&timeout={int(timeout_ms)}"
        try:
            status, data = self._request("GET", path, timeout=(timeout_ms / 1000.0) + 1.2)
            if status != 200 or not data:
                return None
            parsed = json.loads(data.decode("utf-8", errors="replace"))
            delay = parsed.get("delay") if isinstance(parsed, dict) else None
            return int(delay) if delay is not None else None
        except Exception:
            return None

    def ping_youtube(self, node_tag: str, timeout_ms: int = 2500) -> Optional[int]:
        return self.ping_proxy(node_tag, target_url="https://www.youtube.com/generate_204", timeout_ms=timeout_ms)

    def ping_youtube_music(self, node_tag: str, timeout_ms: int = 2500) -> Optional[int]:
        return self.ping_proxy(node_tag, target_url="https://music.youtube.com/generate_204", timeout_ms=timeout_ms)

    def ping_services(
        self,
        node_tag: str,
        timeout_ms: int = 2500,
        parallel: bool = False,
    ) -> Dict[str, Optional[int]]:
        """
        Pings YouTube and YouTube Music through Clash API.
        When parallel=True, fires both concurrently (1 RTT instead of 2 for live nodes).
        When parallel=False (default), fast-fails on YouTube before testing YTM.
        """
        if parallel:
            # Reuse a persistent worker pool so both threads preserve HTTP keep-alive connections
            # in self._tls instead of spawning 2 OS threads + 2 fresh TCP sockets per node.
            pool = self._get_ping_pool()
            try:
                f_ytm = pool.submit(self.ping_youtube_music, node_tag, timeout_ms)
            except RuntimeError:
                yt_delay = self.ping_youtube(node_tag, timeout_ms=timeout_ms)
                ytm_delay = self.ping_youtube_music(node_tag, timeout_ms=timeout_ms)
                return {"youtube": yt_delay, "youtube_music": ytm_delay}
            yt_delay = self.ping_youtube(node_tag, timeout_ms=timeout_ms)
            ytm_delay = f_ytm.result()
            return {"youtube": yt_delay, "youtube_music": ytm_delay}

        yt_delay = self.ping_youtube(node_tag, timeout_ms=timeout_ms)
        if yt_delay is not None:
            ytm_delay = self.ping_youtube_music(node_tag, timeout_ms=timeout_ms)
        else:
            ytm_delay = None
        return {
            "youtube": yt_delay,
            "youtube_music": ytm_delay,
        }
