# -*- coding: utf-8 -*-
"""
downloader/media_cutter.py
Exact local media trimming and SponsorBlock multi-segment cutting powered by our
embedded isolated _ffmpeg.pyd worker (zero external ffmpeg.exe dependency).
"""

from __future__ import annotations

import logging
import os
import threading
import uuid
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from downloader.ffmpeg_worker import run_ffmpeg_isolated
from downloader.models import DownloadCancelledError

logger = logging.getLogger("downloader.media_cutter")

MIN_KEPT_SEGMENT_SEC: float = 0.15
TRIM_EDGE_EPSILON_SEC: float = 0.25


def _merge_intervals(intervals: Sequence[Tuple[float, float]]) -> List[Tuple[float, float]]:
    cleaned: List[Tuple[float, float]] = []
    for raw_s, raw_e in intervals:
        try:
            s = float(raw_s)
            e = float(raw_e)
        except (TypeError, ValueError):
            continue
        if not (s == s and e == e):
            continue
        if e <= s:
            continue
        cleaned.append((s, e))
    if not cleaned:
        return []
    cleaned.sort(key=lambda pair: (pair[0], pair[1]))
    merged: List[Tuple[float, float]] = [cleaned[0]]
    for s, e in cleaned[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e + 0.05:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))
    return merged


def has_effective_trim_or_cut(
    duration: Optional[float],
    trim_start: Optional[float] = None,
    trim_end: Optional[float] = None,
    cut_segments: Optional[Sequence[Tuple[float, float]]] = None,
) -> bool:
    """Returns True when either [trim_start, trim_end] narrows the media or cut_segments intersect it."""
    dur = float(duration) if (duration is not None and duration > 0) else None
    s = max(0.0, float(trim_start)) if trim_start is not None else 0.0
    e = float(trim_end) if trim_end is not None else dur

    if s > TRIM_EDGE_EPSILON_SEC:
        return True
    if e is not None and dur is not None and (dur - e) > TRIM_EDGE_EPSILON_SEC:
        return True
    if cut_segments:
        for cs, ce in _merge_intervals(cut_segments):
            eff_s = max(s, cs)
            eff_e = min(e, ce) if e is not None else ce
            if (eff_e - eff_s) >= MIN_KEPT_SEGMENT_SEC:
                return True
    return False


def compute_kept_intervals(
    duration: Optional[float],
    trim_start: Optional[float] = None,
    trim_end: Optional[float] = None,
    cut_segments: Optional[Sequence[Tuple[float, float]]] = None,
) -> List[Tuple[float, float]]:
    """
    Computes the ordered list of kept (start_sec, end_sec) intervals inside [trim_start, trim_end]
    after subtracting any overlapping cut_segments (e.g. SponsorBlock skips).
    Raises ValueError if the resulting range is empty or invalid.
    """
    dur = float(duration) if (duration is not None and duration > 0) else None
    start = max(0.0, float(trim_start)) if trim_start is not None else 0.0
    if trim_end is not None:
        end = float(trim_end)
        if dur is not None:
            end = min(end, dur)
    elif dur is not None:
        end = dur
    else:
        raise ValueError("Неизвестна длительность медиа для обрезки")

    if end <= start or (end - start) < MIN_KEPT_SEGMENT_SEC:
        raise ValueError("Некорректный отрезок: время окончания должно быть больше начала")

    cuts = _merge_intervals(cut_segments or [])
    if not cuts:
        return [(round(start, 3), round(end, 3))]

    kept: List[Tuple[float, float]] = []
    cursor = start
    for cs, ce in cuts:
        if ce <= start or cs >= end:
            continue
        clamped_s = max(start, cs)
        clamped_e = min(end, ce)
        if (clamped_s - cursor) >= MIN_KEPT_SEGMENT_SEC:
            kept.append((round(cursor, 3), round(clamped_s, 3)))
        if clamped_e > cursor:
            cursor = clamped_e

    if (end - cursor) >= MIN_KEPT_SEGMENT_SEC:
        kept.append((round(cursor, 3), round(end, 3)))

    if not kept:
        raise ValueError("Выбранные вырезки SponsorBlock полностью покрывают весь отрезок")

    return kept


