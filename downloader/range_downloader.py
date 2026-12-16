# -*- coding: utf-8 -*-
"""
downloader/range_downloader.py
Pure-Python HTTP Range segment downloader for YouTube DASH containers (fMP4 sidx & WebM Cues):
- Fetches only the tiny container init header + index (~5-32 KB), computes exact segment byte ranges
  covering the requested kept intervals (trim + SponsorBlock cuts), and streams ONLY those byte ranges
  directly to disk (< 2 MB RAM, zero external dependencies, zero extra binary weight).
- Works both with YouTube's pre-extracted initRange/indexRange metadata and via automatic 32 KB
  header probing (so yt-dlp fallback & proxy-rotation retries also use fast range downloading).
- Reuses yt-dlp's own HTTP session (ydl.urlopen) so proxies (HTTP/SOCKS5/sing-box), cookies, headers,
  impersonation, and cancellation work identically to full downloads.
- Includes helpers for adjusting chapter timestamps and VTT subtitle cues to match trimmed intervals.
"""

from __future__ import annotations

import logging
import os
import re
import struct
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from downloader.models import DownloadCancelledError

logger = logging.getLogger("downloader.range_downloader")

HEAD_PROBE_BYTES: int = 16 * 1024
MAX_INDEX_BYTES: int = 2 * 1024 * 1024
MAX_MOOV_PROBE_BYTES: int = 128 * 1024
STREAM_READ_CHUNK: int = 64 * 1024
DEFAULT_RANGE_CHUNK_BYTES: int = 4 * 1024 * 1024
MERGE_GAP_BYTES: int = 64 * 1024
DEFAULT_MAX_RATIO: float = 0.85
DEFAULT_MIN_SAVINGS_BYTES: int = 256 * 1024
DEFAULT_PAD_BEFORE_SEC: float = 0.5
DEFAULT_PAD_AFTER_SEC: float = 0.5

# EBML / Matroska Element IDs
_EBML_ID_HEADER = 0x1A45DFA3
_EBML_ID_SEGMENT = 0x18538067
_EBML_ID_SEEKHEAD = 0x114D9B74
_EBML_ID_SEEK = 0x4DBB
_EBML_ID_SEEKID = 0x53AB
_EBML_ID_SEEKPOS = 0x53AC
_EBML_ID_INFO = 0x1549A966
_EBML_ID_TIMECODE_SCALE = 0x2AD7B1
_EBML_ID_DURATION = 0x4489
_EBML_ID_TRACKS = 0x1654AE6B
_EBML_ID_CUES = 0x1C53BB6B
_EBML_ID_CUEPOINT = 0xBB
_EBML_ID_CUETIME = 0xB3
_EBML_ID_CUETRACKPOS = 0xB7
_EBML_ID_CUECLUSTERPOS = 0xF1
_EBML_ID_CLUSTER = 0x1F43B675
_EBML_ID_VOID = 0xEC

_SUPPORTED_MEDIA_EXTS = frozenset({"mp4", "m4a", "m4v", "webm"})
_AUX_EXTENSIONS = (
    ".vtt", ".srt", ".ttml", ".srv1", ".srv2", ".srv3", ".json3",
    ".ass", ".ssa", ".sub", ".lrc", ".json", ".jpg", ".jpeg", ".png", ".webp",
)


class _RangeNotSupported(Exception):
    """Internal signal that this stream does not support indexed byte-range slicing."""


@dataclass(frozen=True)
class MediaSegment:
    start_sec: float
    end_sec: float
    byte_start: int
    byte_end: int  # inclusive


@dataclass
class ContainerIndex:
    kind: str  # "fmp4" or "webm"
    init_bytes: bytes
    segments: List[MediaSegment]
    total_size: int


# ---------------------------------------------------------------------------
# 1. ISO BMFF / fMP4 sidx Parser (ISO/IEC 14496-12 §8.16.3)
# ---------------------------------------------------------------------------

def _iter_mp4_boxes(buf: bytes, start: int = 0, end: Optional[int] = None):
    """Yields (box_type, box_start, box_size, header_size) for boxes whose headers fit in buf."""
    limit = len(buf) if end is None else min(len(buf), end)
    pos = start
    while pos + 8 <= limit:
        size, btype = struct.unpack(">I4s", buf[pos:pos + 8])
        hdr = 8
        if size == 1:
            if pos + 16 > limit:
                break
            size = struct.unpack(">Q", buf[pos + 8:pos + 16])[0]
            hdr = 16
        elif size == 0:
            size = limit - pos
        if size < hdr:
            break
        yield btype, pos, size, hdr
        if pos + size > limit:
            break
        pos += size


def parse_mp4_sidx(sidx_box_bytes: bytes, sidx_end_offset: int) -> Optional[List[MediaSegment]]:
    """
    Parses a single ISO BMFF 'sidx' FullBox into ordered MediaSegments.
    sidx_end_offset is the file byte offset immediately after the end of this sidx box.
    Returns None if malformed or if hierarchical sub-sidx references are present.
    """
    if len(sidx_box_bytes) < 28:
        return None
    size, btype = struct.unpack(">I4s", sidx_box_bytes[:8])
    hdr = 8
    if size == 1:
        if len(sidx_box_bytes) < 36:
            return None
        size = struct.unpack(">Q", sidx_box_bytes[8:16])[0]
        hdr = 16
    if btype != b"sidx" or size < hdr + 20 or len(sidx_box_bytes) < size:
        return None

    pos = hdr
    version = sidx_box_bytes[pos]
    pos += 4  # version (1) + flags (3)

    if version not in (0, 1):
        return None

    _ref_id, timescale = struct.unpack(">II", sidx_box_bytes[pos:pos + 8])
    pos += 8
    if timescale <= 0:
        return None

    if version == 0:
        if pos + 12 > size:
            return None
        earliest_pts, first_offset = struct.unpack(">II", sidx_box_bytes[pos:pos + 8])
        pos += 8
    else:
        if pos + 20 > size:
            return None
        earliest_pts, first_offset = struct.unpack(">QQ", sidx_box_bytes[pos:pos + 16])
        pos += 16

    _reserved, ref_count = struct.unpack(">HH", sidx_box_bytes[pos:pos + 4])
    pos += 4

    if ref_count <= 0 or pos + ref_count * 12 > size:
        return None

    segments: List[MediaSegment] = []
    cur_byte = sidx_end_offset + first_offset
    cur_time = earliest_pts

    for _ in range(ref_count):
        word0, subseg_dur, _word2 = struct.unpack(">III", sidx_box_bytes[pos:pos + 12])
        pos += 12
        ref_type = (word0 >> 31) & 1
        ref_size = word0 & 0x7FFFFFFF
        if ref_type != 0 or ref_size <= 0:
            # Hierarchical sub-sidx or invalid size -> fall back cleanly
            return None
        seg_start = cur_time / timescale
        cur_time += subseg_dur
        seg_end = cur_time / timescale
        segments.append(
            MediaSegment(
                start_sec=seg_start,
                end_sec=seg_end,
                byte_start=cur_byte,
                byte_end=cur_byte + ref_size - 1,
            )
        )
        cur_byte += ref_size

    return segments if segments else None


