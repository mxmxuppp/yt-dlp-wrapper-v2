# -*- coding: utf-8 -*-
"""
scraper/ytdlp_fallback.py
In-process yt-dlp fallback extractor for YouTube & YouTube Music.
Uses embedded QuickJS-ng and ephemeral Netscape cookies (no Instagram).
"""

from __future__ import annotations

import time
import threading
from typing import Optional, Dict, Any, List

from .models import (
    MediaMetadata,
    StreamFormat,
    PlaylistEntry,
    Platform,
    MediaType,
    Chapter,
    SubtitleTrack,
    AudioTrack,
    clean_ytm_author,
)
from .session import (
    ScraperException,
    GeoBlockError,
    LoginRequiredError,
    ContentNotFoundError,
)

_YTDLP_INIT_LOCK = threading.Lock()
_YTDLP_MOD: Any = None


def _get_ytdlp() -> Any:
    """Lazily imports yt_dlp and attaches embedded QuickJS/FFmpeg hooks on first fallback use."""
    global _YTDLP_MOD
    if _YTDLP_MOD is not None:
        return _YTDLP_MOD
    with _YTDLP_INIT_LOCK:
        if _YTDLP_MOD is not None:
            return _YTDLP_MOD
        from core.paths import ensure_local_ytdlp_in_path
        ensure_local_ytdlp_in_path()
        import yt_dlp as _mod
        from downloader.ytdlp_hooks import install_ytdlp_runtime_hooks
        install_ytdlp_runtime_hooks()
        _YTDLP_MOD = _mod
        return _YTDLP_MOD


class _SilentYtdlpLogger:
    def debug(self, msg: str) -> None: pass
    def info(self, msg: str) -> None: pass
    def warning(self, msg: str) -> None: pass
    def error(self, msg: str) -> None: pass


