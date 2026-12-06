# -*- coding: utf-8 -*-
"""
Scraper package (YouTube & YouTube Music only).
Heavy scrapers (YtdlpFallback / ScraperPipeline) are loaded lazily via PEP 562 __getattr__
so importing scraper.models inside the lightweight Resident Daemon never imports yt_dlp or mutagen.
"""

from .models import (
    MediaMetadata,
    StreamFormat,
    PlaylistEntry,
    Chapter,
    SubtitleTrack,
    AudioTrack,
    Platform,
    MediaType,
    ScrapeResult,
    sanitize_filename,
)
from .session import (
    ScraperException,
    GeoBlockError,
    LoginRequiredError,
    RateLimitError,
    ContentNotFoundError,
    ScraperNetworkError,
)
from .cache import MetadataCache, get_metadata_cache

__all__ = [
    "MediaMetadata",
    "StreamFormat",
    "PlaylistEntry",
    "Chapter",
    "SubtitleTrack",
    "AudioTrack",
    "Platform",
    "MediaType",
    "ScrapeResult",
    "sanitize_filename",
    "ScraperException",
    "GeoBlockError",
    "LoginRequiredError",
    "RateLimitError",
    "ContentNotFoundError",
    "ScraperNetworkError",
    "MetadataCache",
    "get_metadata_cache",
    "YouTubeScraper",
    "YtdlpFallback",
    "ScraperPipeline",
]


def __getattr__(name: str):
    if name == "YouTubeScraper":
        from .youtube import YouTubeScraper
        return YouTubeScraper
    if name == "YtdlpFallback":
        from .ytdlp_fallback import YtdlpFallback
        return YtdlpFallback
    if name == "ScraperPipeline":
        from .pipeline import ScraperPipeline
        return ScraperPipeline
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