def probe_mp4_index(
    fetch_range: Callable[[int, int], Tuple[bytes, Optional[int]]],
    init_range: Optional[Tuple[int, int]] = None,
    index_range: Optional[Tuple[int, int]] = None,
    known_total_size: int = 0,
) -> Optional[ContainerIndex]:
    """
    Fetches and parses fMP4 init header (ftyp+moov) and sidx index using 1-2 tiny HTTP Range requests.
    """
    total_size = known_total_size

    # Fast path: YouTube provided exact initRange & indexRange
    if init_range and index_range:
        i0, i1 = init_range
        x0, x1 = index_range
        init_len = i1 - i0 + 1
        idx_len = x1 - x0 + 1
        if 0 <= i0 <= i1 and 0 <= x0 <= x1 and init_len <= MAX_INDEX_BYTES and idx_len <= MAX_INDEX_BYTES:
            if x0 == i1 + 1:
                combined, cr_total = fetch_range(i0, x1)
                if cr_total:
                    total_size = cr_total
                if len(combined) >= init_len + idx_len:
                    init_bytes = combined[:init_len]
                    sidx_bytes = combined[init_len:init_len + idx_len]
                    segs = parse_mp4_sidx(sidx_bytes, x1 + 1)
                    if segs:
                        if total_size <= 0:
                            total_size = segs[-1].byte_end + 1
                        return ContainerIndex(kind="fmp4", init_bytes=init_bytes, segments=segs, total_size=total_size)
            else:
                init_bytes, cr_total1 = fetch_range(i0, i1)
                sidx_bytes, cr_total2 = fetch_range(x0, x1)
                total_size = cr_total2 or cr_total1 or total_size
                if len(init_bytes) == init_len and len(sidx_bytes) == idx_len:
                    segs = parse_mp4_sidx(sidx_bytes, x1 + 1)
                    if segs:
                        if total_size <= 0:
                            total_size = segs[-1].byte_end + 1
                        return ContainerIndex(kind="fmp4", init_bytes=init_bytes, segments=segs, total_size=total_size)

    # Probe path: fetch first 32 KB and locate ftyp + moov + sidx
    probe_end = (min(total_size, HEAD_PROBE_BYTES) - 1) if total_size > 0 else (HEAD_PROBE_BYTES - 1)
    head_buf, cr_total = fetch_range(0, max(0, probe_end))
    if cr_total:
        total_size = cr_total
    if len(head_buf) < 32:
        return None

    init_parts: List[bytes] = []
    has_ftyp = False
    has_moov = False
    sidx_pos: Optional[int] = None
    sidx_size: Optional[int] = None

    pos = 0
    limit = len(head_buf)
    boxes_seen = 0
    while pos + 8 <= limit and boxes_seen < 8:
        boxes_seen += 1
        size, btype = struct.unpack(">I4s", head_buf[pos:pos + 8])
        hdr = 8
        if size == 1:
            if pos + 16 > limit:
                break
            size = struct.unpack(">Q", head_buf[pos + 8:pos + 16])[0]
            hdr = 16
        if size < hdr:
            break

        if btype == b"ftyp":
            if pos + size > limit:
                return None
            init_parts.append(head_buf[pos:pos + size])
            has_ftyp = True
            pos += size
        elif btype == b"moov":
            if size > MAX_MOOV_PROBE_BYTES:
                # Non-fragmented progressive MP4 has a large moov with full sample tables
                return None
            if pos + size > limit:
                extra, _ = fetch_range(limit, pos + size - 1)
                head_buf += extra
                limit = len(head_buf)
                if pos + size > limit:
                    return None
            moov_raw = head_buf[pos:pos + size]
            init_parts.append(moov_raw)
            has_moov = True
            pos += size
        elif btype == b"sidx":
            if size > MAX_INDEX_BYTES:
                return None
            sidx_pos = pos
            sidx_size = size
            break
        elif btype in (b"free", b"skip", b"styp", b"emsg"):
            if pos + size > limit:
                break
            pos += size
        else:
            # Hit mdat/moof before finding sidx -> not a sidx-indexed fMP4
            break

    if not (has_ftyp and has_moov and sidx_pos is not None and sidx_size is not None):
        return None

    sidx_end = sidx_pos + sidx_size
    if sidx_end > len(head_buf):
        extra, _ = fetch_range(len(head_buf), sidx_end - 1)
        head_buf += extra
        if len(head_buf) < sidx_end:
            return None

    sidx_bytes = head_buf[sidx_pos:sidx_end]
    segs = parse_mp4_sidx(sidx_bytes, sidx_end)
    if not segs:
        return None

    if total_size <= 0:
        total_size = segs[-1].byte_end + 1
    return ContainerIndex(kind="fmp4", init_bytes=b"".join(init_parts), segments=segs, total_size=total_size)


# ---------------------------------------------------------------------------
# 2. EBML / Matroska / WebM Cues Parser
# ---------------------------------------------------------------------------

def _ebml_read_id(buf: bytes, pos: int, end: int) -> Tuple[Optional[int], int]:
    """Reads an EBML element ID (up to 4 bytes, keeping the VINT marker bit)."""
    if pos >= end:
        return None, pos
    first = buf[pos]
    if first == 0:
        return None, pos
    length = 1
    mask = 0x80
    while length <= 4 and not (first & mask):
        mask >>= 1
        length += 1
    if length > 4 or pos + length > end:
        return None, pos
    val = first
    for i in range(1, length):
        val = (val << 8) | buf[pos + i]
    return val, pos + length


