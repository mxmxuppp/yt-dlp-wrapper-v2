# -*- coding: utf-8 -*-
"""
downloader/ytdlp_hooks.py
Zero-patch runtime shim that attaches embedded QuickJS-ng and embedded _ffmpeg.pyd / mutagen
MediaEngine onto any vanilla upstream yt-dlp package in memory.

Because all custom hooks live here rather than inside yt-dlp/yt_dlp/, updating yt-dlp
from upstream wheels requires zero source-file patching.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import types
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("downloader.ytdlp_hooks")

_HOOKS_INSTALLED_FOR_ID: Optional[int] = None
_HOOKS_LOCK = threading.RLock()

# ---------------------------------------------------------------------------
# 1. Embedded QuickJS-ng runner (in-process via vendor/py/_quickjs.pyd)
# ---------------------------------------------------------------------------

_QJS_ENGINE = None
_QJS_ERROR: Optional[str] = None
_QJS_VERSION = "0.17.0"
# OS thread stack must stay safely above QuickJS max stack (~4 MB headroom)
# so runaway JS recursion raises a catchable RangeError instead of OS stack overflow.
_QJS_STACK_SIZE = 16 * 1024 * 1024
_QJS_MAX_STACK_SIZE = 12 * 1024 * 1024
_QJS_MEMORY_LIMIT = 256 * 1024 * 1024
_QJS_TIME_LIMIT = 20
_QJS_PRELUDE = (
    "var __ejs_out=[];"
    "var console={log:function(x){__ejs_out.push(String(x)+\"\\n\");}};\n"
)
_QJS_EPILOGUE = "\n;__ejs_out.join(\"\");"


def _load_quickjs_engine():
    global _QJS_ENGINE, _QJS_ERROR, _QJS_VERSION
    if _QJS_ENGINE is not None or _QJS_ERROR is not None:
        return _QJS_ENGINE

    try:
        import quickjs
    except Exception as primary_exc:
        try:
            from core.paths import get_project_root
            vendor = get_project_root() / "vendor" / "py"
            if not (vendor / "quickjs").is_dir():
                raise primary_exc
            str_v = str(vendor.resolve())
            if str_v not in sys.path:
                sys.path.insert(0, str_v)
            import quickjs
        except Exception as secondary_exc:
            _QJS_ERROR = f"{primary_exc}; {secondary_exc}"
            return None

    _QJS_ENGINE = quickjs
    try:
        from importlib.metadata import version as _pkg_version
        _QJS_VERSION = ".".join(_pkg_version("quickjs-ng").split(".")[:3])
    except Exception:
        _QJS_VERSION = "0.17.0"
    return _QJS_ENGINE


def quickjs_is_available() -> bool:
    return _load_quickjs_engine() is not None


def quickjs_embedded_runtime_info():
    if _load_quickjs_engine() is None:
        return None
    try:
        from yt_dlp.utils._jsruntime import JsRuntimeInfo
        from yt_dlp.utils import version_tuple
        return JsRuntimeInfo(
            name="quickjs-ng",
            path="<embedded>",
            version=_QJS_VERSION,
            version_tuple=version_tuple(_QJS_VERSION, lenient=True),
            supported=True,
        )
    except Exception:
        return None


def quickjs_run_js_script(source: str) -> str:
    engine = _load_quickjs_engine()
    if engine is None:
        raise RuntimeError(
            f"Нативный модуль quickjs-ng недоступен ({_QJS_ERROR}). "
            "Использование внешних JS-рантаймов запрещено."
        )
    code = _QJS_PRELUDE + source + _QJS_EPILOGUE
    result: Dict[str, Any] = {}

    def _worker():
        try:
            ctx = engine.Context()
            ctx.set_memory_limit(_QJS_MEMORY_LIMIT)
            ctx.set_time_limit(_QJS_TIME_LIMIT)
            try:
                ctx.set_max_stack_size(_QJS_MAX_STACK_SIZE)
            except Exception:
                pass
            result["value"] = ctx.eval(code)
        except BaseException as exc:  # noqa: BLE001
            result["error"] = exc

    old_stack = threading.stack_size()
    try:
        threading.stack_size(_QJS_STACK_SIZE)
    except Exception:
        pass
    try:
        t = threading.Thread(target=_worker, name="quickjs-ejs", daemon=True)
        t.start()
    finally:
        try:
            threading.stack_size(old_stack)
        except Exception:
            pass

    t.join()
    if "error" in result:
        raise result["error"]
    val = result.get("value")
    return val if isinstance(val, str) else ""


# ---------------------------------------------------------------------------
# 2. Embedded MediaEngine (mutagen + mp4_muxer + isolated _ffmpeg.pyd)
# ---------------------------------------------------------------------------

try:
    import mutagen
    from mutagen.id3 import ID3, ID3NoHeaderError, TIT2, TPE1, TALB, TDRC, COMM, APIC
    from mutagen.mp4 import MP4, MP4Cover
    from mutagen.flac import FLAC, Picture
    from mutagen.oggopus import OggOpus
    from mutagen.oggvorbis import OggVorbis
    _MUTAGEN_AVAILABLE = True
except Exception:
    _MUTAGEN_AVAILABLE = False


def _is_mp4_audio(p: Path) -> bool:
    try:
        with open(p, "rb") as f:
            return b"smhd" in f.read(65536)
    except Exception:
        return False


def _is_mp4_video(p: Path) -> bool:
    try:
        with open(p, "rb") as f:
            return b"vmhd" in f.read(65536)
    except Exception:
        return False


def in_process_get_audio_codec(path: str | Path) -> Optional[str]:
    """Fast in-process audio codec detection without ffprobe.exe."""
    p = Path(path)
    ext = p.suffix.lower()
    ext_map = {
        ".mp3": "mp3",
        ".m4a": "aac",
        ".aac": "aac",
        ".opus": "opus",
        ".flac": "flac",
        ".wav": "pcm_s16le",
        ".ogg": "vorbis",
    }
    if ext in ext_map:
        return ext_map[ext]

    if not p.is_file() or p.stat().st_size == 0:
        return None

    if ext == ".mp4":
        try:
            size = p.stat().st_size
            read_win = 524288  # 512 KB covers large moov boxes (1080p/4K + cover art)
            with open(p, "rb") as fp:
                chunks = fp.read(read_win)
                if size > read_win:
                    fp.seek(max(0, size - read_win))
                    chunks += fp.read(read_win)
            if b"vmhd" in chunks and b"smhd" not in chunks:
                return None
            if b"Opus" in chunks or b"dOps" in chunks:
                return "opus"
            if b".mp3" in chunks:
                return "mp3"
            if b"fLaC" in chunks:
                return "flac"
            if b"ac-3" in chunks:
                return "ac3"
            if b"ec-3" in chunks:
                return "eac3"
            if b"alac" in chunks:
                return "alac"
            mp4a_idx = chunks.find(b"mp4a")
            if mp4a_idx != -1:
                idx = chunks.find(b"esds", mp4a_idx, mp4a_idx + 128)
                if idx != -1:
                    esds_slice = chunks[idx:idx + 64]
                    if b"\x04" in esds_slice and (b"\x6b\x15" in esds_slice or b"\x69\x15" in esds_slice):
                        return "mp3"
                return "aac"
        except Exception:
            pass
        if _is_mp4_audio(p):
            return "aac"

    try:
        with open(p, "rb") as fp:
            head = fp.read(8192)
            if head.startswith(b"\x1a\x45\xdf\xa3") or ext in (".webm", ".mkv"):
                if b"A_OPUS" in head or b"OpusHead" in head:
                    return "opus"
                if b"A_VORBIS" in head or b"vorbis" in head:
                    return "vorbis"
            if b"ftypM4A" in head or b"mp4a" in head or b"smhd" in head:
                return "aac"
            if head.startswith((b"\xff\xf1", b"\xff\xf9")):
                return "aac"
            if head.startswith(b"ID3") or head.startswith((b"\xff\xfb", b"\xff\xfa")):
                return "mp3"
    except Exception:
        pass

    if not _MUTAGEN_AVAILABLE:
        return None

    try:
        f = mutagen.File(str(p))
        if f is not None:
            mapping = {
                "MP3": "mp3",
                "MP4": "aac",
                "OggOpus": "opus",
                "FLAC": "flac",
                "WAVE": "pcm_s16le",
                "OggVorbis": "vorbis",
            }
            return mapping.get(type(f).__name__)
    except Exception:
        pass

    return None


def in_process_embed_metadata(filepath: str | Path, info: Dict[str, Any]) -> bool:
    p = Path(filepath)
    if not p.is_file() or not _MUTAGEN_AVAILABLE:
        return False

    title = info.get("title") or p.stem
    artist = info.get("artist") or info.get("uploader") or info.get("channel") or ""
    album = info.get("album") or ""
    year = str(info.get("release_year") or info.get("upload_date", "")[:4] or "")
    description = info.get("description") or ""
    ext = p.suffix.lower()

    try:
        if ext == ".mp3":
            try:
                audio = ID3(str(p))
            except ID3NoHeaderError:
                audio = ID3()
            if title:
                audio["TIT2"] = TIT2(encoding=3, text=title)
            if artist:
                audio["TPE1"] = TPE1(encoding=3, text=artist)
            if album:
                audio["TALB"] = TALB(encoding=3, text=album)
            if year:
                audio["TDRC"] = TDRC(encoding=3, text=year)
            if description:
                audio["COMM"] = COMM(encoding=3, lang="eng", desc="", text=description)
            audio.save(str(p), v2_version=3)
            return True
        if ext in (".mp4", ".m4a"):
            audio = MP4(str(p))
            if title:
                audio["\xa9nam"] = [title]
            if artist:
                audio["\xa9ART"] = [artist]
            if album:
                audio["\xa9alb"] = [album]
            if year:
                audio["\xa9day"] = [year]
            if description:
                audio["desc"] = [description]
            audio.save()
            return True
        if ext == ".flac":
            audio = FLAC(str(p))
            if title:
                audio["title"] = [title]
            if artist:
                audio["artist"] = [artist]
            if album:
                audio["album"] = [album]
            if year:
                audio["date"] = [year]
            audio.save()
            return True
        if ext in (".opus", ".ogg"):
            audio = OggOpus(str(p)) if ext == ".opus" else OggVorbis(str(p))
            if title:
                audio["title"] = [title]
            if artist:
                audio["artist"] = [artist]
            if album:
                audio["album"] = [album]
            if year:
                audio["date"] = [year]
            audio.save()
            return True
    except Exception:
        pass
    return False


def in_process_embed_thumbnail(filepath: str | Path, cover_path: str | Path) -> bool:
    p = Path(filepath)
    cp = Path(cover_path)
    if not p.is_file() or not cp.is_file() or not _MUTAGEN_AVAILABLE:
        return False

    try:
        cover_data = cp.read_bytes()
    except Exception:
        return False
    if not cover_data:
        return False

    mime = "image/jpeg"
    if cover_data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif cover_data.startswith(b"RIFF") and b"WEBP" in cover_data[8:16]:
        mime = "image/webp"

    ext = p.suffix.lower()
    try:
        if ext == ".mp3":
            try:
                tags = ID3(str(p))
            except ID3NoHeaderError:
                tags = ID3()
            tags["APIC"] = APIC(encoding=3, mime=mime, type=3, desc="Cover", data=cover_data)
            tags.save(str(p), v2_version=3)
            return True
        if ext in (".mp4", ".m4a"):
            audio = MP4(str(p))
            fmt = MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG
            audio["covr"] = [MP4Cover(cover_data, imageformat=fmt)]
            audio.save()
            return True
        if ext == ".flac":
            audio = FLAC(str(p))
            pic = Picture()
            pic.data = cover_data
            pic.type = 3
            pic.mime = mime
            pic.desc = "Cover"
            audio.clear_pictures()
            audio.add_picture(pic)
            audio.save()
            return True
        if ext == ".opus":
            import base64
            audio = OggOpus(str(p))
            pic = Picture()
            pic.data = cover_data
            pic.type = 3
            pic.mime = mime
            pic.desc = "Cover"
            audio["metadata_block_picture"] = [base64.b64encode(pic.write()).decode("ascii")]
            audio.save()
            return True
    except Exception:
        pass
    return False


def _safe_ffmpeg_threads() -> int:
    """Caps FFmpeg thread count at ~75% of logical CPUs to stay safely below 90% host CPU."""
    cores = os.cpu_count() or 2
    return max(1, min(cores, int(cores * 0.75)))


def _escape_ffmetadata_val(value: str) -> str:
    s = str(value or "")
    s = s.replace("\\", "\\\\").replace("=", "\\=").replace(";", "\\;").replace("#", "\\#")
    s = s.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\\n")
    return s


def _write_ffmetadata_file(info: Dict[str, Any], dest_dir: Path) -> Optional[Path]:
    """Generates a UTF-8 FFmpeg metadata + chapters sidecar file in < 1 ms."""
    import uuid

    lines = [";FFMETADATA1"]
    title = str(info.get("title") or "").strip()
    artist = str(info.get("artist") or info.get("uploader") or info.get("channel") or "").strip()
    album = str(info.get("album") or "").strip()
    year = str(info.get("release_year") or str(info.get("upload_date") or "")[:4] or "").strip()
    desc = str(info.get("description") or "").strip()
    if len(desc) > 4000:
        desc = desc[:4000]

    if title:
        lines.append(f"title={_escape_ffmetadata_val(title)}")
    if artist:
        lines.append(f"artist={_escape_ffmetadata_val(artist)}")
    if album:
        lines.append(f"album={_escape_ffmetadata_val(album)}")
    if year:
        lines.append(f"date={_escape_ffmetadata_val(year)}")
    if desc:
        lines.append(f"comment={_escape_ffmetadata_val(desc)}")

    chapters = info.get("chapters") or []
    dur_val = float(info.get("duration") or 0.0)
    if isinstance(chapters, list):
        for idx, ch in enumerate(chapters):
            if not isinstance(ch, dict):
                continue
            try:
                st = max(0.0, float(ch.get("start_time")))
            except (TypeError, ValueError):
                continue
            et_raw = ch.get("end_time")
            et = None
            if et_raw is not None:
                try:
                    et = float(et_raw)
                except (TypeError, ValueError):
                    et = None
            if et is None or et <= st:
                if idx + 1 < len(chapters) and isinstance(chapters[idx + 1], dict):
                    try:
                        et = float(chapters[idx + 1].get("start_time"))
                    except (TypeError, ValueError):
                        et = None
                if (et is None or et <= st) and dur_val > st:
                    et = dur_val
            if et is None or et <= st:
                continue
            ch_title = str(ch.get("title") or f"Chapter {idx + 1}").strip()
            lines.append("[CHAPTER]")
            lines.append("TIMEBASE=1/1000")
            lines.append(f"START={int(round(st * 1000.0))}")
            lines.append(f"END={int(round(et * 1000.0))}")
            lines.append(f"title={_escape_ffmetadata_val(ch_title)}")

    if len(lines) <= 1:
        return None
    meta_path = dest_dir / f"_ffmeta_{uuid.uuid4().hex[:8]}.txt"
    try:
        meta_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return meta_path
    except Exception:
        return None


def _convert_thumb_to_jpeg_in_process(thumb_path: Path) -> Optional[Path]:
    """Converts WebP/other thumbnail to compact JPEG in memory via PIL (~10 ms, zero FFmpeg)."""
    if not thumb_path.is_file() or thumb_path.stat().st_size == 0:
        return None
    ext = thumb_path.suffix.lower()
    if ext in (".jpg", ".jpeg"):
        return thumb_path
    try:
        from PIL import Image
        out_jpg = thumb_path.with_name(f"{thumb_path.stem}_embed.jpg")
        with Image.open(thumb_path) as im:
            rgb = im.convert("RGB") if im.mode != "RGB" else im
            rgb.save(out_jpg, "JPEG", quality=92)
        if out_jpg.is_file() and out_jpg.stat().st_size > 0:
            return out_jpg
    except Exception:
        pass
    return None


def _try_fast_mp4_mux_only(files_to_merge: List[str], destination_path: str) -> bool:
    """Pure in-process MP4+M4A mux (~20 ms, moov at tail so mutagen appends tags/cover in ~10 ms)."""
    if len(files_to_merge) != 2:
        return False
    dest_p = Path(destination_path)
    if dest_p.suffix.lower() != ".mp4":
        return False
    f1, f2 = Path(files_to_merge[0]), Path(files_to_merge[1])
    ext1, ext2 = f1.suffix.lower(), f2.suffix.lower()
    video_file = None
    audio_file = None
    if _is_mp4_video(f1) and _is_mp4_audio(f2):
        video_file, audio_file = f1, f2
    elif _is_mp4_video(f2) and _is_mp4_audio(f1):
        video_file, audio_file = f2, f1
    elif ext1 == ".mp4" and ext2 in (".m4a", ".mp4"):
        video_file, audio_file = f1, f2
    elif ext2 == ".mp4" and ext1 in (".m4a", ".mp4"):
        video_file, audio_file = f2, f1
    if video_file is None or audio_file is None:
        return False
    try:
        from downloader.mp4_muxer import remux_mp4
        return bool(remux_mp4(video_file, audio_file, destination_path))
    except Exception as e:
        logger.debug("mp4_muxer fast path fallback: %s", e)
        return False


def _get_embedded_ffmpeg_runner():
    try:
        from downloader.ffmpeg_worker import run_ffmpeg_isolated
        return run_ffmpeg_isolated
    except ImportError:
        from downloader import _ffmpeg
        return _ffmpeg.run


def in_process_merge_formats(files_to_merge: List[str], destination_path: str) -> bool:
    if len(files_to_merge) != 2:
        return False

    f1, f2 = Path(files_to_merge[0]), Path(files_to_merge[1])
    ext1, ext2 = f1.suffix.lower(), f2.suffix.lower()

    video_file = None
    audio_file = None
    if _is_mp4_video(f1) and _is_mp4_audio(f2):
        video_file, audio_file = f1, f2
    elif _is_mp4_video(f2) and _is_mp4_audio(f1):
        video_file, audio_file = f2, f1
    elif ext1 == ".mp4" and ext2 in (".m4a", ".mp4"):
        video_file, audio_file = f1, f2
    elif ext2 == ".mp4" and ext1 in (".m4a", ".mp4"):
        video_file, audio_file = f2, f1

    dest_p = Path(destination_path)
    dest_ext = dest_p.suffix.lower()

    if dest_ext == ".mp4" and video_file is not None and audio_file is not None:
        try:
            from downloader.mp4_muxer import remux_mp4
            if remux_mp4(video_file, audio_file, destination_path):
                return True
        except Exception as e:
            logger.debug("mp4_muxer fallback: %s", e)

    try:
        ffmpeg_run = _get_embedded_ffmpeg_runner()
        c1 = in_process_get_audio_codec(f1)
        c2 = in_process_get_audio_codec(f2)
        if c1 and not c2:
            audio_codec = c1
        elif c2 and not c1:
            audio_codec = c2
        elif audio_file is not None:
            audio_codec = in_process_get_audio_codec(audio_file)
        else:
            audio_codec = c1 or c2

        cmd = ["-y", "-i", str(f1), "-i", str(f2), "-c", "copy"]
        if dest_ext in (".mp4", ".m4a", ".mov"):
            cmd += ["-movflags", "+faststart"]
            if audio_codec == "aac":
                cmd += ["-bsf:a", "aac_adtstoasc"]
        cmd.append(str(dest_p))

        rc, _, err = ffmpeg_run(cmd)
        if rc == 0 and dest_p.is_file() and dest_p.stat().st_size > 0:
            return True
        logger.warning("in-process ffmpeg merge failed (rc=%s): %s", rc, err)
    except Exception as e:
        logger.warning("Ошибка in-process merge formats: %s", e)
    return False


def in_process_extract_audio(
    information: Dict[str, Any],
    mapping: str,
    preferred_quality: Any,
    mp3_preset: Optional[str] = None,
    progress_cb: Optional[Any] = None,
    cancel_event: Optional[Any] = None,
) -> Optional[Tuple[List[str], Dict[str, Any]]]:
    filepath = information.get("filepath")
    if not filepath:
        return None
    p = Path(filepath)
    if not p.is_file():
        return None

    target_fmt = mapping.lower() if mapping else "best"
    if target_fmt == "best":
        target_fmt = "mp3"

    ext = p.suffix.lower().lstrip(".")
    if ext == target_fmt:
        # YouTube DASH .m4a (itag 140) is fragmented fMP4 (moof+mdat); remuxing to standard
        # non-fragmented M4A (-c:a copy +faststart) takes ~25ms and guarantees player/editor compatibility.
        if ext == "m4a":
            try:
                with open(p, "rb") as _fp:
                    head = _fp.read(65536)
                if b"moof" in head or b"mvex" in head:
                    tmp_m4a = p.with_name(f"{p.stem}_std.m4a")
                    ffmpeg_run = _get_embedded_ffmpeg_runner()
                    rc, _, _ = ffmpeg_run([
                        "-y", "-loglevel", "error",
                        "-i", str(p), "-vn", "-c:a", "copy", "-movflags", "+faststart",
                        str(tmp_m4a),
                    ])
                    if rc == 0 and tmp_m4a.is_file() and tmp_m4a.stat().st_size > 0:
                        os.replace(tmp_m4a, p)
                    elif tmp_m4a.is_file():
                        tmp_m4a.unlink(missing_ok=True)
            except Exception as e:
                logger.debug("DASH m4a de-fragmentation skipped: %s", e)
        return [], information

    dest_path = p.with_suffix("." + target_fmt)
    src_codec = in_process_get_audio_codec(p)
    if not src_codec:
        raw_ac = str(information.get("acodec") or "").lower()
        if "opus" in raw_ac:
            src_codec = "opus"
        elif "mp4a" in raw_ac or "aac" in raw_ac:
            src_codec = "aac"
        elif "mp3" in raw_ac:
            src_codec = "mp3"
        elif "vorbis" in raw_ac:
            src_codec = "vorbis"
        elif "flac" in raw_ac:
            src_codec = "flac"

    duration_sec = information.get("duration")
    try:
        from downloader.audio_pipeline import transcode_audio_file
        ok = transcode_audio_file(
            input_path=p,
            dest_path=dest_path,
            target_fmt=target_fmt,
            src_codec=src_codec,
            preferred_quality=preferred_quality,
            mp3_preset=mp3_preset,
            duration_sec=float(duration_sec) if duration_sec else None,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
        )
        if ok and dest_path.is_file() and dest_path.stat().st_size > 0:
            information["filepath"] = str(dest_path)
            information["ext"] = target_fmt
            return [str(p)], information
    except Exception as e:
        from downloader.models import DownloadCancelledError
        if isinstance(e, DownloadCancelledError):
            raise
        logger.warning("in_process_extract_audio via audio_pipeline не удался: %s", e)
    return None


def _extract_target_audio_codec(args) -> Optional[str]:
    encoder_to_codec = {
        "libmp3lame": "mp3",
        "mp3": "mp3",
        "aac": "aac",
        "libfdk_aac": "aac",
        "libopus": "opus",
        "opus": "opus",
        "flac": "flac",
        "pcm_s16le": "pcm_s16le",
        "ac3": "ac3",
        "eac3": "eac3",
        "alac": "alac",
        "libvorbis": "vorbis",
        "vorbis": "vorbis",
        "copy": "copy",
    }
    for idx, tok in enumerate(args or ()):
        if tok in ("-c:a", "-acodec", "-codec:a") and idx + 1 < len(args):
            raw = str(args[idx + 1]).strip().lower()
            return encoder_to_codec.get(raw, raw)
    return None


# ---------------------------------------------------------------------------
# 3. Runtime installation onto imported yt_dlp package
# ---------------------------------------------------------------------------

def _publish_compat_submodules() -> None:
    """Publishes virtual yt_dlp.utils._quickjs_embedded and _media_engine_embedded modules
    so existing callers/tests keep working on vanilla upstream yt-dlp overlays."""
    qjs_mod = types.ModuleType("yt_dlp.utils._quickjs_embedded")
    qjs_mod.is_available = quickjs_is_available
    qjs_mod.embedded_runtime_info = quickjs_embedded_runtime_info
    qjs_mod.run_js_script = quickjs_run_js_script
    sys.modules["yt_dlp.utils._quickjs_embedded"] = qjs_mod

    me_mod = types.ModuleType("yt_dlp.utils._media_engine_embedded")
    me_mod.in_process_get_audio_codec = in_process_get_audio_codec
    me_mod.in_process_embed_metadata = in_process_embed_metadata
    me_mod.in_process_embed_thumbnail = in_process_embed_thumbnail
    me_mod.in_process_merge_formats = in_process_merge_formats
    me_mod.in_process_extract_audio = in_process_extract_audio
    sys.modules["yt_dlp.utils._media_engine_embedded"] = me_mod


def _install_quickjs_hooks() -> None:
    from yt_dlp.globals import supported_js_runtimes
    from yt_dlp.utils._jsruntime import JsRuntime
    from yt_dlp.extractor.youtube.jsc._builtin.ejs import EJSBaseJCP
    from yt_dlp.extractor.youtube.jsc.provider import (
        JsChallengeProvider,
        JsChallengeProviderError,
        JsChallengeRequest,
        register_preference,
        register_provider,
    )
    from yt_dlp.extractor.youtube.jsc import _registry as jsc_registry
    from yt_dlp.extractor.youtube.pot._provider import BuiltinIEContentProvider

    class EmbeddedQuickJsRuntime(JsRuntime):
        MIN_SUPPORTED_VERSION = (2023, 12, 9)

        def _info(self):
            return quickjs_embedded_runtime_info()

    # Keep exclusively our in-process quickjs runtime registered
    supported_js_runtimes.value.clear()
    supported_js_runtimes.value["quickjs"] = EmbeddedQuickJsRuntime

    # Drop external deno/node/bun/qjs CLI providers so yt-dlp never spawns external JS runtimes
    if hasattr(jsc_registry, "_jsc_providers") and hasattr(jsc_registry._jsc_providers, "value"):
        for pname in list(jsc_registry._jsc_providers.value.keys()):
            if pname != "EmbeddedQuickJS":
                jsc_registry._jsc_providers.value.pop(pname, None)

    if not getattr(jsc_registry, "_embedded_qjs_registered", False):
        @register_provider
        class EmbeddedQuickJSJCP(EJSBaseJCP, BuiltinIEContentProvider):
            PROVIDER_NAME = "quickjs"
            JS_RUNTIME_NAME = "quickjs"

            def _run_js_runtime(self, stdin: str, /) -> str:
                try:
                    out = quickjs_run_js_script(stdin)
                except Exception as exc:
                    raise JsChallengeProviderError(f"Embedded QuickJS failed: {exc}") from exc
                if out is not None:
                    return out
                raise JsChallengeProviderError(
                    "Embedded QuickJS module is unavailable. External runtimes are disabled."
                )

        @register_preference(EmbeddedQuickJSJCP)
        def _embedded_qjs_pref(provider: JsChallengeProvider, requests: list[JsChallengeRequest]) -> int:
            return 999

        jsc_registry._embedded_qjs_registered = True

    import yt_dlp
    if not getattr(yt_dlp.YoutubeDL.__init__, "_embedded_qjs_wrapped", False):
        _orig_ydl_init = yt_dlp.YoutubeDL.__init__

        def _wrapped_ydl_init(self, params=None, *args, **kwargs):
            if params is None:
                params = {"js_runtimes": {"quickjs": {}}}
            elif isinstance(params, dict) and "js_runtimes" not in params:
                params = dict(params)
                params["js_runtimes"] = {"quickjs": {}}
            return _orig_ydl_init(self, params, *args, **kwargs)

        _wrapped_ydl_init._embedded_qjs_wrapped = True
        yt_dlp.YoutubeDL.__init__ = _wrapped_ydl_init


def _install_ffmpeg_and_media_hooks() -> None:
    import itertools
    from yt_dlp.postprocessor import ffmpeg as ff_mod
    from yt_dlp.postprocessor import embedthumbnail as eth_mod
    from yt_dlp.utils import (
        Popen,
        encodeArgument,
        prepend_extension,
        shell_quote,
        variadic,
    )

    FFmpegPostProcessor = ff_mod.FFmpegPostProcessor
    if getattr(FFmpegPostProcessor, "_embedded_hooks_installed", False):
        return

    # 1. available & check_version
    FFmpegPostProcessor.available = property(lambda self: True)
    _orig_check_version = FFmpegPostProcessor.check_version

    def _check_version(self):
        if not self.basename:
            return
        return _orig_check_version(self)

    FFmpegPostProcessor.check_version = _check_version

    # 2. get_audio_codec
    _orig_get_audio_codec = FFmpegPostProcessor.get_audio_codec

    def _get_audio_codec(self, path):
        try:
            c = in_process_get_audio_codec(path)
            if c:
                return c
        except Exception:
            pass
        return _orig_get_audio_codec(self, path)

    FFmpegPostProcessor.get_audio_codec = _get_audio_codec

    # 3. real_run_ffmpeg: isolated _ffmpeg.pyd worker with optional external ffmpeg fallback
    def _real_run_ffmpeg(self, input_path_opts, output_path_opts, *, expected_retcodes=(0,)):
        self.check_version()
        oldest_mtime = min(os.stat(path).st_mtime for path, _ in input_path_opts if path)
        cmd = [self.executable or "ffmpeg", encodeArgument("-y")]
        if (self.basename or "ffmpeg") == "ffmpeg":
            cmd += [encodeArgument("-loglevel"), encodeArgument("repeat+info")]

        dl_params = getattr(self._downloader, "params", {}) or {}
        defer_faststart = bool(dl_params.get("defer_faststart", False))
        # Avoid moving moov to front on intermediate passes when EmbedThumbnailPP will still mutate the MP4
        pps_list = getattr(self._downloader, "_pps", {}).get("post_process", []) if self._downloader else []
        pending_thumb_embed = (
            self.__class__.__name__ != "EmbedThumbnailPP"
            and any(pp.__class__.__name__ == "EmbedThumbnailPP" for pp in pps_list)
        )
        allow_faststart = (not defer_faststart) and (not pending_thumb_embed)

        def make_args(file, args, name, number):
            keys = [f"_{name}{number}", f"_{name}"]
            if name == "o":
                if allow_faststart and os.path.splitext(str(file))[1].lower() in (".mp4", ".m4a", ".mov"):
                    args += ["-movflags", "+faststart"]
                if number == 1:
                    keys.append("")
            args += self._configuration_args(self.basename or "ffmpeg", keys)
            if name == "i":
                args.append("-i")
            return [encodeArgument(arg) for arg in args] + [self._ffmpeg_filename_argument(file)]

        for arg_type, path_opts in (("i", input_path_opts), ("o", output_path_opts)):
            cmd += itertools.chain.from_iterable(
                make_args(path, list(opts), arg_type, i + 1)
                for i, (path, opts) in enumerate(path_opts) if path
            )

        self.write_debug(f"ffmpeg command line: {shell_quote(cmd)}")
        returncode = -1
        stderr = ""
        try:
            ffmpeg_run = _get_embedded_ffmpeg_runner()
            returncode, _, stderr = ffmpeg_run(cmd[1:])
        except Exception:
            returncode = -1

        if returncode not in variadic(expected_retcodes) and self.executable:
            try:
                popen_kwargs = {
                    "text": True,
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.PIPE,
                    "stdin": subprocess.PIPE,
                }
                if os.name == "nt":
                    popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                _, ext_stderr, ext_rc = Popen.run(cmd, **popen_kwargs)
                returncode, stderr = ext_rc, ext_stderr
            except OSError:
                pass

        if returncode not in variadic(expected_retcodes):
            self.write_debug(stderr)
            err_lines = stderr.strip().splitlines()
            raise ff_mod.FFmpegPostProcessorError(
                err_lines[-1] if err_lines else f"ffmpeg failed (rc={returncode})"
            )
        for out_path, _ in output_path_opts:
            if out_path:
                self.try_utime(out_path, oldest_mtime, oldest_mtime)
        return stderr

    FFmpegPostProcessor.real_run_ffmpeg = _real_run_ffmpeg

    # 4. FFmpegMergerPP.run: ~20ms MP4 muxer OR One-Pass FFmpeg Finalizer (merge + audio codec + metadata/chapters + JPEG cover)
    FFmpegMergerPP = ff_mod.FFmpegMergerPP

    def _merger_run(self, info):
        filename = info["filepath"]
        dest_p = Path(filename)
        dest_ext = dest_p.suffix.lower()
        files_to_merge = list(info.get("__files_to_merge") or [])
        extra_args = self._configuration_args(self.basename or "ffmpeg", ["_o1", "_o", ""])
        target_acodec = _extract_target_audio_codec(extra_args)

        needs_audio_transcode = False
        if target_acodec and target_acodec != "copy":
            source_acodec = None
            for fmt in info.get("requested_formats") or ():
                if fmt.get("acodec") and fmt.get("acodec") != "none":
                    raw_ac = str(fmt.get("acodec")).lower()
                    if "mp4a" in raw_ac or "aac" in raw_ac:
                        source_acodec = "aac"
                    elif "opus" in raw_ac:
                        source_acodec = "opus"
                    elif "mp3" in raw_ac:
                        source_acodec = "mp3"
                    elif "vorbis" in raw_ac:
                        source_acodec = "vorbis"
                    elif "flac" in raw_ac:
                        source_acodec = "flac"
                    else:
                        source_acodec = raw_ac
                    break
            if source_acodec is None:
                for fp in files_to_merge:
                    detected = self.get_audio_codec(fp)
                    if detected:
                        source_acodec = detected
                        break
            needs_audio_transcode = (source_acodec != target_acodec)

        dl_params = getattr(self._downloader, "params", {}) or {}
        defer_faststart = bool(dl_params.get("defer_faststart", False))
        pps_list = getattr(self._downloader, "_pps", {}).get("post_process", []) if self._downloader else []
        want_meta = any(pp.__class__.__name__ == "FFmpegMetadataPP" for pp in pps_list)
        want_thumb = any(pp.__class__.__name__ == "EmbedThumbnailPP" for pp in pps_list)
        want_chapters = want_meta and bool(info.get("chapters"))

        sliced_files = dl_params.get("range_sliced_files") or set()
        kept_intervals = dl_params.get("range_kept_intervals") or []
        any_range_sliced = bool(
            kept_intervals
            and any(os.path.abspath(str(fp)) in sliced_files for fp in files_to_merge)
        )

        # Fast Path A: Pure in-process MP4+M4A mux (~20 ms, moov at tail -> mutagen tags/cover in ~15 ms)
        if not any_range_sliced and not needs_audio_transcode and not want_chapters and _try_fast_mp4_mux_only(files_to_merge, filename):
            info["__audio_transcoded"] = True
            return files_to_merge, info

        # Fast Path B: One-Pass FFmpeg Finalizer (merges streams + optional range cut + transcodes audio
        # if needed + embeds metadata/chapters + embeds PIL-converted JPEG cover + faststart!)
        if len(files_to_merge) >= 2 and dest_ext in (".mp4", ".m4a", ".mov", ".mkv"):
            meta_file: Optional[Path] = None
            temp_cover_jpg: Optional[Path] = None
            temp_fast_mp3: Optional[Path] = None
            temp_range_files: List[Path] = []
            temp_filename = prepend_extension(filename, "temp")
            try:
                effective_files = list(files_to_merge)
                effective_needs_transcode = needs_audio_transcode
                req_fmts = info.get("requested_formats") or []
                cancel_ev = dl_params.get("cancel_event")

                meta_source_info = info
                if any_range_sliced:
                    from downloader.range_downloader import adjust_chapters_for_intervals
                    adj_chapters = adjust_chapters_for_intervals(info.get("chapters"), kept_intervals)
                    meta_source_info = dict(info)
                    meta_source_info["chapters"] = adj_chapters
                    meta_source_info["duration"] = sum(max(0.0, e - s) for s, e in kept_intervals)
                    info["chapters"] = adj_chapters

                # Multi-core parallel RAM MP3 pre-encode for MP4/MKV+MP3 (skip for range-sliced inputs so
                # FFmpeg cuts and encodes only the kept seconds directly on synced timestamps)
                if (
                    not any_range_sliced
                    and effective_needs_transcode
                    and target_acodec == "mp3"
                    and len(req_fmts) == len(effective_files)
                ):
                    aud_idx = next(
                        (
                            i for i, fmt in enumerate(req_fmts)
                            if fmt.get("acodec") not in (None, "none") and fmt.get("vcodec") in (None, "none")
                        ),
                        None,
                    )
                    dur_sec = float(info.get("duration") or 0.0)
                    if aud_idx is not None and (dur_sec >= 35.0 or Path(effective_files[aud_idx]).stat().st_size >= 450_000):
                        try:
                            from downloader.audio_pipeline import transcode_audio_file
                            import uuid as _uuid

                            aud_src = Path(effective_files[aud_idx])
                            cand_mp3 = dest_p.parent / f"_fast_a_{_uuid.uuid4().hex[:8]}.mp3"
                            mp3_preset = dl_params.get("mp3_preset") or "best"
                            ok_mp3 = transcode_audio_file(
                                input_path=aud_src,
                                dest_path=cand_mp3,
                                target_fmt="mp3",
                                mp3_preset=mp3_preset,
                                duration_sec=dur_sec if dur_sec > 0 else None,
                                cancel_event=cancel_ev,
                            )
                            if ok_mp3 and cand_mp3.is_file() and cand_mp3.stat().st_size > 0:
                                temp_fast_mp3 = cand_mp3
                                effective_files[aud_idx] = str(cand_mp3)
                                effective_needs_transcode = False
                        except Exception as mp3_err:
                            from downloader.models import DownloadCancelledError
                            if isinstance(mp3_err, DownloadCancelledError):
                                raise
                            logger.debug("Parallel MP3 pre-encode fallback: %s", mp3_err)

                def _prepare_meta_and_cover() -> Tuple[Optional[Path], Optional[Path], Optional[str]]:
                    m_path: Optional[Path] = None
                    c_jpg: Optional[Path] = None
                    c_orig: Optional[str] = None
                    if want_meta:
                        m_path = _write_ffmetadata_file(meta_source_info, dest_p.parent)
                    if want_thumb and dest_ext in (".mp4", ".m4a", ".mov") and info.get("thumbnails"):
                        t_idx = next((-i for i, t in enumerate(info["thumbnails"][::-1], 1) if t.get("filepath")), None)
                        if t_idx is not None:
                            cand_fp = Path(info["thumbnails"][t_idx]["filepath"])
                            if cand_fp.is_file() and cand_fp.stat().st_size > 0:
                                c_orig = str(cand_fp)
                                jpg_p = _convert_thumb_to_jpeg_in_process(cand_fp)
                                if jpg_p is not None:
                                    c_jpg = jpg_p
                    return m_path, c_jpg, c_orig

                def _trim_subtitles_after_cut() -> None:
                    req_subs = info.get("requested_subtitles") or {}
                    if not isinstance(req_subs, dict) or not req_subs:
                        return
                    from downloader.range_downloader import trim_vtt_file_for_intervals
                    for sub_entry in req_subs.values():
                        if isinstance(sub_entry, dict) and sub_entry.get("filepath"):
                            sp = Path(sub_entry["filepath"])
                            if sp.suffix.lower() == ".vtt" and sp.is_file():
                                trim_vtt_file_for_intervals(sp, kept_intervals)

                def _build_stream_maps(target_cmd: List[str]) -> None:
                    audio_streams = 0
                    if len(req_fmts) == len(effective_files):
                        for i, fmt in enumerate(req_fmts):
                            if fmt.get("vcodec") != "none":
                                target_cmd.extend(["-map", f"{i}:v:0"])
                            if fmt.get("acodec") != "none":
                                target_cmd.extend(["-map", f"{i}:a:0"])
                                aac_fixup = (
                                    not effective_needs_transcode
                                    and temp_fast_mp3 is None
                                    and str(fmt.get("protocol") or "").startswith("m3u8")
                                    and self.get_audio_codec(fmt["filepath"]) == "aac"
                                )
                                if aac_fixup:
                                    target_cmd.extend([f"-bsf:a:{audio_streams}", "aac_adtstoasc"])
                                audio_streams += 1
                    else:
                        for i in range(len(effective_files)):
                            target_cmd.extend(["-map", str(i)])

                ffmpeg_run = _get_embedded_ffmpeg_runner()
                threads_str = str(_safe_ffmpeg_threads())

                # Multi-interval SponsorBlock cut on range-sliced streams: slice each interval from raw inputs,
                # then concat + embed metadata/chapters/cover + faststart.
                if any_range_sliced and len(kept_intervals) > 1:
                    import uuid as _uuid
                    run_id = _uuid.uuid4().hex[:8]
                    part_paths: List[Path] = []
                    all_parts_ok = True
                    for idx, (sk, ek) in enumerate(kept_intervals):
                        if cancel_ev and cancel_ev.is_set():
                            from downloader.models import DownloadCancelledError
                            raise DownloadCancelledError("Загрузка отменена")
                        dur_k = max(0.05, float(ek) - float(sk))
                        part_p = dest_p.parent / f"_rcut_part_{run_id}_{idx:03d}{dest_ext}"
                        temp_range_files.append(part_p)
                        p_cmd: List[str] = ["-y", "-loglevel", "error", "-threads", threads_str]
                        for fp in effective_files:
                            p_cmd.extend(["-seek_timestamp", "1", "-ss", f"{sk:.3f}", "-t", f"{dur_k:.3f}", "-i", str(fp)])
                        _build_stream_maps(p_cmd)
                        p_cmd.extend(["-c:v:0", "copy"])
                        if effective_needs_transcode and extra_args:
                            p_cmd.extend(list(extra_args))
                        else:
                            p_cmd.extend(["-c:a", "copy"])
                        p_cmd.extend(["-avoid_negative_ts", "make_zero", str(part_p)])
                        rc_p, _, err_p = ffmpeg_run(p_cmd)
                        if rc_p != 0 or not part_p.is_file() or part_p.stat().st_size == 0:
                            logger.warning("Range multi-cut part #%d failed (rc=%s): %s", idx, rc_p, (err_p or "")[-240:])
                            all_parts_ok = False
                            break
                        part_paths.append(part_p)

                    if all_parts_ok and part_paths:
                        concat_list = dest_p.parent / f"_rcut_concat_{run_id}.txt"
                        temp_range_files.append(concat_list)
                        c_lines = [
                            f"file '{pp.resolve().as_posix().replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'"
                            for pp in part_paths
                        ]
                        concat_list.write_text("\n".join(c_lines) + "\n", encoding="utf-8")

                        meta_file, cover_jpg, orig_thumb_fp = _prepare_meta_and_cover()
                        if cover_jpg is not None and orig_thumb_fp and str(cover_jpg) != orig_thumb_fp:
                            temp_cover_jpg = cover_jpg

                        cmd_c: List[str] = [
                            "-y", "-loglevel", "error", "-threads", threads_str,
                            "-f", "concat", "-safe", "0", "-i", str(concat_list),
                        ]
                        next_i = 1
                        meta_idx: Optional[int] = None
                        if meta_file is not None:
                            cmd_c.extend(["-i", str(meta_file)])
                            meta_idx = next_i
                            next_i += 1
                        cover_idx: Optional[int] = None
                        if cover_jpg is not None:
                            cmd_c.extend(["-i", str(cover_jpg)])
                            cover_idx = next_i
                            next_i += 1

                        cmd_c.extend(["-map", "0:v:0?", "-map", "0:a?"])
                        if cover_idx is not None:
                            cmd_c.extend(["-map", f"{cover_idx}:v:0"])
                        if meta_idx is not None:
                            cmd_c.extend(["-map_metadata", str(meta_idx), "-map_chapters", str(meta_idx)])
                        cmd_c.extend(["-c:v:0", "copy", "-c:a", "copy"])
                        if cover_idx is not None:
                            cmd_c.extend(["-c:v:1", "copy", "-disposition:v:1", "attached_pic"])
                        if dest_ext in (".mp4", ".m4a", ".mov") and (not want_thumb or cover_idx is not None):
                            cmd_c.extend(["-movflags", "+faststart"])
                        cmd_c.append(str(temp_filename))

                        self.to_screen(f'Merging and cutting formats into "{filename}"')
                        rc_c, _, err_c = ffmpeg_run(cmd_c)
                        if rc_c == 0 and Path(temp_filename).is_file() and Path(temp_filename).stat().st_size > 0:
                            os.replace(temp_filename, filename)
                            info["__audio_transcoded"] = True
                            dl_params.setdefault("range_cut_applied_files", set()).add(os.path.abspath(filename))
                            if meta_idx is not None:
                                info["__metadata_embedded"] = True
                            if cover_idx is not None:
                                info["__thumbnail_embedded"] = True
                                if orig_thumb_fp:
                                    info["__embedded_orig_thumb"] = orig_thumb_fp
                            _trim_subtitles_after_cut()
                            return files_to_merge, info
                        logger.warning("Range multi-cut concat failed (rc=%s): %s", rc_c, (err_c or "")[-240:])
                    raise ff_mod.FFmpegPostProcessorError("Не удалось склеить обрезанные сегменты медиафайла")

                # Single-interval range cut OR standard one-pass finalizer
                cmd: List[str] = ["-y", "-loglevel", "error", "-threads", threads_str]
                if any_range_sliced and len(kept_intervals) == 1:
                    s0, e0 = kept_intervals[0]
                    dur0 = max(0.05, float(e0) - float(s0))
                    for fp in effective_files:
                        cmd.extend(["-seek_timestamp", "1", "-ss", f"{s0:.3f}", "-t", f"{dur0:.3f}", "-i", str(fp)])
                else:
                    for fp in effective_files:
                        cmd.extend(["-i", str(fp)])

                meta_file, cover_jpg, orig_thumb_fp = _prepare_meta_and_cover()
                if cover_jpg is not None and orig_thumb_fp and str(cover_jpg) != orig_thumb_fp:
                    temp_cover_jpg = cover_jpg

                next_idx = len(effective_files)
                meta_idx = None
                if meta_file is not None:
                    cmd.extend(["-i", str(meta_file)])
                    meta_idx = next_idx
                    next_idx += 1

                cover_idx = None
                if cover_jpg is not None:
                    cmd.extend(["-i", str(cover_jpg)])
                    cover_idx = next_idx
                    next_idx += 1

                # Stream mapping
                _build_stream_maps(cmd)

                if cover_idx is not None:
                    cmd.extend(["-map", f"{cover_idx}:v:0"])
                if meta_idx is not None:
                    cmd.extend(["-map_metadata", str(meta_idx), "-map_chapters", str(meta_idx)])

                # Codec flags: always stream-copy video; copy or transcode audio as requested
                cmd.extend(["-c:v:0", "copy"])
                if cover_idx is not None:
                    cmd.extend(["-c:v:1", "copy", "-disposition:v:1", "attached_pic"])
                if effective_needs_transcode and extra_args:
                    cmd.extend(list(extra_args))
                else:
                    cmd.extend(["-c:a", "copy"])

                if any_range_sliced:
                    cmd.extend(["-avoid_negative_ts", "make_zero"])

                # Apply +faststart ONCE at the end if no further post-processing will mutate the file
                allow_faststart_now = (not defer_faststart) or any_range_sliced
                if dest_ext in (".mp4", ".m4a", ".mov") and allow_faststart_now and (not want_thumb or cover_idx is not None):
                    cmd.extend(["-movflags", "+faststart"])

                cmd.append(str(temp_filename))

                self.to_screen(f'Merging formats into "{filename}"')
                rc, _, err = ffmpeg_run(cmd)
                if rc == 0 and Path(temp_filename).is_file() and Path(temp_filename).stat().st_size > 0:
                    os.replace(temp_filename, filename)
                    info["__audio_transcoded"] = True
                    if any_range_sliced:
                        dl_params.setdefault("range_cut_applied_files", set()).add(os.path.abspath(filename))
                        _trim_subtitles_after_cut()
                    if meta_idx is not None:
                        info["__metadata_embedded"] = True
                    if cover_idx is not None:
                        info["__thumbnail_embedded"] = True
                        if orig_thumb_fp:
                            info["__embedded_orig_thumb"] = orig_thumb_fp
                    return files_to_merge, info
                logger.debug("One-pass FFmpeg finalize fallback (rc=%s): %s", rc, (err or "")[-240:])
                if any_range_sliced:
                    raise ff_mod.FFmpegPostProcessorError(f"Range merge/cut failed (rc={rc}): {(err or '')[-240:]}")
            except ff_mod.FFmpegPostProcessorError:
                raise
            except Exception as one_err:
                from downloader.models import DownloadCancelledError
                if isinstance(one_err, DownloadCancelledError):
                    raise
                if any_range_sliced:
                    raise ff_mod.FFmpegPostProcessorError(f"Range merge/cut failed: {one_err}") from one_err
                logger.debug("One-pass FFmpeg finalize exception fallback: %s", one_err)
            finally:
                for p_clean in (meta_file, temp_cover_jpg, temp_fast_mp3, *temp_range_files):
                    if p_clean is not None:
                        try:
                            if p_clean.is_file():
                                p_clean.unlink()
                        except Exception:
                            pass
                try:
                    if Path(temp_filename).is_file():
                        Path(temp_filename).unlink()
                except Exception:
                    pass

        if not needs_audio_transcode:
            try:
                if in_process_merge_formats(files_to_merge, filename):
                    info["__audio_transcoded"] = True
                    return files_to_merge, info
            except Exception:
                pass

        temp_filename = prepend_extension(filename, "temp")
        args = ["-c", "copy"]
        audio_streams = 0
        for i, fmt in enumerate(info["requested_formats"]):
            if fmt.get("acodec") != "none":
                args.extend(["-map", f"{i}:a:0"])
                aac_fixup = (
                    not needs_audio_transcode
                    and str(fmt.get("protocol") or "").startswith("m3u8")
                    and self.get_audio_codec(fmt["filepath"]) == "aac"
                )
                if aac_fixup:
                    args.extend([f"-bsf:a:{audio_streams}", "aac_adtstoasc"])
                audio_streams += 1
            if fmt.get("vcodec") != "none":
                args.extend(["-map", f"{i}:v:0"])
        self.to_screen(f'Merging formats into "{filename}"')
        self.run_ffmpeg_multiple_files(info["__files_to_merge"], temp_filename, args)
        os.rename(temp_filename, filename)
        if needs_audio_transcode:
            info["__audio_transcoded"] = True
        return info["__files_to_merge"], info

    _pp_run_wrapper = ff_mod.PostProcessor.__class__.run_wrapper

    FFmpegMergerPP.run = _pp_run_wrapper(ff_mod.PostProcessor._restrict_to(images=False)(_merger_run))

    # 5. FFmpegVideoConvertorPP / FFmpegVideoRemuxerPP: transcode progressive MP4 audio if needed
    FFmpegVideoConvertorPP = ff_mod.FFmpegVideoConvertorPP
    _orig_vc_run = FFmpegVideoConvertorPP.run

    def _vc_run(self, info):
        filename, source_ext = info["filepath"], info["ext"].lower()
        target_ext, _skip_msg = ff_mod.resolve_mapping(source_ext, self.mapping)
        dl_params = getattr(self._downloader, "params", {}) or {}
        sliced_files = dl_params.get("range_sliced_files") or set()
        cut_applied = dl_params.get("range_cut_applied_files") or set()
        kept_intervals = dl_params.get("range_kept_intervals") or []
        abs_fp = os.path.abspath(str(filename))
        if kept_intervals and abs_fp in sliced_files and abs_fp not in cut_applied:
            # Cut single range-sliced stream on its original timeline before any container remux resets PTS
            from downloader.media_cutter import cut_and_trim_media_file
            s0 = kept_intervals[0][0]
            e0 = kept_intervals[-1][1]
            cuts = [
                (kept_intervals[i][1], kept_intervals[i + 1][0])
                for i in range(len(kept_intervals) - 1)
                if kept_intervals[i + 1][0] > kept_intervals[i][1]
            ]
            cut_and_trim_media_file(
                input_path=Path(filename),
                trim_start=s0,
                trim_end=e0,
                cut_segments=cuts or None,
                duration=float(info.get("duration") or 0) or None,
                cancel_event=dl_params.get("cancel_event"),
                seek_timestamp=True,
            )
            dl_params.setdefault("range_cut_applied_files", set()).add(abs_fp)
        if _skip_msg and not info.get("__audio_transcoded"):
            extra_args = self._configuration_args(self.basename or "ffmpeg", ["_o1", "_o", ""])
            target_acodec = _extract_target_audio_codec(extra_args)
            if target_acodec and target_acodec != "copy":
                current_acodec = self.get_audio_codec(filename)
                if current_acodec != target_acodec:
                    temp_path = prepend_extension(filename, "temp")
                    self.to_screen(f'Transcoding audio track in "{filename}" to {target_acodec}')
                    self.run_ffmpeg(filename, temp_path, self._options(target_ext or source_ext))
                    os.replace(temp_path, filename)
                    info["__audio_transcoded"] = True
                    return [], info
        return _orig_vc_run(self, info)

    FFmpegVideoConvertorPP.run = _pp_run_wrapper(ff_mod.PostProcessor._restrict_to(images=False)(_vc_run))

    # 6. FFmpegExtractAudioPP: fast in-process _ffmpeg.pyd extraction (with range-sliced cut support)
    FFmpegExtractAudioPP = ff_mod.FFmpegExtractAudioPP
    _orig_ea_run = FFmpegExtractAudioPP.run

    def _ea_run(self, information):
        target_format, _skip_msg = ff_mod.resolve_mapping(information["ext"], self.mapping)
        if target_format == "best" and information["ext"] in self.COMMON_AUDIO_EXTS:
            target_format = None

        dl_params = getattr(self._downloader, "params", {}) or {}
        sliced_files = dl_params.get("range_sliced_files") or set()
        kept_intervals = dl_params.get("range_kept_intervals") or []
        src_fp = information.get("filepath")
        if kept_intervals and src_fp and os.path.abspath(str(src_fp)) in sliced_files:
            from downloader.media_cutter import cut_range_sliced_audio
            from downloader.range_downloader import adjust_chapters_for_intervals

            eff_target = (target_format or str(information.get("ext") or "opus")).lower().strip(".")
            if eff_target == "best":
                eff_target = "mp3"
            src_p = Path(src_fp)
            dest_p = src_p.with_suffix("." + eff_target)
            src_codec = in_process_get_audio_codec(src_p)
            if not src_codec:
                raw_ac = str(information.get("acodec") or "").lower()
                if "opus" in raw_ac:
                    src_codec = "opus"
                elif "mp4a" in raw_ac or "aac" in raw_ac:
                    src_codec = "aac"
                elif "mp3" in raw_ac:
                    src_codec = "mp3"
                elif "vorbis" in raw_ac:
                    src_codec = "vorbis"
                elif "flac" in raw_ac:
                    src_codec = "flac"

            ok = cut_range_sliced_audio(
                src_path=src_p,
                dest_path=dest_p,
                target_fmt=eff_target,
                kept_intervals=kept_intervals,
                src_codec=src_codec,
                preferred_quality=self._preferredquality,
                mp3_preset=dl_params.get("mp3_preset"),
                cancel_event=dl_params.get("cancel_event"),
            )
            if ok and dest_p.is_file() and dest_p.stat().st_size > 0:
                information["filepath"] = str(dest_p)
                information["ext"] = eff_target
                information["chapters"] = adjust_chapters_for_intervals(information.get("chapters"), kept_intervals)
                dl_params.setdefault("range_cut_applied_files", set()).add(os.path.abspath(str(dest_p)))
                to_del = [str(src_p)] if os.path.abspath(str(dest_p)) != os.path.abspath(str(src_p)) else []
                return to_del, information
            raise ff_mod.FFmpegPostProcessorError(f"Не удалось вырезать и сконвертировать аудио в {eff_target}")

        if target_format:
            mp3_preset = dl_params.get("mp3_preset")
            cancel_ev = dl_params.get("cancel_event")
            tracker = dl_params.get("progress_tracker")

            def _sub_prog(frac: float, desc: str) -> None:
                if tracker is not None and hasattr(tracker, "emit_processing_subprogress"):
                    tracker.emit_processing_subprogress(frac, desc)

            try:
                res = in_process_extract_audio(
                    information,
                    target_format,
                    self._preferredquality,
                    mp3_preset=mp3_preset,
                    progress_cb=_sub_prog if tracker is not None else None,
                    cancel_event=cancel_ev,
                )
                if res is not None:
                    return res
            except Exception as exc:
                from downloader.models import DownloadCancelledError
                if isinstance(exc, DownloadCancelledError):
                    raise
        return _orig_ea_run(self, information)

    FFmpegExtractAudioPP.run = _pp_run_wrapper(ff_mod.PostProcessor._restrict_to(images=False)(_ea_run))

    # 6b. FFmpegFixupM4aPP: skip intermediate de-fragmentation on range-sliced m4a so timestamps stay intact
    FFmpegFixupM4aPP = ff_mod.FFmpegFixupM4aPP
    _orig_fixup_m4a_run = FFmpegFixupM4aPP.run

    def _fixup_m4a_run(self, info):
        dl_params = getattr(self._downloader, "params", {}) or {}
        sliced_files = dl_params.get("range_sliced_files") or ()
        fp = info.get("filepath")
        if fp and os.path.abspath(str(fp)) in sliced_files and dl_params.get("range_kept_intervals"):
            return [], info
        return _orig_fixup_m4a_run(self, info)

    FFmpegFixupM4aPP.run = _pp_run_wrapper(ff_mod.PostProcessor._restrict_to(images=False)(_fixup_m4a_run))

    # 7. FFmpegMetadataPP: skip if already muxed in one-pass; else fast mutagen tagging
    FFmpegMetadataPP = ff_mod.FFmpegMetadataPP
    _orig_meta_run = FFmpegMetadataPP.run

    def _meta_run(self, info):
        if info.get("__metadata_embedded"):
            return [], info
        try:
            self._fixup_chapters(info)
        except Exception:
            pass
        if not (self._add_chapters and info.get("chapters")):
            try:
                if in_process_embed_metadata(info["filepath"], info):
                    return [], info
            except Exception:
                pass
        return _orig_meta_run(self, info)

    FFmpegMetadataPP.run = _pp_run_wrapper(ff_mod.PostProcessor._restrict_to(images=False)(_meta_run))

    # 8. EmbedThumbnailPP: skip if already muxed in one-pass; else fast PIL WebP->JPEG + mutagen
    EmbedThumbnailPP = eth_mod.EmbedThumbnailPP
    _orig_eth_run = EmbedThumbnailPP.run

    def _eth_run(self, info):
        if info.get("__thumbnail_embedded"):
            to_del = []
            orig_t = info.get("__embedded_orig_thumb")
            if orig_t and not self._already_have_thumbnail and os.path.exists(orig_t):
                to_del.append(orig_t)
            return to_del, info

        filename = info.get("filepath")
        if filename and info.get("thumbnails"):
            idx = next((-i for i, t in enumerate(info["thumbnails"][::-1], 1) if t.get("filepath")), None)
            if idx is not None:
                thumb_fp = info["thumbnails"][idx]["filepath"]
                if os.path.exists(thumb_fp):
                    orig_thumb = thumb_fp
                    thumb_ext = os.path.splitext(thumb_fp)[1][1:].lower()
                    if info["ext"] not in ("mkv", "mka") and thumb_ext not in ("jpg", "jpeg", "png"):
                        # Fast in-process PIL conversion (~10 ms) instead of spawning FFmpeg for PNG
                        jpg_p = _convert_thumb_to_jpeg_in_process(Path(thumb_fp))
                        if jpg_p is not None:
                            thumb_fp = str(jpg_p)
                        else:
                            convertor = ff_mod.FFmpegThumbnailsConvertorPP(self._downloader)
                            convertor.fixup_webp(info, idx)
                            orig_thumb = thumb_fp = info["thumbnails"][idx]["filepath"]
                            thumb_fp = convertor.convert_thumbnail(thumb_fp, "png")
                    try:
                        if in_process_embed_thumbnail(filename, thumb_fp):
                            to_del = []
                            if not self._already_have_thumbnail:
                                to_del.append(thumb_fp)
                                if orig_thumb != thumb_fp:
                                    to_del.append(orig_thumb)
                            elif orig_thumb != thumb_fp:
                                to_del.append(thumb_fp)
                            return to_del, info
                    except Exception:
                        pass
        return _orig_eth_run(self, info)

    EmbedThumbnailPP.run = _pp_run_wrapper(ff_mod.PostProcessor._restrict_to(images=False)(_eth_run))
    FFmpegPostProcessor._embedded_hooks_installed = True


def _install_range_downloader_hook() -> None:
    """Hooks HttpFD.real_download to fetch only needed DASH segments (fMP4 sidx / WebM Cues) when trimming."""
    from yt_dlp.downloader.http import HttpFD

    if getattr(HttpFD, "_range_section_hook_installed", False):
        return

    _orig_real_download = HttpFD.real_download

    def _range_real_download(self, filename, info_dict):
        params = getattr(self, "params", None) or {}
        kept_intervals = params.get("range_kept_intervals")
        if kept_intervals:
            from downloader.range_downloader import download_ranged_media_stream

            if download_ranged_media_stream(self, filename, info_dict, kept_intervals):
                params.setdefault("range_sliced_files", set()).add(os.path.abspath(str(filename)))
                return True
        return _orig_real_download(self, filename, info_dict)

    HttpFD.real_download = _range_real_download
    HttpFD._range_section_hook_installed = True


def install_ytdlp_runtime_hooks() -> bool:
    """Installs all embedded runtime hooks onto the currently imported yt_dlp module.
    Idempotent and safe to call multiple times."""
    global _HOOKS_INSTALLED_FOR_ID
    with _HOOKS_LOCK:
        import yt_dlp
        mod_id = id(yt_dlp)
        if _HOOKS_INSTALLED_FOR_ID == mod_id:
            return True
        _publish_compat_submodules()
        _install_quickjs_hooks()
        _install_ffmpeg_and_media_hooks()
        _install_range_downloader_hook()
        _HOOKS_INSTALLED_FOR_ID = mod_id
        return True
