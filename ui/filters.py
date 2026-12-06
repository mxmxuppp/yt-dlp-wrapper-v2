# -*- coding: utf-8 -*-
"""
ui/filters.py
URL validation and normalization strictly for YouTube and YouTube Music.
(Watch, Shorts, Live, Embed, Playlist, youtu.be, music.youtube.com).
Zero Instagram support.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional


@dataclass
class FilterResult:
    is_valid: bool
    platform: Optional[str] = None    # 'youtube' | 'youtube_music'
    media_id: Optional[str] = None
    media_type: Optional[str] = None  # 'video' | 'shorts' | 'track' | 'live' | 'playlist'
    clean_url: Optional[str] = None
    raw_input: str = ""


YT_WATCH_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.)?youtube\.com/watch\?(?:.*&)?v=([a-zA-Z0-9_-]{11})",
    re.IGNORECASE,
)
YT_SHORTS_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.)?youtube\.com/shorts/([a-zA-Z0-9_-]{11})",
    re.IGNORECASE,
)
YTM_RE = re.compile(
    r"(?:https?://)?music\.youtube\.com/watch\?(?:.*&)?v=([a-zA-Z0-9_-]{11})",
    re.IGNORECASE,
)
YTM_PLAYLIST_RE = re.compile(
    r"(?:https?://)?music\.youtube\.com/playlist\?(?:.*&)?list=([a-zA-Z0-9_-]+)",
    re.IGNORECASE,
)
YOUTU_BE_RE = re.compile(
    r"(?:https?://)?youtu\.be/([a-zA-Z0-9_-]{11})",
    re.IGNORECASE,
)
YT_PLAYLIST_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.)?youtube\.com/playlist\?(?:.*&)?list=([a-zA-Z0-9_-]+)",
    re.IGNORECASE,
)
YT_LIVE_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.)?youtube\.com/live/([a-zA-Z0-9_-]{11})",
    re.IGNORECASE,
)
YT_EMBED_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.)?youtube\.com/embed/([a-zA-Z0-9_-]{11})",
    re.IGNORECASE,
)


def filter_media_url(raw_text: str) -> FilterResult:
    """Validates and cleans YouTube / YouTube Music URLs."""
    text = (raw_text or "").strip()
    if not text:
        return FilterResult(is_valid=False, raw_input=raw_text or "")

    # 1. YouTube Music track
    m = YTM_RE.search(text)
    if m:
        vid = m.group(1)
        return FilterResult(True, "youtube_music", vid, "track", f"https://music.youtube.com/watch?v={vid}", raw_text)

    # 2. YouTube Music playlist
    m = YTM_PLAYLIST_RE.search(text)
    if m:
        pid = m.group(1)
        return FilterResult(True, "youtube_music", pid, "playlist", f"https://music.youtube.com/playlist?list={pid}", raw_text)

    # 3. YouTube Shorts
    m = YT_SHORTS_RE.search(text)
    if m:
        vid = m.group(1)
        return FilterResult(True, "youtube", vid, "shorts", f"https://www.youtube.com/shorts/{vid}", raw_text)

    # 4. YouTube Playlist
    m = YT_PLAYLIST_RE.search(text)
    if m:
        pid = m.group(1)
        return FilterResult(True, "youtube", pid, "playlist", f"https://www.youtube.com/playlist?list={pid}", raw_text)

    # 5. YouTube Live
    m = YT_LIVE_RE.search(text)
    if m:
        vid = m.group(1)
        return FilterResult(True, "youtube", vid, "live", f"https://www.youtube.com/watch?v={vid}", raw_text)

    # 6. YouTube Embed
    m = YT_EMBED_RE.search(text)
    if m:
        vid = m.group(1)
        return FilterResult(True, "youtube", vid, "video", f"https://www.youtube.com/watch?v={vid}", raw_text)

    # 7. YouTube Watch
    m = YT_WATCH_RE.search(text)
    if m:
        vid = m.group(1)
        return FilterResult(True, "youtube", vid, "video", f"https://www.youtube.com/watch?v={vid}", raw_text)

    # 8. youtu.be short link
    m = YOUTU_BE_RE.search(text)
    if m:
        vid = m.group(1)
        return FilterResult(True, "youtube", vid, "video", f"https://www.youtube.com/watch?v={vid}", raw_text)

    return FilterResult(is_valid=False, raw_input=raw_text)