def _ebml_read_size(buf: bytes, pos: int, end: int) -> Tuple[Optional[int], int, int]:
    """
    Reads an EBML VINT data size (up to 8 bytes).
    Returns (size_or_None_if_unknown, next_pos, vint_byte_len).
    Returns (-1, pos, 0) on parse failure / truncation.
    """
    if pos >= end:
        return -1, pos, 0
    first = buf[pos]
    if first == 0:
        return -1, pos, 0
    length = 1
    mask = 0x80
    while length <= 8 and not (first & mask):
        mask >>= 1
        length += 1
    if length > 8 or pos + length > end:
        return -1, pos, 0
    val = first & (mask - 1)
    all_ones = (mask - 1)
    for i in range(1, length):
        val = (val << 8) | buf[pos + i]
        all_ones = (all_ones << 8) | 0xFF
    if val == all_ones:
        return None, pos + length, length  # Unknown/indeterminate size
    return val, pos + length, length


def _ebml_read_uint(buf: bytes, pos: int, size: int) -> int:
    val = 0
    for b in buf[pos:pos + size]:
        val = (val << 8) | b
    return val


def _ebml_read_float(buf: bytes, pos: int, size: int) -> Optional[float]:
    if size == 4:
        return struct.unpack(">f", buf[pos:pos + 4])[0]
    if size == 8:
        return struct.unpack(">d", buf[pos:pos + 8])[0]
    return None


def _make_unknown_vint(vint_len: int) -> bytes:
    """Encodes an EBML unknown-size VINT of the exact given byte length (1..8)."""
    if vint_len < 1 or vint_len > 8:
        raise ValueError(f"Invalid EBML VINT length: {vint_len}")
    marker = 1 << (8 - vint_len)
    first = marker | (marker - 1)
    return bytes([first]) + (b"\xff" * (vint_len - 1))


def _make_ebml_void(total_len: int) -> Optional[bytes]:
    """Creates a valid EBML Void (0xEC) element of exact length `total_len` bytes."""
    if total_len < 2:
        return None
    # 1 byte ID (0xEC) + k bytes VINT size + payload = total_len
    for k in range(1, 5):
        payload_len = total_len - 1 - k
        if payload_len < 0:
            return None
        max_val = (1 << (7 * k)) - 2  # reserve all-ones
        if payload_len <= max_val:
            marker = 1 << (8 - k)
            size_bytes = bytearray(k)
            rem = payload_len
            for idx in range(k - 1, -1, -1):
                size_bytes[idx] = rem & 0xFF
                rem >>= 8
            size_bytes[0] |= marker
            return b"\xec" + bytes(size_bytes) + (b"\x00" * payload_len)
    return None


def patch_webm_init_header(
    raw_init: bytes,
    seg_size_pos: int,
    seg_size_len: int,
    seekhead_spans: Sequence[Tuple[int, int]],
) -> bytes:
    """
    Patches a WebM init header so sliced clusters play cleanly without bogus seeks:
    1. Sets the Segment element's size VINT to unknown size (same byte width).
    2. Replaces any SeekHead elements with EBML Void elements of the exact same byte length
       so FFmpeg does not attempt to seek to stripped Cues byte offsets.
    """
    out = bytearray(raw_init)
    if 0 <= seg_size_pos and seg_size_pos + seg_size_len <= len(out) and 1 <= seg_size_len <= 8:
        out[seg_size_pos:seg_size_pos + seg_size_len] = _make_unknown_vint(seg_size_len)

    for sh_start, sh_end in seekhead_spans:
        if 0 <= sh_start < sh_end <= len(out):
            void_elem = _make_ebml_void(sh_end - sh_start)
            if void_elem is not None:
                out[sh_start:sh_end] = void_elem
    return bytes(out)


