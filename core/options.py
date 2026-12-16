# -*- coding: utf-8 -*-
"""
core/options.py
Single unified factory for yt-dlp options (replaces v1's duplicated command_builder.py + downloader/options.py).
YouTube & YouTube Music only. Uses embedded QuickJS-ng and embedded _ffmpeg.pyd.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Dict, Any, Optional, List, Callable, Union

from core.paths import get_project_root, ensure_local_ytdlp_in_path
from core.config import (
    get_video_audio_codec,
    get_ffmpeg_audio_args,
    normalize_mp3_quality,
    get_mp3_preset,
)

ensure_local_ytdlp_in_path()


def find_ffmpeg_binary(custom_path: Optional[str] = None) -> Optional[str]:
    """Optional external ffmpeg lookup (embedded _ffmpeg.pyd is used by default)."""
    if custom_path:
        p = Path(custom_path)
        if p.is_file():
            return str(p.resolve())
        if p.is_dir() and (p / "ffmpeg.exe").exists():
            return str((p / "ffmpeg.exe").resolve())
    root = get_project_root()
    for cand in (root / "ffmpeg" / "ffmpeg.exe", root / "ffmpeg.exe"):
        if cand.is_file():
            return str(cand.resolve())
    sys_ff = shutil.which("ffmpeg") or shutil.which("ffmpeg.exe")
    return str(Path(sys_ff).resolve()) if sys_ff else None


def _make_retry_sleep_fn(cancel_event: Optional[Any], fixed_delay: Optional[float] = None):
    def _sleep(n: int = 0) -> float:
        if cancel_event and cancel_event.is_set():
            from downloader.models import DownloadCancelledError
            raise DownloadCancelledError("Загрузка отменена пользователем")
        delay = fixed_delay if fixed_delay is not None else min(2.0 ** (n if isinstance(n, (int, float)) else 0), 5.0)
        if cancel_event is not None:
            if cancel_event.wait(delay):
                from downloader.models import DownloadCancelledError
                raise DownloadCancelledError("Загрузка отменена пользователем")
            return 0.0
        return delay
    return _sleep


def build_ydl_options(
    staging_dir: Union[str, Path],
    format_id: str = "bestvideo+bestaudio/best",
    is_audio: bool = False,
    audio_format: str = "opus",
    audio_quality: Optional[str] = None,
    output_template: Optional[str] = None,
    ffmpeg_path: Optional[str] = None,
    proxy_url: Optional[str] = None,
    cookie_file: Optional[str] = None,
    embed_thumbnail: bool = True,
    crop_music_cover: bool = True,
    embed_metadata: bool = True,
    download_subs: bool = False,
    sub_langs: Optional[List[str]] = None,
    available_sub_langs: Optional[List[str]] = None,
    mp3_quality: Optional[str] = "best",
    merge_output_format: Optional[str] = None,
    video_audio_codec: Optional[str] = None,
    continue_download: bool = True,
    no_overwrites: bool = True,
    concurrent_fragments: int = 5,
    http_chunk_size_mb: int = 10,
    player_clients: Optional[List[str]] = None,
    progress_hook: Optional[Callable[[Dict[str, Any]], None]] = None,
    postprocessor_hook: Optional[Callable[[Dict[str, Any]], None]] = None,
    logger: Optional[Any] = None,
    config: Optional[Dict[str, Any]] = None,
    extra_opts: Optional[Dict[str, Any]] = None,
    cancel_event: Optional[Any] = None,
) -> Dict[str, Any]:
    """Builds complete ydl_opts dict for yt_dlp.YoutubeDL."""
    staging = Path(staging_dir).resolve()
    resolved_ffmpeg = find_ffmpeg_binary(ffmpeg_path)

    default_tmpl = (
        "%(playlist_index&{:02d} - |)s%(artist,uploader)s - %(title)s.%(ext)s"
        if is_audio
        else "%(playlist_index&{:02d} - |)s%(uploader)s - %(title)s.%(ext)s"
    )
    template = output_template or default_tmpl

    raw_fmt = format_id or ("bestaudio/best" if is_audio else "bestvideo+bestaudio/best")
    if "/" not in raw_fmt:
        target_format = f"{raw_fmt}/bestaudio/best" if is_audio else f"{raw_fmt}/bestvideo+bestaudio/best"
    else:
        target_format = raw_fmt

    default_clients = ["web_music", "tv_samsung", "web", "visionos"] if is_audio else ["tv_samsung", "visionos", "web"]
    final_container = (merge_output_format or ("mkv" if "mkv" in (format_id or "") else "mp4")).lower().strip(".")

    ydl_opts: Dict[str, Any] = {
        "paths": {"home": str(staging), "temp": str(staging)},
        "outtmpl": {"default": template},
        "format": target_format,
        "noplaylist": False,
        "extractor_args": {
            "youtube": {"player_client": list(player_clients or default_clients)}
        },
        "concurrent_fragment_downloads": concurrent_fragments or 5,
        "http_chunk_size": (http_chunk_size_mb or 10) * 1048576,
        "buffersize": 16384,
        "socket_timeout": 30.0,
        "retries": 10,
        "fragment_retries": 10,
        "file_access_retries": 3,
        "retry_sleep_functions": {
            "http": _make_retry_sleep_fn(cancel_event, fixed_delay=None),
            "fragment": _make_retry_sleep_fn(cancel_event, fixed_delay=1.0),
        },
        "continuedl": continue_download,
        "overwrites": not no_overwrites,
        "nopart": False,
        "windowsfilenames": True,
        "restrictfilenames": False,
        "trim_file_name": 200,
        "prefer_ffmpeg": True,
        "merge_output_format": final_container,
        "remuxvideo": final_container,
        "js_runtimes": {"quickjs": {}},
        "remote_components": ["ejs:github"],
        "quiet": True,
        "no_warnings": True,
    }

    if cancel_event is not None:
        ydl_opts["cancel_event"] = cancel_event
    if resolved_ffmpeg:
        ydl_opts["ffmpeg_location"] = str(Path(resolved_ffmpeg).parent)
    if proxy_url:
        ydl_opts["proxy"] = proxy_url
    if cookie_file and Path(cookie_file).exists():
        ydl_opts["cookiefile"] = str(cookie_file)

    postprocessors: List[Dict[str, Any]] = []

    if not is_audio:
        target_v_codec = (video_audio_codec or get_video_audio_codec(config, final_container)).lower().strip(".")
        if target_v_codec != "copy":
            ffmpeg_a_opts = get_ffmpeg_audio_args(target_v_codec, mp3_quality=mp3_quality)
            pp_args = ydl_opts.setdefault("postprocessor_args", {})
            for pp_k in ("merger", "videoremuxer", "videoconvertor"):
                cur_args = list(pp_args.get(pp_k, []))
                for opt in ffmpeg_a_opts:
                    if opt not in cur_args:
                        cur_args.append(opt)
                pp_args[pp_k] = cur_args

        if final_container:
            postprocessors.append({"key": "FFmpegVideoRemuxer", "preferedformat": final_container})

    clean_audio_fmt = (audio_format or "opus").lower().strip(".") if is_audio else ""
    if is_audio:
        if clean_audio_fmt in ("webm", "mkv"):
            clean_audio_fmt = "opus"
        elif clean_audio_fmt == "aac":
            clean_audio_fmt = "m4a"
        if clean_audio_fmt == "opus":
            postprocessors.append({
                "key": "FFmpegExtractAudio",
                "preferredcodec": "opus",
                "preferredquality": str(audio_quality or "0"),
            })
        elif clean_audio_fmt == "mp3":
            raw_mp3_q = str(audio_quality or mp3_quality or "best").strip().lower()
            preset_name = normalize_mp3_quality(raw_mp3_q)
            preset = get_mp3_preset(preset_name)
            ydl_opts["mp3_preset"] = preset_name
            # Preserve explicit numeric bitrate if caller passed one (e.g. legacy "320");
            # otherwise pass VBR quality integer ("0"/"2"/"4") so yt-dlp's float_or_none keeps it intact.
            pref_q = raw_mp3_q if (raw_mp3_q.isdigit() and int(raw_mp3_q) > 10) else str(preset["vbr_q"])
            postprocessors.append({
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": pref_q,
            })
        elif clean_audio_fmt == "m4a":
            postprocessors.append({
                "key": "FFmpegExtractAudio",
                "preferredcodec": "m4a",
                "preferredquality": str(audio_quality or "256"),
            })
        elif clean_audio_fmt in ("wav", "flac"):
            postprocessors.append({
                "key": "FFmpegExtractAudio",
                "preferredcodec": clean_audio_fmt,
            })
        else:
            valid_codecs = {"mp3", "aac", "m4a", "opus", "vorbis", "flac", "alac", "wav"}
            chosen = clean_audio_fmt if clean_audio_fmt in valid_codecs else "opus"
            postprocessors.append({
                "key": "FFmpegExtractAudio",
                "preferredcodec": chosen,
                "preferredquality": str(audio_quality or "320"),
            })

    if is_audio:
        download_subs = False

    if download_subs and available_sub_langs is not None:
        active_langs = list(sub_langs or ["ru", "en"])
        matched: List[str] = []
        for l in active_langs:
            if l in available_sub_langs:
                matched.append(l)
            else:
                prefix_hit = next((a for a in available_sub_langs if a.startswith(f"{l}-") or a.startswith(l)), None)
                if prefix_hit:
                    matched.append(prefix_hit)
        if not matched:
            download_subs = False
        else:
            sub_langs = list(dict.fromkeys(matched))

    if download_subs:
        ydl_opts["writesubtitles"] = True
        ydl_opts["writeautomaticsub"] = True
        ydl_opts["subtitlesformat"] = "vtt/srt/best"
        if sub_langs:
            ydl_opts["subtitleslangs"] = list(sub_langs)
        postprocessors.append({"key": "FFmpegEmbedSubtitle"})

    if embed_metadata:
        postprocessors.append({"key": "FFmpegMetadata", "add_chapters": True, "add_metadata": True})

    if embed_thumbnail and clean_audio_fmt != "wav":
        ydl_opts["writethumbnail"] = True
        postprocessors.append({"key": "EmbedThumbnail"})

    if postprocessors:
        ydl_opts["postprocessors"] = postprocessors

    if progress_hook:
        ydl_opts.setdefault("progress_hooks", []).append(progress_hook)
    if postprocessor_hook:
        ydl_opts.setdefault("postprocessor_hooks", []).append(postprocessor_hook)
    if logger:
        ydl_opts["logger"] = logger

    if extra_opts:
        for k, v in extra_opts.items():
            if k == "extractor_args" and isinstance(v, dict):
                cur = ydl_opts.setdefault("extractor_args", {})
                for ek, ev in v.items():
                    if isinstance(ev, dict) and isinstance(cur.get(ek), dict):
                        cur[ek].update(ev)
                    else:
                        cur[ek] = ev
            elif k == "postprocessor_args" and isinstance(v, dict):
                cur_pp = ydl_opts.setdefault("postprocessor_args", {})
                for pk, pv in v.items():
                    if isinstance(pv, list) and isinstance(cur_pp.get(pk), list):
                        for item in pv:
                            if item not in cur_pp[pk]:
                                cur_pp[pk].append(item)
                    else:
                        cur_pp[pk] = pv
            else:
                ydl_opts[k] = v

    return ydl_opts
