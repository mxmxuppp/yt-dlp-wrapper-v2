# -*- coding: utf-8 -*-
"""
scraper/models.py
Typed media metadata models strictly for YouTube & YouTube Music.
"""

from __future__ import annotations

import re
import time
import json
from enum import Enum
from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional, Tuple

WINDOWS_CHAR_SUBSTITUTES: Dict[str, str] = {
    "/": "∕",
    "\\": "⧵",
    ":": "꞉",
    "*": "⁎",
    "?": "？",
    '"': "”",
    "<": "‹",
    ">": "›",
    "|": "│",
}

WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}

_YTM_TOPIC_SUFFIX_RE = re.compile(r"\s*[-–—−]\s*topic\s*$", re.IGNORECASE)


def clean_ytm_author(author: Optional[str]) -> str:
    """Strips YouTube Music auto-generated ' - Topic' / ' — Topic' suffix from artist names."""
    raw = (author or "").strip()
    if not raw:
        return ""
    cleaned = _YTM_TOPIC_SUFFIX_RE.sub("", raw).strip()
    return cleaned or raw


def sanitize_filename(
    name: str,
    max_length: int = 200,
    use_visual_substitutes: bool = True,
    replacement: str = "_",
) -> str:
    res = name or "media"
    if use_visual_substitutes:
        for bad_char, good_char in WINDOWS_CHAR_SUBSTITUTES.items():
            res = res.replace(bad_char, good_char)
    else:
        res = re.sub(r'[\\/:*?"<>|]', replacement, res)
    res = re.sub(r"[\x00-\x1f]", "", res).strip(" .")
    base_stem = res.split(".")[0].strip().upper()
    if base_stem in WINDOWS_RESERVED_NAMES:
        res = f"_{res}"
    if len(res) > max_length:
        res = res[:max_length].rstrip(" .")
    return res or "media"


class Platform(str, Enum):
    YOUTUBE = "youtube"
    YOUTUBE_MUSIC = "youtube_music"
    OTHER = "other"


class MediaType(str, Enum):
    VIDEO = "video"
    AUDIO = "audio"
    SHORT = "short"
    PLAYLIST = "playlist"
    ALBUM = "album"