def _parse_webm_init_info(buf: bytes) -> Optional[Dict[str, Any]]:
    """
    Parses the WebM EBML header + Segment children (SeekHead, Info, Tracks, inline Cues).
    Stops at the first Cluster or end of buffer.
    """
    end = len(buf)
    eid, pos = _ebml_read_id(buf, 0, end)
    if eid != _EBML_ID_HEADER:
        return None
    ebml_sz, pos, _ = _ebml_read_size(buf, pos, end)
    if ebml_sz is None or ebml_sz < 0 or pos + ebml_sz > end:
        return None
    pos += ebml_sz

    seg_id, pos = _ebml_read_id(buf, pos, end)
    if seg_id != _EBML_ID_SEGMENT:
        return None
    seg_size_pos = pos
    _seg_sz, seg_data_offset, seg_size_len = _ebml_read_size(buf, pos, end)
    if seg_size_len <= 0:
        return None

    timecode_scale = 1_000_000  # Matroska default: 1 ms per tick
    duration_ticks: Optional[float] = None
    has_tracks = False
    init_end = seg_data_offset
    seekhead_spans: List[Tuple[int, int]] = []
    cues_pos_from_seekhead: Optional[int] = None
    inline_cues_span: Optional[Tuple[int, int]] = None
    first_cluster_offset: Optional[int] = None

    cur = seg_data_offset
    while cur < end:
        cid, p = _ebml_read_id(buf, cur, end)
        if cid is None:
            break
        csz, data_pos, sz_len = _ebml_read_size(buf, p, end)
        if sz_len <= 0:
            break

        if cid == _EBML_ID_CLUSTER:
            first_cluster_offset = cur
            break

        if csz is None or csz < 0:
            break
        elem_end = data_pos + csz

        if cid == _EBML_ID_CUES:
            inline_cues_span = (cur, elem_end)
            break

        if elem_end > end:
            # Header element extends beyond buffer -> caller can fetch more bytes
            return {
                "truncated_at": elem_end,
                "seg_data_offset": seg_data_offset,
            }

        if cid == _EBML_ID_SEEKHEAD:
            seekhead_spans.append((cur, elem_end))
            # Parse Seek entries inside SeekHead
            sp = data_pos
            while sp < elem_end:
                sk_id, sp2 = _ebml_read_id(buf, sp, elem_end)
                if sk_id is None:
                    break
                sk_sz, sk_data, sk_len = _ebml_read_size(buf, sp2, elem_end)
                if sk_len <= 0 or sk_sz is None or sk_sz < 0 or sk_data + sk_sz > elem_end:
                    break
                if sk_id == _EBML_ID_SEEK:
                    seek_target_id: Optional[int] = None
                    seek_rel_pos: Optional[int] = None
                    ip = sk_data
                    sk_end = sk_data + sk_sz
                    while ip < sk_end:
                        fi, ip2 = _ebml_read_id(buf, ip, sk_end)
                        if fi is None:
                            break
                        fs, fd, fl = _ebml_read_size(buf, ip2, sk_end)
                        if fl <= 0 or fs is None or fs < 0 or fd + fs > sk_end:
                            break
                        if fi == _EBML_ID_SEEKID and 1 <= fs <= 4:
                            seek_target_id = _ebml_read_uint(buf, fd, fs)
                        elif fi == _EBML_ID_SEEKPOS and 1 <= fs <= 8:
                            seek_rel_pos = _ebml_read_uint(buf, fd, fs)
                        ip = fd + fs
                    if seek_target_id == _EBML_ID_CUES and seek_rel_pos is not None:
                        cues_pos_from_seekhead = seg_data_offset + seek_rel_pos
                sp = sk_data + sk_sz
            init_end = elem_end
        elif cid == _EBML_ID_INFO:
            ip = data_pos
            while ip < elem_end:
                fi, ip2 = _ebml_read_id(buf, ip, elem_end)
                if fi is None:
                    break
                fs, fd, fl = _ebml_read_size(buf, ip2, elem_end)
                if fl <= 0 or fs is None or fs < 0 or fd + fs > elem_end:
                    break
                if fi == _EBML_ID_TIMECODE_SCALE and 1 <= fs <= 8:
                    ts_val = _ebml_read_uint(buf, fd, fs)
                    if ts_val > 0:
                        timecode_scale = ts_val
                elif fi == _EBML_ID_DURATION and fs in (4, 8):
                    duration_ticks = _ebml_read_float(buf, fd, fs)
                ip = fd + fs
            init_end = elem_end
        elif cid == _EBML_ID_TRACKS:
            has_tracks = True
            init_end = elem_end
        else:
            init_end = elem_end

        cur = elem_end

    if not has_tracks:
        return None

    duration_sec = (duration_ticks * timecode_scale / 1e9) if (duration_ticks and duration_ticks > 0) else None
    return {
        "seg_size_pos": seg_size_pos,
        "seg_size_len": seg_size_len,
        "seg_data_offset": seg_data_offset,
        "timecode_scale": timecode_scale,
        "duration_sec": duration_sec,
        "init_end": init_end,
        "seekhead_spans": seekhead_spans,
        "cues_pos_from_seekhead": cues_pos_from_seekhead,
        "inline_cues_span": inline_cues_span,
        "first_cluster_offset": first_cluster_offset,
    }


def parse_webm_cues(
    cues_bytes: bytes,
    cues_abs_offset: int,
    segment_data_offset: int,
    timecode_scale: int,
    total_size: int,
    duration_sec: Optional[float] = None,
) -> Optional[List[MediaSegment]]:
    """
    Parses a Matroska/WebM 'Cues' element (0x1C53BB6B) into ordered MediaSegments.
    """
    end = len(cues_bytes)
    cid, pos = _ebml_read_id(cues_bytes, 0, end)
    if cid != _EBML_ID_CUES:
        return None
    csz, data_pos, sz_len = _ebml_read_size(cues_bytes, pos, end)
    if sz_len <= 0 or csz is None or csz <= 0:
        return None
    cues_end = min(end, data_pos + csz)

    raw_points: List[Tuple[int, float]] = []  # (abs_cluster_pos, start_sec)
    cur = data_pos
    while cur < cues_end:
        pid, p2 = _ebml_read_id(cues_bytes, cur, cues_end)
        if pid is None:
            break
        psz, pdata, plen = _ebml_read_size(cues_bytes, p2, cues_end)
        if plen <= 0 or psz is None or psz < 0 or pdata + psz > cues_end:
            break
        pt_end = pdata + psz
        if pid == _EBML_ID_CUEPOINT:
            cue_time: Optional[int] = None
            cluster_rel_pos: Optional[int] = None
            ip = pdata
            while ip < pt_end:
                fi, ip2 = _ebml_read_id(cues_bytes, ip, pt_end)
                if fi is None:
                    break
                fs, fd, fl = _ebml_read_size(cues_bytes, ip2, pt_end)
                if fl <= 0 or fs is None or fs < 0 or fd + fs > pt_end:
                    break
                if fi == _EBML_ID_CUETIME and 1 <= fs <= 8:
                    cue_time = _ebml_read_uint(cues_bytes, fd, fs)
                elif fi == _EBML_ID_CUETRACKPOS:
                    tp = fd
                    tp_end = fd + fs
                    while tp < tp_end:
                        ti, tp2 = _ebml_read_id(cues_bytes, tp, tp_end)
                        if ti is None:
                            break
                        ts, td, tl = _ebml_read_size(cues_bytes, tp2, tp_end)
                        if tl <= 0 or ts is None or ts < 0 or td + ts > tp_end:
                            break
                        if ti == _EBML_ID_CUECLUSTERPOS and 1 <= ts <= 8 and cluster_rel_pos is None:
                            cluster_rel_pos = _ebml_read_uint(cues_bytes, td, ts)
                        tp = td + ts
                ip = fd + fs

            if cue_time is not None and cluster_rel_pos is not None:
                abs_pos = segment_data_offset + cluster_rel_pos
                start_s = cue_time * (timecode_scale / 1e9)
                raw_points.append((abs_pos, start_s))
        cur = pt_end

    if not raw_points:
        return None

    # Sort by byte offset and deduplicate entries pointing to the same Cluster
    raw_points.sort(key=lambda item: (item[0], item[1]))
    deduped: List[Tuple[int, float]] = []
    for abs_pos, start_s in raw_points:
        if not deduped or abs_pos > deduped[-1][0]:
            deduped.append((abs_pos, start_s))

    segments: List[MediaSegment] = []
    n = len(deduped)
    for i, (abs_pos, start_s) in enumerate(deduped):
        if i + 1 < n:
            next_pos, next_s = deduped[i + 1]
            byte_end = next_pos - 1
            end_s = max(start_s + 0.001, next_s)
        else:
            # If Cues sits after Clusters (at EOF), stop before Cues; otherwise go to EOF
            if cues_abs_offset > abs_pos:
                byte_end = cues_abs_offset - 1
            elif total_size > abs_pos:
                byte_end = total_size - 1
            else:
                return None
            if duration_sec and duration_sec > start_s:
                end_s = duration_sec
            else:
                avg_step = (deduped[-1][1] - deduped[0][1]) / max(1, n - 1) if n > 1 else 10.0
                end_s = start_s + max(5.0, avg_step * 2.0)

        if byte_end < abs_pos:
            return None
        segments.append(
            MediaSegment(
                start_sec=start_s,
                end_sec=end_s,
                byte_start=abs_pos,
                byte_end=byte_end,
            )
        )

    return segments if segments else None


