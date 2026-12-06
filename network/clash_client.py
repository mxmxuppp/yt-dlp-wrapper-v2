# -*- coding: utf-8 -*-
"""
network/clash_client.py
Lightweight REST API client for sing-box Clash controller (http://127.0.0.1:9090).
Checks YouTube and YouTube Music only (zero Instagram).
"""

from __future__ import annotations

import json
import urllib.request
import urllib.parse
from typing import Optional, Dict, Any

from .singbox_config import get_safe_node_tag


class ClashApiClient:
    def __init__(self, api_port: int = 9090, host: str = "127.0.0.1"):
        self.api_port = api_port
        self.host = host
        self.base_url = f"http://{host}:{api_port}"

    def is_alive(self, timeout: float = 0.8) -> bool:
        req = urllib.request.Request(f"{self.base_url}/version", method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status in (200, 204)
        except Exception:
            return False

    def get_proxies(self, timeout: float = 2.0) -> Dict[str, Any]:
        req = urllib.request.Request(f"{self.base_url}/proxies", method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception:
            return {}

    def get_current_proxy(self, selector: str = "GLOBAL") -> Optional[str]:
        proxies = self.get_proxies().get("proxies", {})
        return proxies.get(selector, {}).get("now")

    def select_proxy(self, node_tag: str, selector: str = "GLOBAL", timeout: float = 2.0) -> bool:
        safe_tag = get_safe_node_tag(node_tag)
        quoted_sel = urllib.parse.quote(selector, safe="")
        url = f"{self.base_url}/proxies/{quoted_sel}"
        payload = json.dumps({"name": safe_tag}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="PUT",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status in (200, 204)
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
        req_url = f"{self.base_url}/proxies/{quoted_tag}/delay?url={encoded_url}&timeout={timeout_ms}"
        req = urllib.request.Request(req_url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=(timeout_ms / 1000.0) + 1.5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                delay = data.get("delay")
                return int(delay) if delay is not None else None
        except Exception:
            return None

    def ping_youtube(self, node_tag: str, timeout_ms: int = 2500) -> Optional[int]:
        return self.ping_proxy(node_tag, target_url="https://www.youtube.com/generate_204", timeout_ms=timeout_ms)

    def ping_youtube_music(self, node_tag: str, timeout_ms: int = 2500) -> Optional[int]:
        return self.ping_proxy(node_tag, target_url="https://music.youtube.com/generate_204", timeout_ms=timeout_ms)

    def ping_services(self, node_tag: str, timeout_ms: int = 2500) -> Dict[str, Optional[int]]:
        """Fast-fail ping for YouTube and YouTube Music only."""
        yt_delay = self.ping_youtube(node_tag, timeout_ms=timeout_ms)
        if yt_delay is not None:
            ytm_delay = self.ping_youtube_music(node_tag, timeout_ms=timeout_ms)
        else:
            ytm_delay = None
        return {
            "youtube": yt_delay,
            "youtube_music": ytm_delay,
        }
