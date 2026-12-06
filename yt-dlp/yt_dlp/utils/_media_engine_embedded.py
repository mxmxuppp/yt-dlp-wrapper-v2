# -*- coding: utf-8 -*-
"""
patch_assets/_media_engine_embedded.py
Встроенный in-process медиа-рантайм для yt-dlp (Zero-Subprocess):
1. Определение аудиокодеков через mutagen/заголовки (замена ffprobe.exe).
2. Запись тегов, метаданных и глав in-process (замена FFmpegMetadataPP).
3. Вшивание обложек в MP3, MP4, FLAC, Opus (замена EmbedThumbnailPP).
4. Ремуксинг видео + аудио DASH потоков in-process (замена FFmpegMergerPP).
5. Извлечение и транскодирование аудио in-process (замена FFmpegExtractAudioPP).
"""

from __future__ import annotations

import os
import shutil
import logging
from pathlib import Path
from typing import Optional, Dict, Any, List, Tuple

logger = logging.getLogger("media_engine_embedded")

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


def in_process_get_audio_codec(path: str | Path) -> Optional[str]:
    """
    Быстрое определение аудиокодека без вызова ffprobe.exe (0 мс).
    """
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
        if _is_mp4_video(p) and not _is_mp4_audio(p):
            return None
        try:
            # Inspect MP4 moov/sample entry atoms accurately (MP4 can hold Opus, MP3, FLAC, AC3, AAC)
            size = p.stat().st_size
            with open(p, "rb") as fp:
                chunks = fp.read(65536)
                if size > 65536:
                    fp.seek(max(0, size - 65536))
                    chunks += fp.read(65536)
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
            if b"mp4a" in chunks:
                # mp4a with esds objectTypeIndication 0x6B (MPEG-1 Audio / MP3) vs 0x40 (AAC)
                idx = chunks.find(b"esds")
                if idx != -1:
                    esds_slice = chunks[idx:idx + 64]
                    if b"\x04" in esds_slice and (b"\x6b\x15" in esds_slice or b"\x69\x15" in esds_slice):
                        return "mp3"
                return "aac"
        except Exception:
            pass
        if _is_mp4_audio(p):
            return "aac"

    # Быстрый сигнатурный анализ первых байт файла для WebM, MKV, MP4, ADTS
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
            t = type(f).__name__
            mapping = {
                "MP3": "mp3",
                "MP4": "aac",
                "OggOpus": "opus",
                "FLAC": "flac",
                "WAVE": "pcm_s16le",
                "OggVorbis": "vorbis",
            }
            return mapping.get(t)
    except Exception:
        pass

    return None


def in_process_embed_metadata(filepath: str | Path, info: Dict[str, Any]) -> bool:
    """
    Запись метаданных in-process.
    """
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

        elif ext in (".mp4", ".m4a"):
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

        elif ext == ".flac":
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

        elif ext in (".opus", ".ogg"):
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
    """
    Вшивание обложки in-process без использования внешнего FFmpeg.
    """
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

    # MIME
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
            tags["APIC"] = APIC(
                encoding=3,
                mime=mime,
                type=3,
                desc="Cover",
                data=cover_data,
            )
            tags.save(str(p), v2_version=3)
            return True

        elif ext in (".mp4", ".m4a"):
            audio = MP4(str(p))
            fmt = MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG
            audio["covr"] = [MP4Cover(cover_data, imageformat=fmt)]
            audio.save()
            return True

        elif ext == ".flac":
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

        elif ext == ".opus":
            import base64
            audio = OggOpus(str(p))
            pic = Picture()
            pic.data = cover_data
            pic.type = 3
            pic.mime = mime
            pic.desc = "Cover"
            b64_data = base64.b64encode(pic.write()).decode("ascii")
            audio["metadata_block_picture"] = [b64_data]
            audio.save()
            return True

    except Exception:
        pass

    return False


def _is_mp4_audio(p: Path) -> bool:
    try:
        with open(p, "rb") as f:
            header = f.read(65536)
            return b"smhd" in header
    except Exception:
        return False