def probe_webm_index(
    fetch_range: Callable[[int, int], Tuple[bytes, Optional[int]]],
    init_range: Optional[Tuple[int, int]] = None,
    index_range: Optional[Tuple[int, int]] = None,
    known_total_size: int = 0,
    duration_sec: Optional[float] = None,
) -> Optional[ContainerIndex]:
    """
    Fetches and parses WebM init header (EBML+Segment+Info+Tracks) and Cues index using 1-2 Range requests.
    """
    total_size = known_total_size

    # Fast path: YouTube provided exact initRange & indexRange
    if init_range and index_range:
        i0, i1 = init_range
        x0, x1 = index_range
        init_len = i1 - i0 + 1
        idx_len = x1 - x0 + 1
        if i0 == 0 and 0 <= i0 <= i1 and 0 <= x0 <= x1 and init_len <= MAX_INDEX_BYTES and idx_len <= MAX_INDEX_BYTES:
            if x0 == i1 + 1:
                combined, cr_total = fetch_range(0, x1)
                if cr_total:
                    total_size = cr_total
                if len(combined) >= init_len + idx_len:
                    raw_init = combined[:init_len]
                    cues_bytes = combined[init_len:init_len + idx_len]
                    hdr = _parse_webm_init_info(raw_init)
                    if hdr and "truncated_at" not in hdr and total_size > 0:
                        eff_dur = hdr.get("duration_sec") or duration_sec
                        segs = parse_webm_cues(
                            cues_bytes=cues_bytes,
                            cues_abs_offset=x0,
                            segment_data_offset=hdr["seg_data_offset"],
                            timecode_scale=hdr["timecode_scale"],
                            total_size=total_size,
                            duration_sec=eff_dur,
                        )
                        if segs:
                            patched = patch_webm_init_header(
                                raw_init[:hdr["init_end"]],
                                hdr["seg_size_pos"],
                                hdr["seg_size_len"],
                                hdr["seekhead_spans"],
                            )
                            return ContainerIndex(kind="webm", init_bytes=patched, segments=segs, total_size=total_size)
            else:
                raw_init, cr1 = fetch_range(0, i1)
                cues_bytes, cr2 = fetch_range(x0, x1)
                total_size = cr2 or cr1 or total_size
                hdr = _parse_webm_init_info(raw_init)
                if hdr and "truncated_at" not in hdr and len(cues_bytes) == idx_len and total_size > 0:
                    eff_dur = hdr.get("duration_sec") or duration_sec
                    segs = parse_webm_cues(
                        cues_bytes=cues_bytes,
                        cues_abs_offset=x0,
                        segment_data_offset=hdr["seg_data_offset"],
                        timecode_scale=hdr["timecode_scale"],
                        total_size=total_size,
                        duration_sec=eff_dur,
                    )
                    if segs:
                        patched = patch_webm_init_header(
                            raw_init[:hdr["init_end"]],
                            hdr["seg_size_pos"],
                            hdr["seg_size_len"],
                            hdr["seekhead_spans"],
                        )
                        return ContainerIndex(kind="webm", init_bytes=patched, segments=segs, total_size=total_size)

    # Probe path: fetch first 32 KB
    probe_end = (min(total_size, HEAD_PROBE_BYTES) - 1) if total_size > 0 else (HEAD_PROBE_BYTES - 1)
    head_buf, cr_total = fetch_range(0, max(0, probe_end))
    if cr_total:
        total_size = cr_total
    if len(head_buf) < 32 or total_size <= 0:
        return None

    hdr = _parse_webm_init_info(head_buf)
    if not hdr:
        return None
    if "truncated_at" in hdr:
        need_end = int(hdr["truncated_at"])
        if need_end > MAX_INDEX_BYTES:
            return None
        extra, _ = fetch_range(len(head_buf), need_end - 1)
        head_buf += extra
        hdr = _parse_webm_init_info(head_buf)
        if not hdr or "truncated_at" in hdr:
            return None

    cues_bytes: Optional[bytes] = None
    cues_abs_offset: Optional[int] = None

    if hdr.get("inline_cues_span") is not None:
        c_start, c_end = hdr["inline_cues_span"]
        if (c_end - c_start) > MAX_INDEX_BYTES:
            return None
        if c_end > len(head_buf):
            extra, _ = fetch_range(len(head_buf), c_end - 1)
            head_buf += extra
            if len(head_buf) < c_end:
                return None
        cues_abs_offset = c_start
        cues_bytes = head_buf[c_start:c_end]
    elif hdr.get("cues_pos_from_seekhead") is not None:
        c_start = int(hdr["cues_pos_from_seekhead"])
        if 0 <= c_start < total_size:
            # Fetch Cues header + body (up to min(total_size - c_start, 64 KB) first)
            first_cues_end = min(total_size - 1, c_start + 64 * 1024 - 1)
            c_buf, _ = fetch_range(c_start, first_cues_end)
            cid, p2 = _ebml_read_id(c_buf, 0, len(c_buf))
            if cid == _EBML_ID_CUES:
                csz, dpos, slen = _ebml_read_size(c_buf, p2, len(c_buf))
                if slen > 0 and csz is not None and 0 < csz <= MAX_INDEX_BYTES:
                    full_cues_len = dpos + csz
                    if full_cues_len > len(c_buf):
                        rem_end = min(total_size - 1, c_start + full_cues_len - 1)
                        more, _ = fetch_range(c_start + len(c_buf), rem_end)
                        c_buf += more
                    cues_abs_offset = c_start
                    cues_bytes = c_buf[:full_cues_len]

    if not cues_bytes or cues_abs_offset is None:
        return None

    eff_dur = hdr.get("duration_sec") or duration_sec
    segs = parse_webm_cues(
        cues_bytes=cues_bytes,
        cues_abs_offset=cues_abs_offset,
        segment_data_offset=hdr["seg_data_offset"],
        timecode_scale=hdr["timecode_scale"],
        total_size=total_size,
        duration_sec=eff_dur,
    )
    if not segs:
        return None

    patched_init = patch_webm_init_header(
        head_buf[:hdr["init_end"]],
        hdr["seg_size_pos"],
        hdr["seg_size_len"],
        hdr["seekhead_spans"],
    )
    return ContainerIndex(kind="webm", init_bytes=patched_init, segments=segs, total_size=total_size)