def _audio_reencode_args_for_ext(
    ext: str,
    preferred_quality: Optional[object] = None,
    mp3_preset: Optional[str] = None,
) -> Optional[List[str]]:
    e = ext.lower().lstrip(".")
    if e == "mp3":
        raw_q = str(preferred_quality or "").strip()
        if raw_q.isdigit() and int(raw_q) > 10:
            return ["-c:a", "libmp3lame", "-b:a", f"{raw_q}k"]
        if mp3_preset:
            try:
                from core.config import get_mp3_lame_args
                return list(get_mp3_lame_args(mp3_preset))
            except Exception:
                pass
        return ["-c:a", "libmp3lame", "-q:a", "0"]
    if e == "opus":
        return ["-c:a", "libopus", "-b:a", "160k"]
    if e in ("m4a", "aac"):
        raw_q = str(preferred_quality or "").strip()
        br = f"{raw_q}k" if (raw_q.isdigit() and int(raw_q) >= 32) else "256k"
        return ["-c:a", "aac", "-b:a", br]
    if e == "flac":
        return ["-c:a", "flac", "-compression_level", "2"]
    if e == "wav":
        return ["-c:a", "pcm_s16le"]
    if e == "ogg":
        return ["-c:a", "libvorbis", "-b:a", "192k"]
    return None


def _build_seek_args(start: float, end: float, seek_timestamp: bool) -> List[str]:
    if seek_timestamp:
        dur = max(0.05, float(end) - float(start))
        return ["-seek_timestamp", "1", "-ss", f"{start:.3f}", "-t", f"{dur:.3f}"]
    return ["-ss", f"{start:.3f}", "-to", f"{end:.3f}"]


def _run_slice_command(
    src: Path,
    dst: Path,
    start: float,
    end: float,
    ext: str,
    for_concat: bool = False,
    seek_timestamp: bool = False,
) -> bool:
    """Extracts a single [start, end] slice using stream-copy first, falling back to audio re-encode if needed."""
    is_mp4_like = ext in (".mp4", ".m4a", ".mov")
    seek_args = _build_seek_args(start, end, seek_timestamp)
    # For concat parts (or MP4 with attached_pic/data chapter tracks), map only primary A/V streams
    # so FFmpeg's concat demuxer never chokes on 0-packet data streams or single-frame cover pics.
    if for_concat or is_mp4_like:
        cmd = [
            "-y", "-loglevel", "error",
            *seek_args,
            "-i", str(src),
            "-map", "0:v:0?",
            "-map", "0:a?",
            "-dn",
            "-ignore_unknown",
            "-map_metadata", "0",
            "-c", "copy",
            "-avoid_negative_ts", "make_zero",
        ]
    else:
        cmd = [
            "-y", "-loglevel", "error",
            *seek_args,
            "-i", str(src),
            "-map", "0",
            "-map_metadata", "0",
            "-c", "copy",
            "-avoid_negative_ts", "make_zero",
        ]
    if is_mp4_like and not for_concat:
        cmd += ["-movflags", "+faststart"]
    cmd.append(str(dst))

    rc, _, err = run_ffmpeg_isolated(cmd)
    if rc == 0 and dst.is_file() and dst.stat().st_size > 0:
        return True

    # Fallback without attached pic / subtitle map if an extra stream prevented copy muxing
    cmd_no_cover = [
        "-y", "-loglevel", "error",
        *seek_args,
        "-i", str(src),
        "-map", "0:v:0?",
        "-map", "0:a?",
        "-dn",
        "-ignore_unknown",
        "-map_metadata", "0",
        "-c", "copy",
        "-avoid_negative_ts", "make_zero",
    ]
    if is_mp4_like and not for_concat:
        cmd_no_cover += ["-movflags", "+faststart"]
    cmd_no_cover.append(str(dst))

    rc2, _, err2 = run_ffmpeg_isolated(cmd_no_cover)
    if rc2 == 0 and dst.is_file() and dst.stat().st_size > 0:
        return True

    # Final fallback for pure audio containers where stream-copy at exact timestamps failed
    reenc = _audio_reencode_args_for_ext(ext)
    if reenc is not None:
        cmd_re = [
            "-y",
            *seek_args,
            "-i", str(src),
            "-vn",
            "-map_metadata", "0",
            *reenc,
            "-avoid_negative_ts", "make_zero",
        ]
        if ext == ".m4a":
            cmd_re += ["-movflags", "+faststart"]
        cmd_re.append(str(dst))
        rc3, _, err3 = run_ffmpeg_isolated(cmd_re)
        if rc3 == 0 and dst.is_file() and dst.stat().st_size > 0:
            return True
        logger.warning("Audio trim re-encode failed (rc=%s): %s", rc3, (err3 or "")[-240:])

    logger.warning("FFmpeg slice [%.2f..%.2f] failed (rc=%s/%s): %s", start, end, rc, rc2, (err2 or err or "")[-240:])
    return False


