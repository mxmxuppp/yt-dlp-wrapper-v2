# -*- coding: utf-8 -*-
"""
network/clash_client.py
Pooled HTTP keep-alive REST API client for sing-box Clash controller (http://127.0.0.1:9090).
Uses trust_env=False so Windows system proxies (e.g. 127.0.0.1:10808) NEVER intercept local API calls.
"""

from __future__ import annotations

import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from typing import Optional, Dict, Any

import requests
from requests.adapters import HTTPAdapter

from .singbox_config import get_safe_node_tag


class ClashApiClient:
    def __init__(self, api_port: int = 9090, host: str = "127.0.0.1", pool_size: int = 64):
        self.api_port = int(api_port)
        self.host = host
        self.base_url = f"http://{host}:{self.api_port}"
        self._session = requests.Session()
        self._session.trust_env = False
        adapter = HTTPAdapter(pool_connections=4, pool_maxsize=max(8, int(pool_size)), max_retries=0)
        self._session.mount("http://", adapter)

    def close(self) -> None:
        try:
            self._session.close()
        except Exception:
            pass

    def is_alive(self, timeout: float = 0.8) -> bool:
        try:
            resp = self._session.get(f"{self.base_url}/version", timeout=timeout)
            return resp.status_code in (200, 204)
        except Exception:
            return False

    def get_proxies(self, timeout: float = 2.0) -> Dict[str, Any]:
        try:
            resp = self._session.get(f"{self.base_url}/proxies", timeout=timeout)
            if resp.status_code == 200:
                data = resp.json()
                return data if isinstance(data, dict) else {}
        except Exception:
            pass
        return {}

    def get_current_proxy(self, selector: str = "GLOBAL") -> Optional[str]:
        proxies = self.get_proxies().get("proxies", {})
        return proxies.get(selector, {}).get("now")

    def select_proxy(self, node_tag: str, selector: str = "GLOBAL", timeout: float = 2.0) -> bool:
        safe_tag = get_safe_node_tag(node_tag)
        quoted_sel = urllib.parse.quote(selector, safe="")
        url = f"{self.base_url}/proxies/{quoted_sel}"
        try:
            resp = self._session.put(url, json={"name": safe_tag}, timeout=timeout)
            return resp.status_code in (200, 204)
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
        req_url = f"{self.base_url}/proxies/{quoted_tag}/delay?url={encoded_url}&timeout={int(timeout_ms)}"
        try:
            resp = self._session.get(req_url, timeout=(timeout_ms / 1000.0) + 1.2)
            if resp.status_code != 200:
                return None
            data = resp.json()
            delay = data.get("delay")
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
            with ThreadPoolExecutor(max_workers=2) as ex:
                f_yt = ex.submit(self.ping_youtube, node_tag, timeout_ms)
                f_ytm = ex.submit(self.ping_youtube_music, node_tag, timeout_ms)
                yt_delay = f_yt.result()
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