# ---------------------------------------------------------------------------
# 3. Interval -> Byte-Range Planner
# ---------------------------------------------------------------------------

def select_byte_ranges_for_intervals(
    segments: Sequence[MediaSegment],
    kept_intervals: Sequence[Tuple[float, float]],
    total_size: int,
    init_len: int,
    pad_before_sec: float = DEFAULT_PAD_BEFORE_SEC,
    pad_after_sec: float = DEFAULT_PAD_AFTER_SEC,
    max_ratio: float = DEFAULT_MAX_RATIO,
    min_savings_bytes: int = DEFAULT_MIN_SAVINGS_BYTES,
) -> Optional[List[Tuple[int, int]]]:
    """
    Maps requested (start_sec, end_sec) kept intervals to merged inclusive (byte_start, byte_end) ranges.
    Returns None if range downloading does not save meaningful bandwidth over a full download.
    """
    if not segments or not kept_intervals:
        return None

    selected_indices: set[int] = set()
    for raw_s, raw_e in kept_intervals:
        s = max(0.0, float(raw_s))
        e = float(raw_e)
        if e <= s:
            continue
        pad_s = max(0.0, s - pad_before_sec)
        pad_e = e + pad_after_sec

        matched_any = False
        for idx, seg in enumerate(segments):
            if seg.end_sec > pad_s and seg.start_sec < pad_e:
                selected_indices.add(idx)
                matched_any = True

        # Ensure the segment containing `s` (keyframe anchor) is always included
        if not matched_any:
            anchor_idx = 0
            for idx, seg in enumerate(segments):
                if seg.start_sec <= s:
                    anchor_idx = idx
                else:
                    break
            selected_indices.add(anchor_idx)

    if not selected_indices:
        return None

    ordered = sorted(selected_indices)
    merged: List[Tuple[int, int]] = []
    for idx in ordered:
        b0 = segments[idx].byte_start
        b1 = segments[idx].byte_end
        if not merged:
            merged.append((b0, b1))
        else:
            prev0, prev1 = merged[-1]
            if b0 <= prev1 + 1 + MERGE_GAP_BYTES:
                merged[-1] = (prev0, max(prev1, b1))
            else:
                merged.append((b0, b1))

    planned_bytes = init_len + sum(b1 - b0 + 1 for b0, b1 in merged)
    if total_size > 0:
        if planned_bytes >= total_size * max_ratio:
            return None
        if (total_size - planned_bytes) < min_savings_bytes:
            return None

    return merged


# ---------------------------------------------------------------------------
# 4. Streaming HTTP Range Downloader (integrated with yt-dlp FileDownloader)
# ---------------------------------------------------------------------------

def _parse_range_tuple(raw: Any) -> Optional[Tuple[int, int]]:
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        try:
            a, b = int(raw[0]), int(raw[1])
            if a >= 0 and b >= a:
                return (a, b)
        except (TypeError, ValueError):
            return None
    if isinstance(raw, dict) and "start" in raw and "end" in raw:
        try:
            a, b = int(raw["start"]), int(raw["end"])
            if a >= 0 and b >= a:
                return (a, b)
        except (TypeError, ValueError):
            return None
    return None


def is_range_eligible_stream(filename: str, info_dict: Dict[str, Any]) -> bool:
    """True if this FileDownloader call is for a direct HTTP(S) media stream eligible for range slicing."""
    fn_low = str(filename or "").lower()
    if any(fn_low.endswith(ext) for ext in _AUX_EXTENSIONS):
        return False
    ext = str(info_dict.get("ext") or "").lower().strip(".")
    if ext not in _SUPPORTED_MEDIA_EXTS:
        return False
    url = str(info_dict.get("url") or "")
    if not url.startswith(("http://", "https://")):
        return False
    protocol = str(info_dict.get("protocol") or "https").lower()
    if protocol not in ("http", "https"):
        return False
    return True