@dataclass
class StreamFormat:
    format_id: str
    url: str
    ext: str = "mp4"
    resolution: Optional[str] = None
    width: Optional[int] = None
    height: Optional[int] = None
    fps: Optional[int] = None
    vcodec: Optional[str] = None
    acodec: Optional[str] = None
    abr: Optional[int] = None
    vbr: Optional[int] = None
    filesize: Optional[int] = None
    has_video: bool = True
    has_audio: bool = True
    quality_label: Optional[str] = None
    http_headers: Dict[str, str] = field(default_factory=dict)
    language: Optional[str] = None
    audio_track_id: Optional[str] = None
    audio_track_name: Optional[str] = None
    is_default_audio: bool = False
    init_range: Optional[Tuple[int, int]] = None
    index_range: Optional[Tuple[int, int]] = None

    @property
    def is_audio_only(self) -> bool:
        return self.has_audio and not self.has_video

    @property
    def is_video_only(self) -> bool:
        return self.has_video and not self.has_audio

    @property
    def is_combined(self) -> bool:
        return self.has_video and self.has_audio

    def to_ytdlp_format_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "format_id": self.format_id,
            "url": self.url,
            "ext": self.ext,
            "protocol": "https",
            "vcodec": self.vcodec if self.has_video else "none",
            "acodec": self.acodec if self.has_audio else "none",
        }
        if self.width:
            d["width"] = self.width
        if self.height:
            d["height"] = self.height
        if self.fps:
            d["fps"] = self.fps
        if self.abr:
            d["abr"] = self.abr
        if self.vbr:
            d["vbr"] = self.vbr
        if self.filesize:
            d["filesize"] = self.filesize
        if self.quality_label:
            d["format_note"] = self.quality_label
        if self.language:
            d["language"] = self.language
        if self.audio_track_id:
            d["audio_track_id"] = self.audio_track_id
        if self.audio_track_name:
            cur_note = d.get("format_note", "")
            d["format_note"] = f"{cur_note} [{self.audio_track_name}]".strip() if cur_note else self.audio_track_name
        if self.http_headers:
            d["http_headers"] = dict(self.http_headers)
        if self.init_range and len(self.init_range) == 2:
            d["init_range"] = [int(self.init_range[0]), int(self.init_range[1])]
        if self.index_range and len(self.index_range) == 2:
            d["index_range"] = [int(self.index_range[0]), int(self.index_range[1])]
        return d

    def to_dict(self) -> Dict[str, Any]:
        return {
            "format_id": self.format_id,
            "url": self.url,
            "ext": self.ext,
            "resolution": self.resolution,
            "width": self.width,
            "height": self.height,
            "fps": self.fps,
            "vcodec": self.vcodec,
            "acodec": self.acodec,
            "abr": self.abr,
            "vbr": self.vbr,
            "filesize": self.filesize,
            "has_video": self.has_video,
            "has_audio": self.has_audio,
            "quality_label": self.quality_label,
            "http_headers": dict(self.http_headers) if self.http_headers else {},
            "language": self.language,
            "audio_track_id": self.audio_track_id,
            "audio_track_name": self.audio_track_name,
            "is_default_audio": self.is_default_audio,
            "init_range": list(self.init_range) if self.init_range else None,
            "index_range": list(self.index_range) if self.index_range else None,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "StreamFormat":
        if not isinstance(d, dict):
            return cls(format_id="unknown", url="")
        vcodec = d.get("vcodec")
        acodec = d.get("acodec")
        has_video = bool(d["has_video"]) if "has_video" in d and d["has_video"] is not None else vcodec not in (None, "none")
        has_audio = bool(d["has_audio"]) if "has_audio" in d and d["has_audio"] is not None else acodec not in (None, "none")
        fs = d.get("filesize") if d.get("filesize") is not None else d.get("filesize_approx")
        try:
            filesize = int(fs) if fs is not None else None
        except (ValueError, TypeError):
            filesize = None
        def _parse_byte_range(raw_val: Any) -> Optional[Tuple[int, int]]:
            if isinstance(raw_val, (list, tuple)) and len(raw_val) == 2:
                try:
                    a, b = int(raw_val[0]), int(raw_val[1])
                    if a >= 0 and b >= a:
                        return (a, b)
                except (ValueError, TypeError):
                    return None
            if isinstance(raw_val, dict) and "start" in raw_val and "end" in raw_val:
                try:
                    a, b = int(raw_val["start"]), int(raw_val["end"])
                    if a >= 0 and b >= a:
                        return (a, b)
                except (ValueError, TypeError):
                    return None
            return None

        return cls(
            format_id=str(d.get("format_id", "")),
            url=str(d.get("url", "")),
            ext=str(d.get("ext", "mp4")),
            resolution=d.get("resolution"),
            width=d.get("width"),
            height=d.get("height"),
            fps=d.get("fps"),
            vcodec=vcodec,
            acodec=acodec,
            abr=d.get("abr"),
            vbr=d.get("vbr"),
            filesize=filesize,
            has_video=has_video,
            has_audio=has_audio,
            quality_label=d.get("quality_label"),
            http_headers=dict(d.get("http_headers") or {}),
            language=d.get("language"),
            audio_track_id=d.get("audio_track_id"),
            audio_track_name=d.get("audio_track_name"),
            is_default_audio=bool(d.get("is_default_audio", False)),
            init_range=_parse_byte_range(d.get("init_range") or d.get("initRange")),
            index_range=_parse_byte_range(d.get("index_range") or d.get("indexRange")),
        )


@dataclass
class Chapter:
    title: str
    start_time: float
    end_time: float

    def to_dict(self) -> Dict[str, Any]:
        return {"title": self.title, "start_time": self.start_time, "end_time": self.end_time}

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Chapter":
        if not isinstance(d, dict):
            return cls(title="", start_time=0.0, end_time=0.0)
        return cls(str(d.get("title", "")), float(d.get("start_time") or 0.0), float(d.get("end_time") or 0.0))


@dataclass
class SubtitleTrack:
    language: str
    name: str
    url: str
    is_auto: bool = False
    ext: str = "vtt"
    is_translation: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "language": self.language,
            "name": self.name,
            "url": self.url,
            "is_auto": self.is_auto,
            "ext": self.ext,
            "is_translation": self.is_translation,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "SubtitleTrack":
        if not isinstance(d, dict):
            return cls(language="", name="", url="")
        return cls(
            language=str(d.get("language", "")),
            name=str(d.get("name", "")),
            url=str(d.get("url", "")),
            is_auto=bool(d.get("is_auto", False)),
            ext=str(d.get("ext", "vtt")),
            is_translation=bool(d.get("is_translation", False)),
        )


@dataclass
class AudioTrack:
    id: str
    name: str
    language: str
    is_default: bool = False
    formats: List[StreamFormat] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "language": self.language,
            "is_default": self.is_default,
            "formats_count": len(self.formats),
            "formats": [f.to_dict() for f in (self.formats or [])],
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "AudioTrack":
        if not isinstance(d, dict):
            return cls(id="", name="", language="")
        return cls(
            id=str(d.get("id", "")),
            name=str(d.get("name", "")),
            language=str(d.get("language", "")),
            is_default=bool(d.get("is_default", False)),
            formats=[StreamFormat.from_dict(f) for f in (d.get("formats") or []) if isinstance(f, dict)],
        )


@dataclass
class PlaylistEntry:
    id: str
    title: str
    url: str
    index: int = 0
    duration: int = 0
    author: Optional[str] = None
    thumbnail_url: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "url": self.url,
            "index": self.index,
            "duration": self.duration,
            "author": self.author,
            "thumbnail_url": self.thumbnail_url,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "PlaylistEntry":
        if not isinstance(d, dict):
            return cls(id="", title="", url="")
        return cls(
            id=str(d.get("id", "")),
            title=str(d.get("title", "")),
            url=str(d.get("url", "")),
            index=int(d.get("index") or 0),
            duration=int(d.get("duration") or 0),
            author=d.get("author"),
            thumbnail_url=d.get("thumbnail_url"),
        )


@dataclass
class MediaMetadata:
    id: str
    title: str = ""
    author: str = ""
    duration: int = 0
    thumbnail_url: str = ""
    platform: Platform = Platform.YOUTUBE
    media_type: MediaType = MediaType.VIDEO
    description: str = ""
    author_id: Optional[str] = None
    webpage_url: str = ""
    thumbnails: List[Dict[str, Any]] = field(default_factory=list)
    formats: List[StreamFormat] = field(default_factory=list)
    chapters: List[Chapter] = field(default_factory=list)
    subtitles: List[SubtitleTrack] = field(default_factory=list)
    audio_tracks: List[AudioTrack] = field(default_factory=list)
    best_video: Optional[StreamFormat] = None
    best_audio: Optional[StreamFormat] = None
    best_combined: Optional[StreamFormat] = None
    is_playlist: bool = False
    playlist_id: Optional[str] = None
    playlist_title: Optional[str] = None
    playlist_count: Optional[int] = None
    entries: List[PlaylistEntry] = field(default_factory=list)
    source: str = "direct"
    extractor: Optional[str] = None
    used_proxy: bool = False
    proxy_region: Optional[str] = None
    used_proxy_url: Optional[str] = None
    proxy_node_tag: Optional[str] = None
    elapsed_ms: int = 0
    timestamp: float = field(default_factory=time.time)
    raw_data: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.formats and (self.best_video is None and self.best_audio is None and self.best_combined is None):
            self.auto_select_best_formats()

    def auto_select_best_formats(self) -> None:
        if not self.formats:
            return
        pure_audio = [f for f in self.formats if f.has_audio and not f.has_video]
        audio_fmts = pure_audio if pure_audio else [f for f in self.formats if f.has_audio]
        if audio_fmts:
            self.best_audio = max(
                audio_fmts,
                key=lambda f: (1 if f.is_default_audio else 0, f.abr or 0, 1 if "opus" in (f.acodec or "").lower() else 0),
            )
        video_fmts = [f for f in self.formats if f.has_video]
        if video_fmts:
            self.best_video = max(video_fmts, key=lambda f: (f.height or 0, f.fps or 0, f.vbr or 0))
        combined_fmts = [f for f in self.formats if f.is_combined]
        if combined_fmts:
            self.best_combined = max(combined_fmts, key=lambda f: (f.height or 0, f.abr or 0))
        elif self.best_video and self.best_video.has_audio:
            self.best_combined = self.best_video

    def get_available_subtitle_languages(self, include_translations: bool = True) -> List[str]:
        langs: List[str] = []
        for s in (self.subtitles or []):
            if not include_translations and (getattr(s, "is_translation", False) or "&tlang=" in str(getattr(s, "url", ""))):
                continue
            if s.language and s.language not in langs:
                langs.append(s.language)
        return langs

    @property
    def has_rich_formats(self) -> bool:
        """True if metadata has full adaptive/audio streams (not just a 360p SABR fallback)."""
        if self.is_playlist:
            return bool(self.entries or self.formats)
        if not self.formats:
            return False
        return (
            len(self.formats) >= 5
            or any(f.has_audio and not f.has_video for f in self.formats)
        )

    @property
    def direct_url(self) -> Optional[str]:
        if self.best_combined and self.best_combined.url:
            return self.best_combined.url
        if self.best_video and self.best_video.has_audio and self.best_video.url:
            return self.best_video.url
        if self.best_audio and self.best_audio.url:
            return self.best_audio.url
        for f in self.formats:
            if f.has_audio and f.url:
                return f.url
        return self.formats[0].url if self.formats else None

    def to_ytdlp_dict(self) -> Dict[str, Any]:
        is_ytm = self.platform == Platform.YOUTUBE_MUSIC or "music.youtube.com" in (self.webpage_url or "").lower()
        author = clean_ytm_author(self.author) if is_ytm else self.author
        d: Dict[str, Any] = {
            "id": self.id,
            "title": self.title,
            "uploader": author,
            "channel": author,
            "duration": self.duration,
            "thumbnail": self.thumbnail_url,
            "description": self.description,
            "webpage_url": self.webpage_url or f"https://www.youtube.com/watch?v={self.id}",
            "extractor": "youtube",
            "extractor_key": "Youtube",
            "formats": [f.to_ytdlp_format_dict() for f in self.formats],
        }
        if is_ytm and author:
            d["artist"] = author
        if self.is_playlist:
            d["_type"] = "playlist"
            d["entries"] = [
                {
                    "id": e.id, "title": e.title, "url": e.url,
                    "duration": e.duration,
                    "uploader": clean_ytm_author(e.author) if is_ytm else e.author,
                    **({"artist": clean_ytm_author(e.author)} if (is_ytm and e.author) else {}),
                    "thumbnail": e.thumbnail_url, "playlist_index": e.index,
                }
                for e in self.entries
            ]
        if self.chapters:
            d["chapters"] = [c.to_dict() for c in self.chapters]
        if self.subtitles:
            subs_dict: Dict[str, List[Dict[str, Any]]] = {}
            auto_dict: Dict[str, List[Dict[str, Any]]] = {}
            for s in self.subtitles:
                target = auto_dict if s.is_auto else subs_dict
                target.setdefault(s.language, []).append({"url": s.url, "ext": s.ext, "name": s.name})
            if subs_dict:
                d["subtitles"] = subs_dict
            if auto_dict:
                d["automatic_captions"] = auto_dict
        if self.raw_data:
            for k in ("channel_id", "upload_date", "view_count"):
                if k in self.raw_data:
                    d[k] = self.raw_data[k]
        return d

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "author": self.author,
            "duration": self.duration,
            "thumbnail_url": self.thumbnail_url,
            "platform": self.platform.value if isinstance(self.platform, Platform) else str(self.platform),
            "media_type": self.media_type.value if isinstance(self.media_type, MediaType) else str(self.media_type),
            "description": self.description,
            "author_id": self.author_id,
            "webpage_url": self.webpage_url,
            "thumbnails": self.thumbnails,
            "formats": [f.to_dict() for f in (self.formats or [])],
            "chapters": [c.to_dict() for c in (self.chapters or [])],
            "subtitles": [s.to_dict() for s in (self.subtitles or []) if not s.is_auto],
            "automatic_captions": [s.to_dict() for s in (self.subtitles or []) if s.is_auto],
            "audio_tracks": [a.to_dict() for a in (self.audio_tracks or [])],
            "best_video": self.best_video.to_dict() if self.best_video else None,
            "best_audio": self.best_audio.to_dict() if self.best_audio else None,
            "best_combined": self.best_combined.to_dict() if self.best_combined else None,
            "is_playlist": self.is_playlist,
            "playlist_id": self.playlist_id,
            "playlist_title": self.playlist_title,
            "playlist_count": self.playlist_count,
            "entries": [e.to_dict() for e in (self.entries or [])],
            "source": self.source,
            "extractor": self.extractor,
            "used_proxy": self.used_proxy,
            "proxy_region": self.proxy_region,
            "used_proxy_url": self.used_proxy_url,
            "proxy_node_tag": self.proxy_node_tag,
            "elapsed_ms": self.elapsed_ms,
            "timestamp": self.timestamp,
            "raw_data": self.raw_data or {},
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "MediaMetadata":
        if not isinstance(d, dict):
            return cls(id="", title="Unknown")
        try:
            platform = Platform(d.get("platform", "youtube"))
        except Exception:
            platform = Platform.OTHER
        try:
            media_type = MediaType(d.get("media_type", "video"))
        except Exception:
            media_type = MediaType.VIDEO

        parsed_subs = [SubtitleTrack.from_dict(s) for s in (d.get("subtitles") or []) if isinstance(s, dict)]
        for s in (d.get("automatic_captions") or []):
            if isinstance(s, dict):
                st = SubtitleTrack.from_dict(s)
                st.is_auto = True
                parsed_subs.append(st)

        bv = StreamFormat.from_dict(d["best_video"]) if d.get("best_video") else None
        ba = StreamFormat.from_dict(d["best_audio"]) if d.get("best_audio") else None
        bc = StreamFormat.from_dict(d["best_combined"]) if d.get("best_combined") else None

        meta = cls(
            id=str(d.get("id", "")),
            title=str(d.get("title", "")),
            author=str(d.get("author", "")),
            duration=int(d.get("duration") or 0),
            thumbnail_url=str(d.get("thumbnail_url", "")),
            platform=platform,
            media_type=media_type,
            description=str(d.get("description", "")),
            author_id=d.get("author_id"),
            webpage_url=str(d.get("webpage_url", "")),
            thumbnails=d.get("thumbnails") or [],
            formats=[StreamFormat.from_dict(f) for f in (d.get("formats") or []) if isinstance(f, dict)],
            chapters=[Chapter.from_dict(c) for c in (d.get("chapters") or []) if isinstance(c, dict)],
            subtitles=parsed_subs,
            audio_tracks=[AudioTrack.from_dict(a) for a in (d.get("audio_tracks") or []) if isinstance(a, dict)],
            best_video=bv,
            best_audio=ba,
            best_combined=bc,
            is_playlist=bool(d.get("is_playlist", False)),
            playlist_id=d.get("playlist_id"),
            playlist_title=d.get("playlist_title"),
            playlist_count=d.get("playlist_count"),
            entries=[PlaylistEntry.from_dict(e) for e in (d.get("entries") or []) if isinstance(e, dict)],
            source=str(d.get("source", "direct")),
            extractor=d.get("extractor"),
            used_proxy=bool(d.get("used_proxy", False)),
            proxy_region=d.get("proxy_region"),
            used_proxy_url=d.get("used_proxy_url"),
            proxy_node_tag=d.get("proxy_node_tag"),
            elapsed_ms=int(d.get("elapsed_ms") or 0),
            timestamp=float(d.get("timestamp") or time.time()),
            raw_data=d.get("raw_data") or {},
        )
        if not bv and not ba and not bc:
            meta.auto_select_best_formats()
        return meta


@dataclass
class ScrapeResult:
    success: bool
    data: Optional[MediaMetadata] = None
    error: Optional[str] = None
    error_code: Optional[str] = None
    attempts: int = 1
    used_proxy: bool = False
    proxy_country: Optional[str] = None
    proxy_node_tag: Optional[str] = None
    cached: bool = False
    elapsed_ms: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "success": self.success,
            "data": self.data.to_dict() if self.data else None,
            "error": self.error,
            "error_code": self.error_code,
            "attempts": self.attempts,
            "used_proxy": self.used_proxy,
            "proxy_country": self.proxy_country,
            "proxy_node_tag": self.proxy_node_tag,
            "cached": self.cached,
            "elapsed_ms": self.elapsed_ms,
        }

    def to_json(self, indent: Optional[int] = None) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "ScrapeResult":
        if not isinstance(d, dict):
            return cls(success=False, error="Invalid dict format")
        meta = MediaMetadata.from_dict(d["data"]) if d.get("data") else None
        return cls(
            success=bool(d.get("success", False)),
            data=meta,
            error=d.get("error"),
            error_code=d.get("error_code"),
            attempts=int(d.get("attempts") or 1),
            used_proxy=bool(d.get("used_proxy", False)),
            proxy_country=d.get("proxy_country"),
            proxy_node_tag=d.get("proxy_node_tag"),
            cached=bool(d.get("cached", False)),
            elapsed_ms=int(d.get("elapsed_ms") or 0),
        )
