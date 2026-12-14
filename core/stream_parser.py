# -*- coding: utf-8 -*-
"""
core/stream_parser.py
Normalizes raw scraped metadata into structured UIStreamOption lists for YouTube & YouTube Music.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, asdict
from typing import List, Dict, Any, Optional, Union, Tuple

from core.config import (
    load_app_config,
    get_video_audio_codec,
    normalize_mp3_quality,
    MP3_QUALITY_ORDER,
    MP3_QUALITY_PRESETS,
)


def format_size(bytes_count: Any) -> str:
    if bytes_count is None:
        return "Размер не указан"
    try:
        size = float(bytes_count)
    except (ValueError, TypeError):
        return "Размер не указан"
    if size <= 0:
        return "Размер не указан"
    units = ["Б", "КБ", "МБ", "ГБ", "ТБ"]
    idx = 0
    while size >= 1024.0 and idx < len(units) - 1:
        size /= 1024.0
        idx += 1
    return f"{size:.1f} {units[idx]}"


def format_duration(seconds: Optional[int]) -> str:
    if not seconds or seconds <= 0:
        return "00:00"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def stream_has_audio(f: Dict[str, Any]) -> bool:
    if "has_audio" in f:
        return bool(f["has_audio"])
    return f.get("acodec") not in (None, "none")


def stream_has_video(f: Dict[str, Any]) -> bool:
    if "has_video" in f:
        return bool(f["has_video"])
    return f.get("vcodec") not in (None, "none")


def stream_get_size(f: Optional[Dict[str, Any]]) -> Optional[int]:
    if not f:
        return None
    fs = f.get("filesize") if f.get("filesize") is not None else f.get("filesize_approx")
    try:
        return int(fs) if fs is not None else None
    except (ValueError, TypeError):
        return None


def find_closest_opus_stream(
    raw_formats: List[Dict[str, Any]],
    target_abr: Optional[int] = None,
) -> Tuple[str, Optional[int], Optional[int]]:
    if not isinstance(raw_formats, list):
        return ("bestaudio[acodec*=opus]/bestaudio/best", target_abr or 160, None)

    pure_audio = [
        f for f in raw_formats
        if isinstance(f, dict) and stream_has_audio(f) and not stream_has_video(f)
    ] or [
        f for f in raw_formats
        if isinstance(f, dict) and stream_has_audio(f)
    ]

    opus_candidates = [
        f for f in pure_audio
        if "opus" in str(f.get("acodec", "")).lower() or f.get("ext") == "webm"
    ] or pure_audio

    if not opus_candidates:
        return ("bestaudio[acodec*=opus]/bestaudio/best", target_abr or 160, None)

    if target_abr is None or target_abr <= 0:
        best = max(
            opus_candidates,
            key=lambda f: (
                1 if "opus" in str(f.get("acodec", "")).lower() else 0,
                int(f.get("abr") or f.get("tbr") or 0),
                1 if f.get("is_default_audio") else 0,
            ),
        )
        return (str(best.get("format_id", "bestaudio")), int(best.get("abr") or 160), stream_get_size(best))

    best = min(
        opus_candidates,
        key=lambda f: (
            abs(int(f.get("abr") or f.get("tbr") or 128) - target_abr),
            -int(f.get("abr") or f.get("tbr") or 128),
            -(1 if "opus" in str(f.get("acodec", "")).lower() else 0),
        ),
    )
    return (str(best.get("format_id", "bestaudio")), int(best.get("abr") or 128), stream_get_size(best))


def find_best_m4a_stream(
    raw_formats: List[Dict[str, Any]],
) -> Tuple[Optional[str], Optional[int], Optional[int]]:
    """Finds the best native M4A/MP4A audio-only stream (e.g. YouTube itag 140/141) for lossless remux."""
    if not isinstance(raw_formats, list):
        return (None, None, None)

    pure_audio = [
        f for f in raw_formats
        if isinstance(f, dict) and stream_has_audio(f) and not stream_has_video(f)
    ]
    m4a_candidates = [
        f for f in pure_audio
        if str(f.get("ext") or "").lower() == "m4a"
        or "mp4a" in str(f.get("acodec") or "").lower()
        or "aac" in str(f.get("acodec") or "").lower()
    ]
    if not m4a_candidates:
        return (None, None, None)

    best = max(
        m4a_candidates,
        key=lambda f: (
            1 if str(f.get("ext") or "").lower() == "m4a" else 0,
            1 if f.get("is_default_audio") else 0,
            int(f.get("abr") or f.get("tbr") or 0),
        ),
    )
    fid = str(best.get("format_id") or "").strip()
    if not fid:
        return (None, None, None)
    return (fid, int(best.get("abr") or best.get("tbr") or 128), stream_get_size(best))


@dataclass
class UIStreamOption:
    id: str
    label: str
    type: str
    ext: str = "mp4"
    height: Optional[int] = None
    fps: Optional[int] = None
    abr: Optional[int] = None
    vcodec: Optional[str] = None
    acodec: Optional[str] = None
    filesize_bytes: Optional[int] = None
    filesize_str: str = "Размер не указан"
    is_direct_url: bool = False
    is_recommended: bool = False
    has_video: bool = True
    has_audio: bool = True
    video_format_id: Optional[str] = None
    audio_format_id: Optional[str] = None
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def find_best_m4a_stream(
    raw_formats: List[Dict[str, Any]],
) -> Tuple[Optional[str], Optional[int], Optional[int]]:
    """Finds the best native M4A/MP4A audio-only stream (e.g. YouTube itag 140/141) for lossless remux."""
    if not isinstance(raw_formats, list):
        return (None, None, None)

    pure_audio = [
        f for f in raw_formats
        if isinstance(f, dict) and stream_has_audio(f) and not stream_has_video(f)
    ]
    m4a_candidates = [
        f for f in pure_audio
        if str(f.get("ext") or "").lower() == "m4a"
        or "mp4a" in str(f.get("acodec") or "").lower()
        or "aac" in str(f.get("acodec") or "").lower()
    ]
    if not m4a_candidates:
        return (None, None, None)

    best = max(
        m4a_candidates,
        key=lambda f: (
            1 if str(f.get("ext") or "").lower() == "m4a" else 0,
            1 if f.get("is_default_audio") else 0,
            int(f.get("abr") or f.get("tbr") or 0),
        ),
    )
    fid = str(best.get("format_id") or "").strip()
    if not fid:
        return (None, None, None)
    return (fid, int(best.get("abr") or best.get("tbr") or 128), stream_get_size(best))


@dataclass
class ParsedStreamSummary:
    media_id: str
    title: str
    author: str
    duration_seconds: int
    duration_str: str
    thumbnail_url: str
    platform: str
    media_type: str
    is_playlist: bool = False
    entries_count: int = 0
    video_options: List[UIStreamOption] = field(default_factory=list)
    audio_options: List[UIStreamOption] = field(default_factory=list)
    audio_menu_options: List[UIStreamOption] = field(default_factory=list)
    thumbnail_options: List[UIStreamOption] = field(default_factory=list)
    all_options: List[UIStreamOption] = field(default_factory=list)
    recommended_option: Optional[UIStreamOption] = None
    recommended_audio_option: Optional[UIStreamOption] = None
    subtitles_count: int = 0
    chapters_count: int = 0
    chapters: List[Dict[str, Any]] = field(default_factory=list)
    raw_metadata: Dict[str, Any] = field(default_factory=dict)
    errors: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "media_id": self.media_id,
            "title": self.title,
            "author": self.author,
            "duration_seconds": self.duration_seconds,
            "duration_str": self.duration_str,
            "thumbnail_url": self.thumbnail_url,
            "platform": self.platform,
            "media_type": self.media_type,
            "is_playlist": self.is_playlist,
            "entries_count": self.entries_count,
            "video_options": [o.to_dict() for o in self.video_options],
            "audio_options": [o.to_dict() for o in self.audio_options],
            "audio_menu_options": [o.to_dict() for o in self.audio_menu_options],
            "thumbnail_options": [o.to_dict() for o in self.thumbnail_options],
            "all_options": [o.to_dict() for o in self.all_options],
            "recommended_option": self.recommended_option.to_dict() if self.recommended_option else None,
            "recommended_audio_option": self.recommended_audio_option.to_dict() if self.recommended_audio_option else None,
            "subtitles_count": self.subtitles_count,
            "chapters_count": self.chapters_count,
            "chapters": list(self.chapters),
            "errors": list(self.errors),
        }

    def to_json(self, indent: Optional[int] = None) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)


class StreamParser:
    @classmethod
    def parse(
        cls,
        source: Union[str, bytes, Dict[str, Any], Any],
        config: Optional[Dict[str, Any]] = None,
    ) -> ParsedStreamSummary:
        if config is None:
            try:
                config = load_app_config()
            except Exception:
                config = {}

        errors: List[str] = []
        raw_dict: Dict[str, Any] = {}

        if isinstance(source, (str, bytes)):
            try:
                raw_dict = json.loads(source)
            except Exception as e:
                return ParsedStreamSummary(
                    media_id="", title="Ошибка парсинга", author="", duration_seconds=0,
                    duration_str="00:00", thumbnail_url="", platform="unknown", media_type="unknown",
                    errors=[f"Невалидный JSON: {e}"],
                )
        elif isinstance(source, dict):
            raw_dict = dict(source)
        elif hasattr(source, "to_dict"):
            raw_dict = source.to_dict()
        else:
            return ParsedStreamSummary(
                media_id="", title="Неизвестный источник", author="", duration_seconds=0,
                duration_str="00:00", thumbnail_url="", platform="unknown", media_type="unknown",
                errors=["Неподдерживаемый тип источника метаданных"],
            )

        if "data" in raw_dict and isinstance(raw_dict.get("data"), dict):
            if not raw_dict.get("success", True):
                errors.append(raw_dict.get("error") or "Скрапинг завершился ошибкой")
            raw_dict = raw_dict["data"]

        media_id = str(raw_dict.get("id") or raw_dict.get("media_id") or "media")
        title = str(raw_dict.get("title") or f"Медиа {media_id}")
        author = str(raw_dict.get("author") or raw_dict.get("uploader") or raw_dict.get("channel") or "Автор не указан")
        duration = int(raw_dict.get("duration") or 0)
        thumb = str(raw_dict.get("thumbnail_url") or raw_dict.get("thumbnail") or "")
        platform = str(raw_dict.get("platform") or "youtube")
        media_type = str(raw_dict.get("media_type") or "video")
        is_playlist = bool(raw_dict.get("is_playlist") or raw_dict.get("_type") == "playlist")

        def_video_fmt = str(config.get("default_video_format") or "mp4").lower()
        def_audio_fmt = str(config.get("default_audio_format") or "opus").lower()
        def_mp3_quality = normalize_mp3_quality(config.get("mp3_quality", "best"))
        v_audio_codec = get_video_audio_codec(config, def_video_fmt)

        entries = raw_dict.get("entries") or []
        entries_count = (
            len(entries)
            if isinstance(entries, list) and len(entries) > 0
            else int(raw_dict.get("playlist_count") or 0)
        )
        raw_formats = raw_dict.get("formats") if isinstance(raw_dict.get("formats"), list) else []
        subtitles = raw_dict.get("subtitles") or []
        subtitles_count = len(subtitles) if isinstance(subtitles, (list, dict)) else 0
        raw_chapters = raw_dict.get("chapters") or []
        norm_chapters: List[Dict[str, Any]] = []
        if isinstance(raw_chapters, list):
            parsed_ch: List[Dict[str, Any]] = []
            for ch in raw_chapters:
                if not isinstance(ch, dict):
                    continue
                try:
                    st = max(0.0, float(ch.get("start_time")))
                except (TypeError, ValueError):
                    continue
                et_raw = ch.get("end_time")
                et: Optional[float] = None
                if et_raw is not None:
                    try:
                        et = float(et_raw)
                    except (TypeError, ValueError):
                        et = None
                parsed_ch.append({
                    "title": str(ch.get("title") or "").strip(),
                    "start_time": st,
                    "end_time": et,
                })
            parsed_ch.sort(key=lambda c: c["start_time"])
            for i, ch in enumerate(parsed_ch):
                st = ch["start_time"]
                et = ch["end_time"]
                if et is None or et <= st:
                    if i + 1 < len(parsed_ch) and parsed_ch[i + 1]["start_time"] > st:
                        et = parsed_ch[i + 1]["start_time"]
                    elif duration > st:
                        et = float(duration)
                    else:
                        et = st
                if duration > 0:
                    st = min(st, float(duration))
                    et = min(et, float(duration))
                if et > st:
                    norm_chapters.append({
                        "title": ch["title"] or f"Глава {i + 1}",
                        "start_time": round(st, 3),
                        "end_time": round(et, 3),
                    })
        chapters_count = len(norm_chapters)

        audio_candidates = [f for f in raw_formats if isinstance(f, dict) and stream_has_audio(f) and not stream_has_video(f)]
        best_audio_fmt: Optional[Dict[str, Any]] = None
        if audio_candidates:
            def _score(f: Dict[str, Any]) -> tuple:
                is_def = 1 if f.get("is_default_audio") else 0
                abr = int(f.get("abr") or 0)
                ac = str(f.get("acodec") or "").lower()
                pref = 2 if (v_audio_codec == "aac" and ("mp4a" in ac or "aac" in ac)) else (
                    2 if (v_audio_codec == "opus" and "opus" in ac) else (1 if "opus" in ac else 0)
                )
                return (is_def, pref, abr)
            best_audio_fmt = max(audio_candidates, key=_score)

        video_options: List[UIStreamOption] = []
        audio_options: List[UIStreamOption] = []
        seen_heights = set()

        def _video_sort_key(f: Dict[str, Any]) -> tuple:
            h = int(f.get("height") or 0)
            fps = int(f.get("fps") or 0)
            vbr = int(f.get("vbr") or 0)
            vc = str(f.get("vcodec") or "").lower()
            ext = str(f.get("ext") or "").lower()
            # When user targets MP4, prefer native MP4/AVC at equal (height, fps) so merging
            # hits our ~20ms in-process MP4 muxer without container remux overhead.
            if def_video_fmt == "mp4":
                container_pref = 2 if ("avc" in vc or "h264" in vc) else (1 if ext == "mp4" else 0)
            else:
                container_pref = 0
            return (h, fps, container_pref, vbr)

        video_raw = sorted(
            [f for f in raw_formats if isinstance(f, dict) and stream_has_video(f) and f.get("height")],
            key=_video_sort_key,
            reverse=True,
        )

        for vf in video_raw:
            h = int(vf.get("height") or 0)
            if h <= 0 or h in seen_heights:
                continue
            seen_heights.add(h)
            fps = int(vf.get("fps") or 0) if vf.get("fps") else None
            is_comb = stream_has_audio(vf)
            v_id = str(vf.get("format_id", ""))
            if is_comb:
                fmt_id, a_id = v_id, None
            elif best_audio_fmt:
                a_id = str(best_audio_fmt.get("format_id", ""))
                fmt_id = f"{v_id}+{a_id}"
            else:
                fmt_id, a_id = v_id, None

            v_sz = stream_get_size(vf)
            a_sz = stream_get_size(best_audio_fmt) if best_audio_fmt else None
            total_sz = (v_sz or 0) + (a_sz or 0) if (v_sz or a_sz) else None

            res_label = (
                f"4K ({h}p)" if h >= 2160 else
                f"2K ({h}p)" if h >= 1440 else
                "1080p Full HD" if h >= 1080 else
                "720p HD" if h >= 720 else
                f"{h}p"
            )
            fps_str = f" {fps}fps" if fps and fps > 30 else ""
            label = f"{res_label}{fps_str} • {def_video_fmt.upper()} ({format_size(total_sz)})"

            video_options.append(
                UIStreamOption(
                    id=fmt_id,
                    label=label,
                    type="combined" if is_comb else "video",
                    ext=def_video_fmt,
                    height=h,
                    fps=fps,
                    vcodec=vf.get("vcodec"),
                    acodec=v_audio_codec if v_audio_codec != "copy" else (vf.get("acodec") or (best_audio_fmt.get("acodec") if best_audio_fmt else None)),
                    filesize_bytes=total_sz,
                    filesize_str=format_size(total_sz),
                    is_direct_url=bool(vf.get("url") and (is_comb or (best_audio_fmt and best_audio_fmt.get("url")))),
                    has_video=True,
                    has_audio=bool(is_comb or best_audio_fmt),
                    video_format_id=v_id,
                    audio_format_id=a_id,
                    extra={"video_format": def_video_fmt, "video_audio_codec": v_audio_codec},
                )
            )

        seen_abrs = set()
        for af in sorted(audio_candidates, key=lambda f: int(f.get("abr") or 0), reverse=True):
            abr = int(af.get("abr") or 128)
            ac_str = str(af.get("acodec") or "")
            cname = "Opus" if "opus" in ac_str.lower() else ("M4A" if "mp4a" in ac_str.lower() else "Audio")
            if (abr, cname) in seen_abrs:
                continue
            seen_abrs.add((abr, cname))
            f_id = str(af.get("format_id", ""))
            f_sz = stream_get_size(af)
            f_ext = str(af.get("ext") or "m4a")
            extra_data = {"target_format": "opus" if "opus" in ac_str.lower() else "m4a"} if f_ext in ("webm", "mkv") else {}
            audio_options.append(
                UIStreamOption(
                    id=f_id,
                    label=f"Аудио {cname} • {abr} kbps ({format_size(f_sz)})",
                    type="audio",
                    ext=f_ext,
                    abr=abr,
                    acodec=ac_str,
                    filesize_bytes=f_sz,
                    filesize_str=format_size(f_sz),
                    is_direct_url=bool(af.get("url")),
                    has_video=False,
                    has_audio=True,
                    audio_format_id=f_id,
                    extra=extra_data,
                )
            )

        if is_playlist and not video_options:
            video_options = [
                UIStreamOption(id="bestvideo+bestaudio/best", label=f"Лучшее качество • {def_video_fmt.upper()}", type="combined", ext=def_video_fmt, is_recommended=True, extra={"video_format": def_video_fmt, "video_audio_codec": v_audio_codec}),
                UIStreamOption(id="bestvideo[height<=1080]+bestaudio/best[height<=1080]", label=f"1080p Full HD • {def_video_fmt.upper()}", type="video", ext=def_video_fmt, height=1080, extra={"video_format": def_video_fmt, "video_audio_codec": v_audio_codec}),
                UIStreamOption(id="bestvideo[height<=720]+bestaudio/best[height<=720]", label=f"720p HD • {def_video_fmt.upper()}", type="video", ext=def_video_fmt, height=720, extra={"video_format": def_video_fmt, "video_audio_codec": v_audio_codec}),
                UIStreamOption(id="bestvideo[height<=480]+bestaudio/best[height<=480]", label=f"480p • {def_video_fmt.upper()}", type="video", ext=def_video_fmt, height=480, extra={"video_format": def_video_fmt, "video_audio_codec": v_audio_codec}),
            ]

        thumb_options = [
            UIStreamOption(id="thumb_webp", label="Превью обложка (WebP - оригинал)", type="thumbnail", ext="webp", has_video=False, has_audio=False),
            UIStreamOption(id="thumb_png", label="Превью обложка (PNG)", type="thumbnail", ext="png", has_video=False, has_audio=False),
        ]

        audio_menu_options = cls.build_audio_menu_options(
            raw_formats,
            duration,
            def_audio_fmt=def_audio_fmt,
            mp3_quality=def_mp3_quality,
        )
        recommended_audio = next((a for a in audio_menu_options if a.is_recommended), audio_menu_options[0] if audio_menu_options else None)

        is_audio_content = media_type in ("audio", "track") or platform.lower() in ("youtube_music", "yt_music")
        if is_audio_content:
            recommended = recommended_audio
        elif video_options:
            cand_1080 = [v for v in video_options if v.height == 1080]
            recommended = cand_1080[0] if cand_1080 else video_options[0]
            recommended.is_recommended = True
        else:
            recommended = recommended_audio

        all_options = video_options + audio_menu_options + audio_options + thumb_options

        return ParsedStreamSummary(
            media_id=media_id,
            title=title,
            author=author,
            duration_seconds=duration,
            duration_str=format_duration(duration),
            thumbnail_url=thumb,
            platform=platform,
            media_type=media_type,
            is_playlist=is_playlist,
            entries_count=entries_count,
            video_options=video_options,
            audio_options=audio_options,
            audio_menu_options=audio_menu_options,
            thumbnail_options=thumb_options,
            all_options=all_options,
            recommended_option=recommended,
            recommended_audio_option=recommended_audio,
            subtitles_count=subtitles_count,
            chapters_count=chapters_count,
            chapters=norm_chapters,
            raw_metadata=raw_dict,
            errors=errors,
        )

    @classmethod
    def _detect_source_audio_label(cls, raw_formats: List[Dict[str, Any]], fmt_id: str) -> str:
        if isinstance(raw_formats, list):
            for f in raw_formats:
                if isinstance(f, dict) and str(f.get("format_id") or "") == str(fmt_id):
                    ac = str(f.get("acodec") or "").lower()
                    if "opus" in ac:
                        return "Opus"
                    if "mp4a" in ac or "aac" in ac:
                        return "M4A"
                    if "vorbis" in ac:
                        return "Vorbis"
                    if "mp3" in ac:
                        return "MP3"
        return "Opus"

    @classmethod
    def build_audio_menu_options(
        cls,
        raw_formats: List[Dict[str, Any]],
        duration_seconds: int = 0,
        def_audio_fmt: str = "opus",
        mp3_quality: str = "best",
    ) -> List[UIStreamOption]:
        opus_id, opus_abr, opus_sz = find_closest_opus_stream(raw_formats, target_abr=None)
        src_label = cls._detect_source_audio_label(raw_formats, opus_id)
        opus_sz_str = format_size(opus_sz) if opus_sz else (
            f"~{format_size(int((opus_abr * 1000 / 8) * duration_seconds))}" if duration_seconds > 0 else "Размер не указан"
        )
        opus_label = (
            "Opus (оригинал • best)"
            if src_label == "Opus"
            else f"{src_label} → Opus (best)"
        )
        opt_opus = UIStreamOption(
            id="audio_opus",
            label=opus_label,
            type="audio",
            ext="opus",
            abr=opus_abr,
            acodec="opus",
            filesize_bytes=opus_sz,
            filesize_str=opus_sz_str,
            audio_format_id=opus_id,
            has_video=False,
            has_audio=True,
            extra={"target_format": "opus", "target_bitrate": "0", "source_format_id": opus_id, "source_codec": src_label},
        )

        active_mp3 = normalize_mp3_quality(mp3_quality)
        mp3_variants: List[Dict[str, Any]] = []
        for key in MP3_QUALITY_ORDER:
            preset = MP3_QUALITY_PRESETS[key]
            est_kbps = int(preset["est_kbps"])
            est_bytes = int((est_kbps * 1000 / 8) * duration_seconds) if duration_seconds > 0 else None
            mp3_variants.append({
                "id": f"audio_mp3_{key}",
                "key": key,
                "label": f"{src_label} → MP3 ({key})",
                "est_kbps": est_kbps,
                "filesize_bytes": est_bytes,
                "filesize_str": f"~{format_size(est_bytes)}" if est_bytes else "Размер не указан",
            })

        active_var = next((v for v in mp3_variants if v["key"] == active_mp3), mp3_variants[0])
        opt_mp3 = UIStreamOption(
            id=f"audio_mp3_{active_mp3}",
            label=f"{src_label} → MP3",
            type="audio",
            ext="mp3",
            abr=active_var["est_kbps"],
            acodec="mp3",
            filesize_bytes=active_var["filesize_bytes"],
            filesize_str=active_var["filesize_str"],
            audio_format_id=opus_id,
            has_video=False,
            has_audio=True,
            extra={
                "target_format": "mp3",
                "target_bitrate": active_mp3,
                "source_format_id": opus_id,
                "source_codec": src_label,
                "mp3_variants": mp3_variants,
                "active_variant": active_mp3,
            },
        )

        m4a_id, m4a_abr, m4a_sz = find_best_m4a_stream(raw_formats)
        if m4a_id:
            m4a_src_id = m4a_id
            m4a_bitrate = m4a_abr or 128
            m4a_est = m4a_sz if m4a_sz else (
                int((m4a_bitrate * 1000 / 8) * duration_seconds) if duration_seconds > 0 else None
            )
            m4a_sz_str = format_size(m4a_sz) if m4a_sz else (
                f"~{format_size(m4a_est)}" if m4a_est else "Размер не указан"
            )
            m4a_label = "M4A (оригинал • best)"
            m4a_src_codec = "M4A"
        else:
            m4a_src_id = opus_id
            m4a_bitrate = 256
            m4a_est = int((256 * 1000 / 8) * duration_seconds) if duration_seconds > 0 else None
            m4a_sz_str = f"~{format_size(m4a_est)}" if m4a_est else "Размер не указан"
            m4a_label = "M4A (оригинал • best)" if src_label == "M4A" else f"{src_label} → M4A (best)"
            m4a_src_codec = src_label

        opt_m4a = UIStreamOption(
            id="audio_m4a",
            label=m4a_label,
            type="audio",
            ext="m4a",
            abr=m4a_bitrate,
            acodec="aac",
            filesize_bytes=m4a_est,
            filesize_str=m4a_sz_str,
            audio_format_id=m4a_src_id,
            has_video=False,
            has_audio=True,
            extra={"target_format": "m4a", "target_bitrate": "256", "source_format_id": m4a_src_id, "source_codec": m4a_src_codec},
        )

        wav_est = int(48000 * 2 * 2 * duration_seconds) if duration_seconds > 0 else None
        opt_wav = UIStreamOption(
            id="audio_wav",
            label=f"{src_label} → WAV (lossless)",
            type="audio",
            ext="wav",
            acodec="pcm_s16le",
            filesize_bytes=wav_est,
            filesize_str=f"~{format_size(wav_est)}" if wav_est else "Размер не указан",
            audio_format_id=opus_id,
            has_video=False,
            has_audio=True,
            extra={"target_format": "wav", "target_bitrate": None, "source_format_id": opus_id, "source_codec": src_label},
        )

        opt_flac = UIStreamOption(
            id="audio_flac",
            label=f"{src_label} → FLAC (lossless)",
            type="audio",
            ext="flac",
            acodec="flac",
            filesize_str="Размер не указан",
            audio_format_id=opus_id,
            has_video=False,
            has_audio=True,
            extra={"target_format": "flac", "target_bitrate": None, "source_format_id": opus_id, "source_codec": src_label},
        )

        clean_def = str(def_audio_fmt or "opus").lower().strip(".")
        opt_opus.is_recommended = (clean_def == "opus")
        opt_mp3.is_recommended = (clean_def == "mp3")
        opt_m4a.is_recommended = (clean_def in ("m4a", "aac"))
        opt_wav.is_recommended = (clean_def == "wav")
        opt_flac.is_recommended = (clean_def == "flac")

        return [opt_opus, opt_mp3, opt_m4a, opt_wav, opt_flac]