def download_ranged_media_stream(
    fd: Any,
    filename: str,
    info_dict: Dict[str, Any],
    kept_intervals: Sequence[Tuple[float, float]],
) -> bool:
    """
    Attempts to download only the container init header + media segments covering `kept_intervals`
    directly to `filename` via yt-dlp's own HTTP session (`fd.ydl.urlopen`).

    Returns:
        True  -> Stream was successfully downloaded as a sliced container into `filename`.
        False -> Stream is not indexable / server lacks 206 Range / savings too small
                 (caller should fall back to standard HttpFD full download).

    Raises:
        DownloadCancelledError -> User cancelled download.
        HTTPError / TransportError -> Network or 403 error so yt-dlp/Downloader escalation ladder handles it.
    """
    if not is_range_eligible_stream(filename, info_dict):
        return False

    from yt_dlp.networking import Request
    from yt_dlp.networking.exceptions import HTTPError, TransportError
    from yt_dlp.utils import parse_http_range
    from yt_dlp.utils.networking import HTTPHeaderDict

    params = getattr(fd, "params", {}) or {}
    cancel_event = params.get("cancel_event")
    if cancel_event and cancel_event.is_set():
        raise DownloadCancelledError("Загрузка отменена")

    url = info_dict["url"]
    request_data = info_dict.get("request_data", None)
    request_extensions: Dict[str, Any] = {}
    if hasattr(fd, "_get_impersonate_target"):
        imp = fd._get_impersonate_target(info_dict)
        if imp is not None:
            request_extensions["impersonate"] = imp

    base_headers = HTTPHeaderDict({"Accept-Encoding": "identity"}, info_dict.get("http_headers"))
    base_headers.pop("Range", None)

    def _check_cancel() -> None:
        if cancel_event and cancel_event.is_set():
            raise DownloadCancelledError("Загрузка отменена")

    def _open_range(start_b: int, end_b: int):
        _check_cancel()
        hdrs = HTTPHeaderDict(base_headers)
        hdrs["Range"] = f"bytes={start_b}-{end_b}"
        req = Request(url, request_data, hdrs, extensions=request_extensions)
        return fd.ydl.urlopen(req)

    def _fetch_small_range(start_b: int, end_b: int) -> Tuple[bytes, Optional[int]]:
        """Fetches a small metadata range (init/index), retrying transient transport glitches."""
        last_exc: Optional[Exception] = None
        for attempt in range(2):
            _check_cancel()
            resp = None
            try:
                resp = _open_range(start_b, end_b)
                status = getattr(resp, "status", None)
                cr = resp.headers.get("Content-Range")
                if status is not None and status != 206:
                    raise _RangeNotSupported(f"Server returned HTTP {status} instead of 206")
                cr_start, _cr_end, cr_total = parse_http_range(cr)
                if cr_start != start_b:
                    raise _RangeNotSupported(f"Invalid Content-Range: {cr!r} for {start_b}-{end_b}")
                expected = end_b - start_b + 1
                buf = bytearray()
                while len(buf) < expected:
                    _check_cancel()
                    piece = resp.read(min(STREAM_READ_CHUNK, expected - len(buf)))
                    if not piece:
                        break
                    buf.extend(piece)
                return bytes(buf), cr_total
            except (DownloadCancelledError, _RangeNotSupported):
                raise
            except HTTPError as err:
                # 403/404/410/429 should propagate immediately for proxy/client escalation
                if err.status in (416,):
                    raise _RangeNotSupported(f"HTTP 416 for {start_b}-{end_b}") from err
                raise
            except TransportError as err:
                last_exc = err
                if attempt == 0:
                    continue
                raise
            finally:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
        raise last_exc or _RangeNotSupported("Failed to fetch index range")

    ext = str(info_dict.get("ext") or "").lower().strip(".")
    init_range = _parse_range_tuple(info_dict.get("init_range") or info_dict.get("initRange"))
    index_range = _parse_range_tuple(info_dict.get("index_range") or info_dict.get("indexRange"))
    known_total = int(info_dict.get("filesize") or info_dict.get("filesize_approx") or 0)
    duration_sec = float(info_dict.get("duration") or 0) or None

    try:
        if ext in ("mp4", "m4a", "m4v"):
            c_idx = probe_mp4_index(
                _fetch_small_range,
                init_range=init_range,
                index_range=index_range,
                known_total_size=known_total,
            )
        elif ext == "webm":
            c_idx = probe_webm_index(
                _fetch_small_range,
                init_range=init_range,
                index_range=index_range,
                known_total_size=known_total,
                duration_sec=duration_sec,
            )
        else:
            return False
    except _RangeNotSupported as exc:
        logger.debug("Range slicing skipped for %s: %s", filename, exc)
        return False

    if c_idx is None:
        logger.debug("No segment index found for %s (%s) — falling back to full download", filename, ext)
        return False

    max_ratio = float(params.get("range_max_ratio", DEFAULT_MAX_RATIO))
    min_savings = int(params.get("range_min_savings_bytes", DEFAULT_MIN_SAVINGS_BYTES))
    byte_ranges = select_byte_ranges_for_intervals(
        segments=c_idx.segments,
        kept_intervals=kept_intervals,
        total_size=c_idx.total_size,
        init_len=len(c_idx.init_bytes),
        max_ratio=max_ratio,
        min_savings_bytes=min_savings,
    )
    if not byte_ranges:
        logger.debug(
            "Range slicing skipped for %s (segments cover >= %.0f%% of %d bytes)",
            filename, max_ratio * 100, c_idx.total_size,
        )
        return False

    planned_total = len(c_idx.init_bytes) + sum(b1 - b0 + 1 for b0, b1 in byte_ranges)
    logger.info(
        "Range download [%s]: %.2f MB instead of %.2f MB (%d byte ranges) for %s",
        c_idx.kind,
        planned_total / (1024 * 1024),
        c_idx.total_size / (1024 * 1024),
        len(byte_ranges),
        Path(filename).name,
    )

    tmpfilename = fd.temp_name(filename)
    req_chunk = int(params.get("http_chunk_size") or 0)
    if req_chunk <= 0:
        req_chunk = DEFAULT_RANGE_CHUNK_BYTES
    else:
        req_chunk = max(512 * 1024, min(req_chunk, 10 * 1024 * 1024))

    t_start = time.time()
    downloaded = 0
    last_hook_t = 0.0

    def _emit_progress(status: str = "downloading") -> None:
        nonlocal last_hook_t
        now = time.time()
        if status == "downloading" and (now - last_hook_t) < 0.06 and downloaded < planned_total:
            return
        last_hook_t = now
        elapsed = max(0.001, now - t_start)
        speed = downloaded / elapsed if downloaded > 0 else None
        eta = int((planned_total - downloaded) / speed) if (speed and speed > 0 and planned_total > downloaded) else 0
        fd._hook_progress(
            {
                "status": status,
                "downloaded_bytes": downloaded,
                "total_bytes": planned_total,
                "tmpfilename": tmpfilename,
                "filename": filename,
                "eta": eta if status == "downloading" else 0,
                "speed": speed,
                "elapsed": elapsed,
            },
            info_dict,
        )

    try:
        with open(tmpfilename, "wb") as out_f:
            out_f.write(c_idx.init_bytes)
            downloaded += len(c_idx.init_bytes)
            _emit_progress("downloading")

            for r_start, r_end in byte_ranges:
                cursor = r_start
                while cursor <= r_end:
                    _check_cancel()
                    chunk_end = min(r_end, cursor + req_chunk - 1)
                    expected_len = chunk_end - cursor + 1

                    chunk_ok = False
                    last_err: Optional[Exception] = None
                    for attempt in range(3):
                        _check_cancel()
                        resp = None
                        got = 0
                        cur_start = cursor
                        try:
                            resp = _open_range(cur_start, chunk_end)
                            status = getattr(resp, "status", None)
                            if status is not None and status != 206:
                                raise _RangeNotSupported(f"Unexpected HTTP {status} during range stream")
                            cr_s, _cr_e, _cr_t = parse_http_range(resp.headers.get("Content-Range"))
                            if cr_s != cur_start:
                                raise _RangeNotSupported(f"Content-Range mismatch: {resp.headers.get('Content-Range')}")

                            remaining = chunk_end - cur_start + 1
                            while remaining > 0:
                                _check_cancel()
                                data = resp.read(min(STREAM_READ_CHUNK, remaining))
                                if not data:
                                    break
                                out_f.write(data)
                                n_bytes = len(data)
                                downloaded += n_bytes
                                got += n_bytes
                                cursor += n_bytes
                                remaining -= n_bytes
                                _emit_progress("downloading")

                            if cursor > chunk_end:
                                chunk_ok = True
                                break
                            if got == 0:
                                raise TransportError(f"Empty range chunk at {cur_start}-{chunk_end}")
                            # Partial progress made -> loop retries the remaining tail
                            last_err = TransportError(f"Truncated range chunk ({got}/{expected_len})")
                        except (DownloadCancelledError, _RangeNotSupported):
                            raise
                        except HTTPError:
                            raise
                        except Exception as exc:
                            last_err = exc
                            if attempt < 2 and cancel_event is not None:
                                if cancel_event.wait(0.5 * (attempt + 1)):
                                    raise DownloadCancelledError("Загрузка отменена") from exc
                        finally:
                            if resp is not None:
                                try:
                                    resp.close()
                                except Exception:
                                    pass

                    if not chunk_ok:
                        raise last_err or TransportError(f"Failed to fetch range {r_start}-{r_end}")

        fd.try_rename(tmpfilename, filename)
        _emit_progress("finished")
        return True
    except _RangeNotSupported as exc:
        logger.debug("Range stream aborted -> fallback to full download: %s", exc)
        _safe_unlink(tmpfilename)
        return False
    except Exception:
        # Always remove partial sliced temp file so normal HttpFD never resumes full file onto a slice
        _safe_unlink(tmpfilename)
        raise