def cut_range_sliced_audio(
    src_path: Path,
    dest_path: Path,
    target_fmt: str,
    kept_intervals: Sequence[Tuple[float, float]],
    src_codec: Optional[str] = None,
    preferred_quality: Optional[object] = None,
    mp3_preset: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
) -> bool:
    """
    Cuts and converts (or stream-copies) a range-sliced audio file over `kept_intervals`
    using `-seek_timestamp 1` so only the requested seconds are decoded/transcoded.
    """
    if cancel_event and cancel_event.is_set():
        raise DownloadCancelledError("Загрузка отменена")

    src = Path(src_path)
    dst = Path(dest_path)
    if not src.is_file() or src.stat().st_size == 0 or not kept_intervals:
        return False

    fmt = target_fmt.lower().strip(".")
    ext = f".{fmt}"
    reenc = _audio_reencode_args_for_ext(fmt, preferred_quality=preferred_quality, mp3_preset=mp3_preset)
    can_copy = (
        (fmt == "opus" and src_codec == "opus")
        or (fmt in ("m4a", "aac") and src_codec == "aac")
        or (fmt == "mp3" and src_codec == "mp3")
        or (fmt == "ogg" and src_codec == "vorbis")
        or (fmt == "flac" and src_codec == "flac")
    )

    cores = os.cpu_count() or 2
    threads = str(max(1, min(cores, int(cores * 0.75))))
    work_dir = dst.parent
    run_id = uuid.uuid4().hex[:8]
    temp_files: List[Path] = []
    out_tmp = work_dir / f"_raud_out_{run_id}{ext}"
    temp_files.append(out_tmp)

    def _slice_one(s: float, e: float, out_p: Path, for_concat: bool = False) -> bool:
        dur = max(0.05, float(e) - float(s))
        seek = ["-seek_timestamp", "1", "-ss", f"{s:.3f}", "-t", f"{dur:.3f}"]
        if can_copy:
            cmd = [
                "-y", "-loglevel", "error", "-threads", threads,
                *seek, "-i", str(src), "-vn", "-c:a", "copy", "-avoid_negative_ts", "make_zero",
            ]
            if fmt == "m4a" and not for_concat:
                cmd += ["-movflags", "+faststart"]
            cmd.append(str(out_p))
            rc, _, _ = run_ffmpeg_isolated(cmd)
            if rc == 0 and out_p.is_file() and out_p.stat().st_size > 0:
                return True
        if reenc is not None:
            cmd_re = [
                "-y", "-loglevel", "error", "-threads", threads,
                *seek, "-i", str(src), "-vn", *reenc, "-avoid_negative_ts", "make_zero",
            ]
            if fmt == "m4a" and not for_concat:
                cmd_re += ["-movflags", "+faststart"]
            cmd_re.append(str(out_p))
            rc2, _, err2 = run_ffmpeg_isolated(cmd_re)
            if rc2 == 0 and out_p.is_file() and out_p.stat().st_size > 0:
                return True
            logger.warning("Range audio extract [%.2f..%.2f] failed (rc=%s): %s", s, e, rc2, (err2 or "")[-240:])
        return False

    try:
        if len(kept_intervals) == 1:
            s, e = kept_intervals[0]
            if not _slice_one(s, e, out_tmp, for_concat=False):
                return False
        else:
            part_paths: List[Path] = []
            for idx, (s, e) in enumerate(kept_intervals):
                if cancel_event and cancel_event.is_set():
                    raise DownloadCancelledError("Загрузка отменена")
                part_p = work_dir / f"_raud_part_{run_id}_{idx:03d}{ext}"
                temp_files.append(part_p)
                if not _slice_one(s, e, part_p, for_concat=True):
                    return False
                part_paths.append(part_p)

            concat_list = work_dir / f"_raud_concat_{run_id}.txt"
            temp_files.append(concat_list)
            lines = [f"file '{pp.resolve().as_posix().replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'" for pp in part_paths]
            concat_list.write_text("\n".join(lines) + "\n", encoding="utf-8")

            cmd_concat = [
                "-y", "-loglevel", "error", "-threads", threads,
                "-f", "concat", "-safe", "0", "-i", str(concat_list),
                "-vn", "-c:a", "copy",
            ]
            if fmt == "m4a":
                cmd_concat += ["-movflags", "+faststart"]
            cmd_concat.append(str(out_tmp))
            rc, _, _ = run_ffmpeg_isolated(cmd_concat)
            if rc != 0 or not out_tmp.is_file() or out_tmp.stat().st_size == 0:
                if reenc is None:
                    return False
                cmd_re = [
                    "-y", "-loglevel", "error", "-threads", threads,
                    "-f", "concat", "-safe", "0", "-i", str(concat_list),
                    "-vn", *reenc,
                ]
                if fmt == "m4a":
                    cmd_re += ["-movflags", "+faststart"]
                cmd_re.append(str(out_tmp))
                rc, _, err = run_ffmpeg_isolated(cmd_re)
                if rc != 0 or not out_tmp.is_file() or out_tmp.stat().st_size == 0:
                    logger.warning("Range audio concat failed (rc=%s): %s", rc, (err or "")[-240:])
                    return False

        os.replace(out_tmp, dst)
        return True
    finally:
        for tf in temp_files:
            try:
                if tf.exists():
                    tf.unlink()
            except Exception:
                pass


