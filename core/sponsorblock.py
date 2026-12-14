# -*- coding: utf-8 -*-
"""
core/sponsorblock.py
Lightweight, zero-heavy-import SponsorBlock API client supporting ALL segment categories
(sponsor, selfpromo, interaction, intro, outro, preview, filler, music_offtopic, hook,
poi_highlight, exclusive_access, chapter).
"""

from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

logger = logging.getLogger("core.sponsorblock")

SPONSORBLOCK_API_URL = "https://sponsor.ajay.app/api/skipSegments"

# All official SponsorBlock categories with localized labels and muted dark-console colors
SPONSORBLOCK_CATEGORIES: Dict[str, Dict[str, str]] = {
    "sponsor":          {"label": "Реклама",           "color": "#2f8f3f"},
    "selfpromo":        {"label": "Самореклама",       "color": "#9e9234"},
    "interaction":      {"label": "Интерактив",        "color": "#8a4da8"},
    "intro":            {"label": "Интро / пауза",     "color": "#2f8c96"},
    "outro":            {"label": "Аутро / титры",     "color": "#476fa8"},
    "preview":          {"label": "Превью / пересказ", "color": "#3a7ca5"},
    "filler":           {"label": "Вода / оффтоп",     "color": "#755799"},
    "music_offtopic":   {"label": "Не музыка",         "color": "#b07436"},
    "hook":             {"label": "Хук / вступление",  "color": "#5670a6"},
    "poi_highlight":    {"label": "Хайлайт",           "color": "#b5456f"},
    "exclusive_access": {"label": "Эксклюзив",         "color": "#2c7a5c"},
    "chapter":          {"label": "Глава (SB)",        "color": "#6b7280"},
}

ALL_SPONSORBLOCK_CATEGORY_KEYS: List[str] = list(SPONSORBLOCK_CATEGORIES.keys())
ALL_SPONSORBLOCK_ACTION_TYPES: List[str] = ["skip", "mute", "poi", "chapter", "full"]

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def normalize_sponsorblock_segments(raw_items: Any, duration: Optional[float] = None) -> List[Dict[str, Any]]:
    """
    Validates and normalizes raw SponsorBlock JSON segment entries into clean dicts.
    Strictly filters malformed/out-of-range segments.
    """
    if not isinstance(raw_items, list):
        return []

    dur_limit = float(duration) if (duration is not None and duration > 0) else None
    out: List[Dict[str, Any]] = []
    seen_uuids = set()

    for idx, item in enumerate(raw_items):
        if not isinstance(item, dict):
            continue
        category = str(item.get("category") or "").strip().lower()
        if not category:
            continue
        action_type = str(item.get("actionType") or item.get("action_type") or "skip").strip().lower()
        seg = item.get("segment")
        if not isinstance(seg, (list, tuple)) or len(seg) < 2:
            continue
        try:
            start = float(seg[0])
            end = float(seg[1])
        except (TypeError, ValueError):
            continue
        if not (start == start and end == end):  # NaN guard
            continue
        if start < 0.0:
            start = 0.0
        if end < start:
            end = start
        if dur_limit is not None:
            if start > dur_limit:
                continue
            end = min(end, dur_limit)

        is_poi = (action_type == "poi" or category == "poi_highlight")
        if not is_poi and action_type != "full" and (end - start) < 0.2:
            continue

        uuid_str = str(item.get("UUID") or item.get("uuid") or f"sb_{idx}_{category}_{start:.2f}")
        if uuid_str in seen_uuids:
            continue
        seen_uuids.add(uuid_str)

        meta = SPONSORBLOCK_CATEGORIES.get(category, {"label": category, "color": "#888888"})
        desc = str(item.get("description") or "").strip()
        is_cuttable = (action_type in ("skip", "mute") and category != "chapter" and (end - start) >= 0.2)

        out.append({
            "uuid": uuid_str,
            "category": category,
            "label": desc if (category == "chapter" and desc) else meta["label"],
            "category_label": meta["label"],
            "description": desc,
            "color": meta["color"],
            "action_type": action_type,
            "start_time": round(start, 3),
            "end_time": round(end, 3),
            "is_poi": is_poi,
            "is_cuttable": is_cuttable,
        })

    out.sort(key=lambda s: (s["start_time"], s["end_time"]))
    return out


def fetch_sponsorblock_segments(
    video_id: str,
    proxy_url: Optional[str] = None,
    duration: Optional[float] = None,
    timeout: float = 3.5,
) -> List[Dict[str, Any]]:
    """
    Fetches all SponsorBlock segments for a YouTube video ID.
    Tries direct first (fast), then proxy fallback; returns [] on 404 or network failure.
    """
    vid = str(video_id or "").strip()
    if not _VIDEO_ID_RE.match(vid):
        return []

    params = urllib.parse.urlencode({
        "videoID": vid,
        "categories": json.dumps(ALL_SPONSORBLOCK_CATEGORY_KEYS, separators=(",", ":")),
        "actionTypes": json.dumps(ALL_SPONSORBLOCK_ACTION_TYPES, separators=(",", ":")),
    })
    url = f"{SPONSORBLOCK_API_URL}?{params}"
    headers = {
        "User-Agent": "yt-dlp-wrapper/2.1",
        "Accept": "application/json",
    }

    attempts: List[Optional[str]] = [None]
    if proxy_url:
        attempts.append(proxy_url)

    for px in attempts:
        try:
            handlers = [urllib.request.ProxyHandler({"http": px, "https": px})] if px else [urllib.request.ProxyHandler({})]
            opener = urllib.request.build_opener(*handlers)
            req = urllib.request.Request(url, headers=headers)
            with opener.open(req, timeout=timeout) as resp:
                raw_bytes = resp.read()
                payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                return normalize_sponsorblock_segments(payload, duration=duration)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return []
            logger.debug("SponsorBlock HTTP %s for %s (proxy=%s)", e.code, vid, bool(px))
        except Exception as e:
            logger.debug("SponsorBlock fetch failed for %s (proxy=%s): %s", vid, bool(px), e)

    return []