def _safe_unlink(path: str) -> None:
    try:
        if path and os.path.exists(path):
            os.unlink(path)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 5. Chapter & VTT Subtitle Timeline Adjustment Helpers
# ---------------------------------------------------------------------------

def adjust_chapters_for_intervals(
    chapters: Optional[Sequence[Dict[str, Any]]],
    kept_intervals: Sequence[Tuple[float, float]],
) -> List[Dict[str, Any]]:
    """
    Projects original video chapters onto the concatenated output timeline of `kept_intervals`.
    Chapters outside `kept_intervals` are dropped; overlapping ones are clipped and shifted.
    """
    if not chapters or not kept_intervals:
        return []

    adjusted: List[Dict[str, Any]] = []
    out_cursor = 0.0
    for iv_s, iv_e in kept_intervals:
        iv_len = max(0.0, float(iv_e) - float(iv_s))
        if iv_len <= 0:
            continue
        for ch in chapters:
            if not isinstance(ch, dict):
                continue
            try:
                cs = float(ch.get("start_time"))
                ce = float(ch.get("end_time"))
            except (TypeError, ValueError):
                continue
            ov_s = max(cs, iv_s)
            ov_e = min(ce, iv_e)
            if (ov_e - ov_s) < 0.25:
                continue
            new_s = round(out_cursor + (ov_s - iv_s), 3)
            new_e = round(out_cursor + (ov_e - iv_s), 3)
            title = str(ch.get("title") or "").strip()
            if adjusted and adjusted[-1]["title"] == title and abs(adjusted[-1]["end_time"] - new_s) < 0.05:
                adjusted[-1]["end_time"] = new_e
            else:
                adjusted.append({"title": title, "start_time": new_s, "end_time": new_e})
        out_cursor += iv_len

    return adjusted


_VTT_CUE_RE = re.compile(
    r"^(?P<s>(?:\d+:)?\d{2}:\d{2}[.,]\d{3})\s*-->\s*(?P<e>(?:\d+:)?\d{2}:\d{2}[.,]\d{3})(?P<rest>.*)$"
)


def _parse_vtt_ts(raw: str) -> float:
    parts = raw.replace(",", ".").split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600.0 + int(parts[1]) * 60.0 + float(parts[2])
    return int(parts[0]) * 60.0 + float(parts[1])


def _format_vtt_ts(sec: float) -> str:
    ms_total = max(0, int(round(sec * 1000.0)))
    h, rem = divmod(ms_total, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def trim_vtt_file_for_intervals(vtt_path: Path, kept_intervals: Sequence[Tuple[float, float]]) -> bool:
    """
    Rewrites a WebVTT subtitle file in-place so cues match the concatenated timeline of `kept_intervals`.
    Returns True if at least one cue survived (False if no cues overlapped).
    """
    if not vtt_path.is_file() or not kept_intervals:
        return False
    try:
        text = vtt_path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return False

    blocks = re.split(r"\r?\n\r?\n+", text.strip())
    header_lines: List[str] = ["WEBVTT"]
    out_blocks: List[str] = []

    for blk_idx, blk in enumerate(blocks):
        lines = [ln for ln in blk.splitlines()]
        if not lines:
            continue
        if blk_idx == 0 and lines[0].lstrip("\ufeff").upper().startswith("WEBVTT"):
            header_lines = lines
            continue
        ts_line_idx = next((i for i, ln in enumerate(lines) if "-->" in ln), None)
        if ts_line_idx is None:
            continue
        m = _VTT_CUE_RE.match(lines[ts_line_idx].strip())
        if not m:
            continue
        cs = _parse_vtt_ts(m.group("s"))
        ce = _parse_vtt_ts(m.group("e"))
        rest = m.group("rest") or ""
        payload_lines = lines[ts_line_idx + 1:]
        if not payload_lines:
            continue

        out_cursor = 0.0
        for iv_s, iv_e in kept_intervals:
            iv_len = max(0.0, float(iv_e) - float(iv_s))
            if iv_len <= 0:
                continue
            ov_s = max(cs, iv_s)
            ov_e = min(ce, iv_e)
            if (ov_e - ov_s) >= 0.05:
                ns = out_cursor + (ov_s - iv_s)
                ne = out_cursor + (ov_e - iv_s)
                out_blocks.append(f"{_format_vtt_ts(ns)} --> {_format_vtt_ts(ne)}{rest}\n" + "\n".join(payload_lines))
            out_cursor += iv_len

    new_content = "\n".join(header_lines) + "\n\n" + ("\n\n".join(out_blocks) + "\n" if out_blocks else "")
    vtt_path.write_text(new_content, encoding="utf-8")
    return bool(out_blocks)