class YtdlpFallback:
    def __init__(self, cookie_manager: Optional[Any] = None):
        self.cookie_manager = cookie_manager

    def extract(
        self,
        url: str,
        proxy_url: Optional[str] = None,
        extract_flat: bool = False,
        cancel_event: Optional[threading.Event] = None,
        deadline: Optional[float] = None,
    ) -> MediaMetadata:
        if cancel_event and cancel_event.is_set():
            raise ScraperException("Запрос отменен")

        def _compute_socket_timeout(default: float = 5.0) -> float:
            if deadline is None:
                return default
            rem = deadline - time.monotonic()
            if rem <= 0.2:
                raise TimeoutError("Превышен таймаут yt-dlp")
            return max(1.5, min(4.0, rem * 0.45))

        t0 = time.time()
        _get_ytdlp()
        try:
            from yt_dlp.utils._quickjs_embedded import is_available as _embedded_js_available
            embedded_js = _embedded_js_available()
        except Exception:
            embedded_js = False

        if not embedded_js:
            raise ScraperException("Нативный модуль QuickJS-ng недоступен.")

        low_url = (url or "").strip().lower()
        is_music_url = "music.youtube.com" in low_url
        is_playlist_url = "/playlist" in low_url or (
            "list=" in low_url
            and "v=" not in low_url
            and "youtu.be/" not in low_url
            and "/shorts/" not in low_url
            and "/live/" not in low_url
            and "/embed/" not in low_url
        )
        use_flat = bool(extract_flat or is_playlist_url)
        # InnerTube already tried VISIONOS right before yt-dlp fallback; focus on complementary clients
        # so yt-dlp finishes inside the phase budget over slower proxies.
        fallback_clients = ["web_music", "tv_samsung", "web"] if is_music_url else ["tv_samsung", "web_embedded", "web"]

        ydl_opts: Dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "logger": _SilentYtdlpLogger(),
            "skip_download": True,
            "extract_flat": "in_playlist" if use_flat else False,
            "noplaylist": not is_playlist_url,
            "socket_timeout": _compute_socket_timeout(),
            "retries": 0,
            "fragment_retries": 0,
            "file_access_retries": 1,
            "extractor_args": {
                "youtube": {"player_client": fallback_clients}
            },
            "js_runtimes": {"quickjs": {}},
            "remote_components": ["ejs:github"],
        }
        if proxy_url:
            ydl_opts["proxy"] = proxy_url

        authed_fallback: Optional[MediaMetadata] = None
        authed_err: Optional[Exception] = None
        if self.cookie_manager and getattr(self.cookie_manager, "is_ready", False):
            try:
                with self.cookie_manager.netscape_temp_file() as cookie_path:
                    ydl_opts["cookiefile"] = str(cookie_path)
                    authed_meta = self._run_extraction(url, ydl_opts, t0, proxy_url, has_cookies=True, cancel_event=cancel_event)
                    if authed_meta.has_rich_formats:
                        return authed_meta
                    authed_fallback = authed_meta
            except LoginRequiredError as e:
                authed_err = e
                if cancel_event and cancel_event.is_set():
                    raise ScraperException("Запрос отменен")
            except ScraperException as e:
                authed_err = e
                if cancel_event and cancel_event.is_set():
                    raise
            except Exception as e:
                authed_err = e
                if cancel_event and cancel_event.is_set():
                    raise ScraperException("Запрос отменен")

        if cancel_event and cancel_event.is_set():
            raise ScraperException("Запрос отменен")

        if deadline is not None and (deadline - time.monotonic()) < 2.5:
            if authed_fallback is not None:
                return authed_fallback
            if authed_err is not None:
                raise authed_err
            raise TimeoutError("Превышен таймаут yt-dlp")

        ydl_opts.pop("cookiefile", None)
        ydl_opts["socket_timeout"] = _compute_socket_timeout()
        try:
            anon_meta = self._run_extraction(url, ydl_opts, t0, proxy_url, has_cookies=False, cancel_event=cancel_event)
            if anon_meta.has_rich_formats or authed_fallback is None:
                return anon_meta
            return authed_fallback
        except Exception:
            if authed_fallback is not None:
                return authed_fallback
            raise

    def _run_extraction(
        self,
        url: str,
        ydl_opts: Dict[str, Any],
        t0: float,
        proxy_url: Optional[str],
        has_cookies: bool = False,
        cancel_event: Optional[threading.Event] = None,
    ) -> MediaMetadata:
        if cancel_event and cancel_event.is_set():
            raise ScraperException("Запрос отменен")

        yt_dlp = _get_ytdlp()
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
        except yt_dlp.utils.GeoRestrictedError as e:
            raise GeoBlockError(f"yt-dlp: контент заблокирован в регионе ({e})") from e
        except (yt_dlp.utils.ExtractorError, yt_dlp.utils.DownloadError) as e:
            msg = str(e).lower()
            if any(k in msg for k in ("login", "sign in", "private", "cookies", "confirm your age")):
                raise LoginRequiredError(f"Требуется авторизация в YouTube (обновите куки в CookHook): {e}") from e
            if any(k in msg for k in ("not found", "unavailable", "deleted")):
                raise ContentNotFoundError(f"yt-dlp: контент не найден ({e})") from e
            if any(k in msg for k in ("geographic", "country", "geo")):
                raise GeoBlockError(f"yt-dlp: геоблок ({e})") from e
            raise ScraperException(f"yt-dlp ошибка: {e}") from e
        except Exception as e:
            raise ScraperException(f"yt-dlp сбой: {e}") from e

        if not info:
            raise ContentNotFoundError("yt-dlp не вернул информацию по URL")

        return self._normalize_ytdlp_info(info, elapsed=round((time.time() - t0) * 1000), proxy_url=proxy_url, original_url=url)

    def _normalize_ytdlp_info(
        self,
        info: Dict[str, Any],
        elapsed: int,
        proxy_url: Optional[str],
        original_url: Optional[str] = None,
    ) -> MediaMetadata:
        extractor = (info.get("extractor") or info.get("extractor_key") or "").lower()
        webpage_url = str(original_url or info.get("webpage_url") or info.get("original_url") or info.get("url") or "").lower()

        if "music.youtube.com" in webpage_url or "youtube:music" in extractor or "youtubemusic" in extractor:
            platform = Platform.YOUTUBE_MUSIC
        elif "youtube" in extractor or "youtube.com" in webpage_url or "youtu.be" in webpage_url:
            platform = Platform.YOUTUBE
        else:
            platform = Platform.OTHER

        is_playlist = info.get("_type") == "playlist" or "entries" in info
        if is_playlist:
            entries: List[PlaylistEntry] = []
            for idx, entry in enumerate(info.get("entries") or [], start=1):
                if not isinstance(entry, dict):
                    continue
                eid = str(entry.get("id") or idx)
                raw_entry_author = (
                    (entry.get("artist") or entry.get("uploader") or entry.get("channel"))
                    if platform == Platform.YOUTUBE_MUSIC
                    else (entry.get("uploader") or entry.get("artist") or entry.get("channel"))
                )
                entry_author = clean_ytm_author(raw_entry_author) if (platform == Platform.YOUTUBE_MUSIC and raw_entry_author) else raw_entry_author
                entries.append(
                    PlaylistEntry(
                        id=eid,
                        title=str(entry.get("title") or f"Item {idx}"),
                        url=str(entry.get("url") or entry.get("webpage_url") or f"https://www.youtube.com/watch?v={eid}"),
                        index=idx,
                        duration=int(entry.get("duration") or 0),
                        author=entry_author,
                        thumbnail_url=entry.get("thumbnail"),
                    )
                )
            pl_id = str(info.get("id") or "playlist")
            pl_title = str(info.get("title") or f"Playlist {pl_id}")
            raw_pl_author = str(info.get("uploader") or info.get("channel") or "Unknown")
            pl_author = clean_ytm_author(raw_pl_author) if platform == Platform.YOUTUBE_MUSIC else raw_pl_author
            return MediaMetadata(
                id=pl_id,
                title=pl_title,
                author=pl_author,
                duration=sum(e.duration for e in entries),
                thumbnail_url=info.get("thumbnail") or (entries[0].thumbnail_url if entries else "") or "",
                platform=platform,
                media_type=MediaType.PLAYLIST,
                description=info.get("description") or "",
                webpage_url=original_url or info.get("webpage_url") or "",
                is_playlist=True,
                playlist_id=pl_id,
                playlist_title=pl_title,
                playlist_count=len(entries),
                entries=entries,
                source="ytdlp_fallback",
                used_proxy=bool(proxy_url),
                elapsed_ms=elapsed,
            )

        media_id = str(info.get("id") or "unknown")
        media_type = MediaType.AUDIO if platform == Platform.YOUTUBE_MUSIC else MediaType.VIDEO

        formats: List[StreamFormat] = []
        for f in (info.get("formats") or []):
            f_url = f.get("url")
            if not f_url:
                continue
            vcodec = f.get("vcodec")
            acodec = f.get("acodec")
            has_video = bool(vcodec and str(vcodec).lower() != "none")
            has_audio = bool(acodec and str(acodec).lower() != "none")
            res_str = f.get("format_note") or f.get("resolution") or (f"{f.get('height')}p" if f.get("height") else None)
            lang = f.get("language")
            fn_lower = str(f.get("format_note") or "").lower()
            is_default = ("original" in fn_lower or "default" in fn_lower) or (not lang)

            formats.append(
                StreamFormat(
                    format_id=str(f.get("format_id", "")),
                    url=str(f_url),
                    ext=str(f.get("ext", "mp4")),
                    resolution=res_str if has_video else None,
                    width=f.get("width"),
                    height=f.get("height"),
                    fps=f.get("fps"),
                    vcodec=vcodec if has_video else None,
                    acodec=acodec if has_audio else None,
                    abr=int(f.get("abr") or 0) or None,
                    vbr=int(f.get("vbr") or 0) or None,
                    filesize=f.get("filesize") or f.get("filesize_approx"),
                    has_video=has_video,
                    has_audio=has_audio,
                    quality_label=res_str or f.get("format"),
                    http_headers=f.get("http_headers") or {},
                    language=lang,
                    audio_track_id=f.get("audio_track_id") or lang,
                    audio_track_name=f.get("format_note"),
                    is_default_audio=is_default,
                )
            )

        chapters = [
            Chapter(
                title=str(c.get("title", "")),
                start_time=float(c.get("start_time", 0.0)),
                end_time=float(c.get("end_time") or info.get("duration") or 0.0),
            )
            for c in (info.get("chapters") or [])
            if isinstance(c, dict) and "title" in c and "start_time" in c
        ]

        def _pick_best_sub_track(tracks: Any) -> Optional[Dict[str, Any]]:
            if not isinstance(tracks, list):
                return None
            valid = [t for t in tracks if isinstance(t, dict) and t.get("url")]
            if not valid:
                return None
            for pref_ext in ("vtt", "srt"):
                hit = next((t for t in valid if str(t.get("ext") or "").lower() == pref_ext), None)
                if hit:
                    return hit
            return valid[0]

        subtitles: List[SubtitleTrack] = []
        for lang, tracks in (info.get("subtitles") or {}).items():
            t = _pick_best_sub_track(tracks)
            if t:
                subtitles.append(SubtitleTrack(str(lang), str(t.get("name") or lang), str(t["url"]), False, str(t.get("ext") or "vtt"), False))
        for lang, tracks in (info.get("automatic_captions") or {}).items():
            t = _pick_best_sub_track(tracks)
            if t:
                u = str(t["url"])
                subtitles.append(SubtitleTrack(str(lang), f"{t.get('name') or lang} (auto)", u, True, str(t.get("ext") or "vtt"), "&tlang=" in u))

        audio_tracks_map: Dict[str, AudioTrack] = {}
        for fmt in formats:
            if not fmt.has_audio or fmt.has_video:
                continue
            tid = fmt.audio_track_id or fmt.language or "default"
            if tid not in audio_tracks_map:
                audio_tracks_map[tid] = AudioTrack(
                    id=tid,
                    name=fmt.audio_track_name or ("Оригинал" if fmt.is_default_audio else (fmt.language or "Аудио")),
                    language=fmt.language or "und",
                    is_default=fmt.is_default_audio,
                )
            audio_tracks_map[tid].formats.append(fmt)

        raw_author = (
            str(info.get("artist") or info.get("uploader") or info.get("channel") or "Unknown")
            if platform == Platform.YOUTUBE_MUSIC
            else str(info.get("uploader") or info.get("artist") or info.get("channel") or "Unknown")
        )
        author = clean_ytm_author(raw_author) if platform == Platform.YOUTUBE_MUSIC else raw_author

        meta = MediaMetadata(
            id=media_id,
            title=str(info.get("title") or f"Media {media_id}"),
            author=author,
            duration=int(info.get("duration") or 0),
            thumbnail_url=str(info.get("thumbnail") or ""),
            platform=platform,
            media_type=media_type,
            description=str(info.get("description") or ""),
            webpage_url=original_url or str(info.get("webpage_url") or f"https://www.youtube.com/watch?v={media_id}"),
            formats=formats,
            chapters=chapters,
            subtitles=subtitles,
            audio_tracks=sorted(audio_tracks_map.values(), key=lambda t: (0 if t.is_default else 1, t.name)),
            source="ytdlp_fallback",
            used_proxy=bool(proxy_url),
            elapsed_ms=elapsed,
        )
        meta.auto_select_best_formats()
        return meta