def cut_and_trim_media_file(
    input_path: Path,
    trim_start: Optional[float] = None,
    trim_end: Optional[float] = None,
    cut_segments: Optional[Sequence[Tuple[float, float]]] = None,
    duration: Optional[float] = None,
    staging_dir: Optional[Path] = None,
    cancel_event: Optional[threading.Event] = None,
    seek_timestamp: bool = False,
) -> Path:
    """
    Trims `input_path` to [trim_start, trim_end] and removes any `cut_segments` (SponsorBlock).
    Replaces `input_path` atomically on success and returns `input_path`.
    """
    if cancel_event and cancel_event.is_set():
        raise DownloadCancelledError("Загрузка отменена")

    src = Path(input_path)
    if not src.is_file() or src.stat().st_size == 0:
        raise FileNotFoundError(f"Файл для обрезки не найден: {src}")

    if not has_effective_trim_or_cut(duration, trim_start, trim_end, cut_segments):
        return src

    kept = compute_kept_intervals(duration, trim_start, trim_end, cut_segments)
    work_dir = Path(staging_dir) if staging_dir is not None else src.parent
    ext = src.suffix.lower()
    run_id = uuid.uuid4().hex[:8]
    temp_files: List[Path] = []
    out_tmp = work_dir / f"_trim_out_{run_id}{ext}"
    temp_files.append(out_tmp)

    try:
        if len(kept) == 1:
            s, e = kept[0]
            if not _run_slice_command(src, out_tmp, s, e, ext, seek_timestamp=seek_timestamp):
                raise RuntimeError(f"Не удалось обрезать медиафайл до отрезка {s:.1f}–{e:.1f}с")
        else:
            part_paths: List[Path] = []
            for idx, (s, e) in enumerate(kept):
                if cancel_event and cancel_event.is_set():
                    raise DownloadCancelledError("Загрузка отменена")
                part_p = work_dir / f"_trim_part_{run_id}_{idx:03d}{ext}"
                temp_files.append(part_p)
                if not _run_slice_command(src, part_p, s, e, ext, for_concat=True, seek_timestamp=seek_timestamp):
                    raise RuntimeError(f"Не удалось вырезать сегмент #{idx + 1} ({s:.1f}–{e:.1f}с)")
                part_paths.append(part_p)

            concat_list = work_dir / f"_trim_concat_{run_id}.txt"
            temp_files.append(concat_list)
            lines = []
            for pp in part_paths:
                # FFmpeg concat demuxer requires single-quote escaping for Windows paths
                escaped = pp.resolve().as_posix().replace("'", "'\\''")
                lines.append(f"file '{escaped}'")
            concat_list.write_text("\n".join(lines) + "\n", encoding="utf-8")

            cmd_concat = [
                "-y", "-loglevel", "error",
                "-f", "concat",
                "-safe", "0",
                "-i", str(concat_list),
                "-map", "0:v:0?",
                "-map", "0:a?",
                "-dn",
                "-ignore_unknown",
                "-map_metadata", "0",
                "-c", "copy",
            ]
            if ext in (".mp4", ".m4a", ".mov"):
                cmd_concat += ["-movflags", "+faststart"]
            cmd_concat.append(str(out_tmp))

            rc, _, err = run_ffmpeg_isolated(cmd_concat)
            if rc != 0 or not out_tmp.is_file() or out_tmp.stat().st_size == 0:
                reenc = _audio_reencode_args_for_ext(ext)
                if reenc is not None:
                    cmd_re = [
                        "-y",
                        "-f", "concat",
                        "-safe", "0",
                        "-i", str(concat_list),
                        "-vn",
                        "-map_metadata", "0",
                        *reenc,
                    ]
                    if ext == ".m4a":
                        cmd_re += ["-movflags", "+faststart"]
                    cmd_re.append(str(out_tmp))
                    rc, _, err = run_ffmpeg_isolated(cmd_re)
                if rc != 0 or not out_tmp.is_file() or out_tmp.stat().st_size == 0:
                    raise RuntimeError(f"Не удалось склеить вырезанные фрагменты (rc={rc}): {(err or '')[-240:]}")

        os.replace(out_tmp, src)
        return src
    finally:
        for tf in temp_files:
            try:
                if tf.exists():
                    tf.unlink()
            except Exception:
                pass
