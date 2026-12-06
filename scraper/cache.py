# -*- coding: utf-8 -*-
"""
scraper/cache.py
Thread-safe in-memory TTL metadata cache for YouTube & YouTube Music.
"""

from __future__ import annotations

import re
import time
import threading
import urllib.parse
from typing import Dict, Optional, Tuple

from .models import MediaMetadata


def normalize_cache_key(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlparse(raw)
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/")
    query = urllib.parse.parse_qs(parsed.query)

    if "youtube.com" in netloc or "youtu.be" in netloc:
        prefix = "ytm" if "music.youtube.com" in netloc else "yt"
        if "v" in query and query["v"]:
            return f"{prefix}:{query['v'][0]}"
        if "list" in query and query["list"] and "/playlist" in path:
            return f"{prefix}:pl:{query['list'][0]}"
        if "youtu.be" in netloc and len(path) > 1:
            return f"{prefix}:{path.lstrip('/').split('/')[0]}"
        m = re.search(r"/(?:shorts|live|embed)/([a-zA-Z0-9_-]{11})", path)
        if m:
            return f"{prefix}:{m.group(1)}"

    return raw.lower()


class MetadataCache:
    def __init__(self, ttl_seconds: int = 300, max_size: int = 128):
        self.ttl_seconds = ttl_seconds
        self.max_size = max_size
        self._store: Dict[str, Tuple[float, MediaMetadata]] = {}
        self._lock = threading.RLock()

    def get(self, url: str) -> Optional[MediaMetadata]:
        key = normalize_cache_key(url)
        if not key:
            return None
        with self._lock:
            entry = self._store.get(key)
            if not entry:
                return None
            expires_at, meta = entry
            if time.time() > expires_at:
                del self._store[key]
                return None
            return meta

    def set(self, url: str, metadata: MediaMetadata, ttl: Optional[int] = None) -> None:
        key = normalize_cache_key(url)
        if not key:
            return
        expires_at = time.time() + (ttl if ttl is not None else self.ttl_seconds)
        with self._lock:
            if len(self._store) >= self.max_size and key not in self._store:
                oldest_key = min(self._store, key=lambda k: self._store[k][0])
                del self._store[oldest_key]
            self._store[key] = (expires_at, metadata)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


_cache_instance = MetadataCache()


def get_metadata_cache() -> MetadataCache:
    return _cache_instance