def _is_mp4_video(p: Path) -> bool:
    try:
        with open(p, "rb") as f:
            header = f.read(65536)
            return b"vmhd" in header
    except Exception:
        return False


def in_process_merge_formats(files_to_merge: List[str], destination_path: str) -> bool:
    """
    In-process склейка потоков DASH (видео + аудио) без вызова внешнего процесса ffmpeg.exe:
    1. Для чистого MP4+M4A — быстрый прямой ремуксер ISO BMFF (mp4_muxer).
    2. Для WebM, MKV, VP9, Opus и других форматов — in-process _ffmpeg.run().
    """
    if len(files_to_merge) != 2:
        return False

    f1, f2 = Path(files_to_merge[0]), Path(files_to_merge[1])
    ext1, ext2 = f1.suffix.lower(), f2.suffix.lower()

    # 1. Попытка через чистый Python mp4_muxer (для простых MP4+M4A)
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

    if video_file is not None and audio_file is not None:
        try:
            from downloader.mp4_muxer import remux_mp4
            if remux_mp4(video_file, audio_file, destination_path):
                return True
        except Exception as e:
            logger.debug("mp4_muxer fallback: %s", e)

    # 2. In-process ремуксинг через ffmpeg (в изолированном воркере)
    try:
        try:
            from downloader.ffmpeg_worker import run_ffmpeg_isolated
            ffmpeg_run = run_ffmpeg_isolated
        except ImportError:
            try:
                from downloader import _ffmpeg
                ffmpeg_run = _ffmpeg.run
            except ImportError:
                import _ffmpeg
                ffmpeg_run = _ffmpeg.run

        dest_p = Path(destination_path)
        dest_ext = dest_p.suffix.lower()

        # Определяем аудиокодек для корректного применения фильтров потока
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
        if dest_ext in (".mp4", ".m4a"):
            cmd += ["-movflags", "+faststart"]
            # Битстрим-фильтр aac_adtstoasc допустим ТОЛЬКО для потоков AAC!
            # Применение к Opus/Vorbis/MP3 вызывает ошибку FFmpeg (rc=-22).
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


def in_process_extract_audio(information: Dict[str, Any], mapping: str, preferred_quality: Any) -> Optional[Tuple[List[str], Dict[str, Any]]]:
    """
    In-process извлечение/транскодирование аудио для FFmpegExtractAudioPP через _ffmpeg.run().
    Возвращает (files_to_delete, information) в случае успеха, либо None для fallback.
    """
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
        return [], information

    target_ext = "." + target_fmt
    dest_path = p.with_suffix(target_ext)

    # In-process транскодирование через ffmpeg (в изолированном воркере)
    try:
        try:
            from downloader.ffmpeg_worker import run_ffmpeg_isolated
            ffmpeg_run = run_ffmpeg_isolated
        except ImportError:
            try:
                from downloader import _ffmpeg
                ffmpeg_run = _ffmpeg.run
            except ImportError:
                import _ffmpeg
                ffmpeg_run = _ffmpeg.run

        cmd = ["-y", "-i", str(p), "-vn"]
        if target_fmt == "mp3":
            cmd += ["-acodec", "libmp3lame", "-q:a", "0"]
        elif target_fmt in ("m4a", "aac"):
            cmd += ["-acodec", "aac", "-b:a", "192k", "-bsf:a", "aac_adtstoasc"]
        elif target_fmt == "opus":
            cmd += ["-acodec", "libopus", "-b:a", "160k"]
        elif target_fmt == "flac":
            cmd += ["-acodec", "flac"]
        elif target_fmt == "wav":
            cmd += ["-acodec", "pcm_s16le"]
        else:
            cmd += ["-c:a", "copy"]
        cmd.append(str(dest_path))

        rc, _, err = ffmpeg_run(cmd)
        if rc == 0 and dest_path.is_file() and dest_path.stat().st_size > 0:
            information["filepath"] = str(dest_path)
            information["ext"] = target_fmt
            return [str(p)], information
        logger.warning("in_process_extract_audio via ffmpeg rc=%s: %s", rc, err)
    except Exception as e:
        logger.warning("in_process_extract_audio via ffmpeg не удался: %s", e)

    return None
