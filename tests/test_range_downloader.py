# -*- coding: utf-8 -*-
"""Unit and real HTTP Range + _ffmpeg.pyd integration tests for downloader/range_downloader.py."""

from __future__ import annotations

import http.server
import math
import re
import socketserver
import struct
import threading
import wave
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pytest
from PIL import Image

from downloader.ffmpeg_worker import run_ffmpeg_isolated, shutdown_persistent_worker
from downloader.manager import Downloader
from downloader.range_downloader import (
    MediaSegment,
    adjust_chapters_for_intervals,
    parse_mp4_sidx,
    parse_webm_cues,
    patch_webm_init_header,
    probe_mp4_index,
    probe_webm_index,
    select_byte_ranges_for_intervals,
    trim_vtt_file_for_intervals,
)
from scraper.models import StreamFormat
from scraper.youtube import YouTubeScraper


# ---------------------------------------------------------------------------
# Helpers: tagged audio, real fMP4 with sidx box, local HTTP Range server
# ---------------------------------------------------------------------------

def _make_tagged_wav(path: Path, seconds: float = 20.0, sample_rate: int = 48000) -> None:
    """
    Generates a WAV with distinct frequency markers per time window:
      [6.0, 9.0)   -> 880 Hz
      [14.0, 17.0) -> 660 Hz
      elsewhere    -> 440 Hz
    """
    n_samples = int(seconds * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n_samples):
            t = i / sample_rate
            if 6.0 <= t < 9.0:
                freq = 880.0
            elif 14.0 <= t < 17.0:
                freq = 660.0
            else:
                freq = 440.0
            val = int(12000 * math.sin(2.0 * math.pi * freq * t))
            frames.extend(struct.pack("<h", val))
        wf.writeframes(bytes(frames))


def _measure_wav_freq_and_dur(wav_path: Path, slice_start_frac: float = 0.0, slice_end_frac: float = 1.0) -> Tuple[float, float]:
    with wave.open(str(wav_path), "rb") as wf:
        sr = wf.getframerate()
        n = wf.getnframes()
        raw = wf.readframes(n)
    samples = struct.unpack(f"<{len(raw) // 2}h", raw)
    total_dur = len(samples) / float(sr) if sr else 0.0
    i0 = int(len(samples) * slice_start_frac)
    i1 = int(len(samples) * slice_end_frac)
    sub = samples[i0:i1]
    if len(sub) < 10:
        return 0.0, total_dur
    zc = sum(1 for a, b in zip(sub, sub[1:]) if (a < 0 <= b) or (a >= 0 > b))
    sub_dur = len(sub) / float(sr)
    return ((zc / 2.0) / sub_dur if sub_dur > 0 else 0.0), total_dur


def _probe_media_duration_and_start(path: Path) -> Tuple[float, float]:
    _, _, err = run_ffmpeg_isolated(["-i", str(path)])
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?),\s*start:\s*(-?\d+(?:\.\d+)?)", err)
    assert m, f"Could not parse Duration/start from ffmpeg output:\n{err}"
    dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    start = float(m.group(4))
    return dur, start


def _extract_tfdt_and_trun_duration(moof_bytes: bytes) -> Tuple[int, int]:
    """Extracts (baseMediaDecodeTime, total_sample_duration) from a moof box."""
    base_time = 0
    total_dur = 0

    def _walk(buf: bytes, start: int, end: int) -> None:
        nonlocal base_time, total_dur
        pos = start
        while pos + 8 <= end:
            sz, bt = struct.unpack(">I4s", buf[pos:pos + 8])
            if sz < 8 or pos + sz > end:
                break
            if bt in (b"moof", b"traf"):
                _walk(buf, pos + 8, pos + sz)
            elif bt == b"tfdt":
                ver = buf[pos + 8]
                if ver == 0:
                    base_time = struct.unpack(">I", buf[pos + 12:pos + 16])[0]
                else:
                    base_time = struct.unpack(">Q", buf[pos + 12:pos + 20])[0]
            elif bt == b"trun":
                flags = (buf[pos + 9] << 16) | (buf[pos + 10] << 8) | buf[pos + 11]
                sample_count = struct.unpack(">I", buf[pos + 12:pos + 16])[0]
                p = pos + 16
                if flags & 0x000001:
                    p += 4  # data_offset
                if flags & 0x000004:
                    p += 4  # first_sample_flags
                has_dur = bool(flags & 0x000100)
                entry_sz = (
                    (4 if (flags & 0x000100) else 0)
                    + (4 if (flags & 0x000200) else 0)
                    + (4 if (flags & 0x000400) else 0)
                    + (4 if (flags & 0x000800) else 0)
                )
                if has_dur:
                    for _ in range(sample_count):
                        if p + 4 <= pos + sz:
                            total_dur += struct.unpack(">I", buf[p:p + 4])[0]
                        p += entry_sz
            pos += sz

    _walk(moof_bytes, 0, len(moof_bytes))
    return base_time, total_dur


def _extract_mdhd_timescale(moov_bytes: bytes) -> int:
    def _find(buf: bytes, start: int, end: int) -> Optional[int]:
        pos = start
        while pos + 8 <= end:
            sz, bt = struct.unpack(">I4s", buf[pos:pos + 8])
            if sz < 8 or pos + sz > end:
                break
            if bt in (b"moov", b"trak", b"mdia"):
                hit = _find(buf, pos + 8, pos + sz)
                if hit is not None:
                    return hit
            elif bt == b"mdhd":
                ver = buf[pos + 8]
                if ver == 0:
                    return struct.unpack(">I", buf[pos + 20:pos + 24])[0]
                return struct.unpack(">I", buf[pos + 28:pos + 32])[0]
            pos += sz
        return None

    return _find(moov_bytes, 0, len(moov_bytes)) or 1000


def _inject_real_sidx_into_fmp4(src_path: Path, dst_path: Path) -> Tuple[Tuple[int, int], Tuple[int, int]]:
    """
    Takes an FFmpeg-generated fragmented MP4 (ftyp + moov + moof+mdat...) and inserts a spec-compliant
    ISO BMFF 'sidx' box right after 'moov', matching YouTube DASH fMP4 layout.
    Returns (init_range, index_range).
    """
    data = src_path.read_bytes()
    pos = 0
    boxes: List[Tuple[bytes, int, int]] = []
    while pos + 8 <= len(data):
        sz, bt = struct.unpack(">I4s", data[pos:pos + 8])
        assert sz >= 8
        boxes.append((bt, pos, sz))
        pos += sz

    init_chunks: List[bytes] = []
    moov_bytes = b""
    seg_chunks: List[Tuple[bytes, int, int]] = []  # (moof+mdat bytes, base_time, dur_ticks)

    i = 0
    while i < len(boxes):
        bt, bp, bs = boxes[i]
        if bt == b"ftyp":
            init_chunks.append(data[bp:bp + bs])
        elif bt == b"moov":
            moov_bytes = data[bp:bp + bs]
            init_chunks.append(moov_bytes)
        elif bt == b"moof" and i + 1 < len(boxes) and boxes[i + 1][0] == b"mdat":
            moof_raw = data[bp:bp + bs]
            _, dp, ds = boxes[i + 1]
            mdat_raw = data[dp:dp + ds]
            bt_val, dur_val = _extract_tfdt_and_trun_duration(moof_raw)
            seg_chunks.append((moof_raw + mdat_raw, bt_val, dur_val))
            i += 1
        i += 1

    timescale = _extract_mdhd_timescale(moov_bytes)
    init_bytes = b"".join(init_chunks)
    earliest_pts = seg_chunks[0][1] if seg_chunks else 0

    # Derive exact segment durations from consecutive baseMediaDecodeTime deltas
    entries = bytearray()
    for idx, (chunk_bytes, bt_val, trun_dur) in enumerate(seg_chunks):
        if idx + 1 < len(seg_chunks):
            seg_dur = max(1, seg_chunks[idx + 1][1] - bt_val)
        else:
            seg_dur = max(1, trun_dur or (seg_chunks[-1][1] - seg_chunks[-2][1] if len(seg_chunks) > 1 else timescale))
        word0 = len(chunk_bytes) & 0x7FFFFFFF  # reference_type=0
        word2 = 0x80000000 | (1 << 28)  # starts_with_SAP=1, SAP_type=1
        entries.extend(struct.pack(">III", word0, seg_dur, word2))

    # Build sidx v0 box
    sidx_payload = struct.pack(
        ">B3sIIIIHH",
        0, b"\x00\x00\x00",
        1, timescale, earliest_pts, 0,
        0, len(seg_chunks),
    ) + bytes(entries)
    sidx_box = struct.pack(">I4s", len(sidx_payload) + 8, b"sidx") + sidx_payload

    init_range = (0, len(init_bytes) - 1)
    index_range = (len(init_bytes), len(init_bytes) + len(sidx_box) - 1)
    dst_path.write_bytes(init_bytes + sidx_box + b"".join(c for c, _, _ in seg_chunks))
    return init_range, index_range


class _RangeTestServer:
    """Local HTTP server supporting 206 Partial Content (or forced 200 OK) with exact byte counting."""

    def __init__(self, files: Dict[str, Path], support_range: bool = True):
        self.files = dict(files)
        self.support_range = support_range
        self.bytes_served: Dict[str, int] = {k: 0 for k in files}
        self.request_count: Dict[str, int] = {k: 0 for k in files}
        self._lock = threading.Lock()
        parent = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                pass

            def do_GET(self):
                key = self.path.lstrip("/")
                fpath = parent.files.get(key)
                if not fpath or not fpath.is_file():
                    self.send_response(404)
                    self.end_headers()
                    return

                data = fpath.read_bytes()
                total = len(data)
                rng_hdr = self.headers.get("Range")

                with parent._lock:
                    parent.request_count[key] = parent.request_count.get(key, 0) + 1

                if parent.support_range and rng_hdr and rng_hdr.startswith("bytes="):
                    m = re.match(r"bytes=(\d+)-(\d*)", rng_hdr)
                    if m:
                        s = int(m.group(1))
                        e = int(m.group(2)) if m.group(2) else (total - 1)
                        e = min(e, total - 1)
                        if s > e or s >= total:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{total}")
                            self.end_headers()
                            return
                        chunk = data[s:e + 1]
                        with parent._lock:
                            parent.bytes_served[key] = parent.bytes_served.get(key, 0) + len(chunk)
                        self.send_response(206)
                        self.send_header("Content-Range", f"bytes {s}-{e}/{total}")
                        self.send_header("Content-Length", str(len(chunk)))
                        self.send_header("Accept-Ranges", "bytes")
                        self.end_headers()
                        self.wfile.write(chunk)
                        return

                with parent._lock:
                    parent.bytes_served[key] = parent.bytes_served.get(key, 0) + total
                self.send_response(200)
                self.send_header("Content-Length", str(total))
                self.end_headers()
                self.wfile.write(data)

        self._httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def url(self, key: str) -> str:
        return f"http://127.0.0.1:{self.port}/{key}"

    def __enter__(self) -> "_RangeTestServer":
        self._thread.start()
        return self

    def __exit__(self, *args) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


# ---------------------------------------------------------------------------
# 1. Unit Tests: sidx, WebM Cues, Planner, Chapters, VTT, Scraper
# ---------------------------------------------------------------------------

class TestMp4SidxParser:
    def test_parse_sidx_v0_and_v1(self):
        # Build v0 sidx with 3 segments (each 2s at timescale=1000, sizes 1000, 1500, 2000)
        entries = (
            struct.pack(">III", 1000, 2000, 0x90000000)
            + struct.pack(">III", 1500, 2000, 0x90000000)
            + struct.pack(">III", 2000, 2000, 0x90000000)
        )
        payload_v0 = struct.pack(">B3sIIIIHH", 0, b"\x00\x00\x00", 1, 1000, 500, 16, 0, 3) + entries
        box_v0 = struct.pack(">I4s", len(payload_v0) + 8, b"sidx") + payload_v0

        segs = parse_mp4_sidx(box_v0, sidx_end_offset=2000)
        assert segs is not None
        assert len(segs) == 3
        assert segs[0] == MediaSegment(0.5, 2.5, 2016, 3015)
        assert segs[1] == MediaSegment(2.5, 4.5, 3016, 4515)
        assert segs[2] == MediaSegment(4.5, 6.5, 4516, 6515)

        # Build v1 (64-bit) sidx
        payload_v1 = struct.pack(">B3sIIQQHH", 1, b"\x00\x00\x00", 1, 90000, 900000, 0, 0, 2) + (
            struct.pack(">III", 5000, 450000, 0x90000000)
            + struct.pack(">III", 6000, 450000, 0x90000000)
        )
        box_v1 = struct.pack(">I4s", len(payload_v1) + 8, b"sidx") + payload_v1
        segs_v1 = parse_mp4_sidx(box_v1, sidx_end_offset=1000)
        assert segs_v1 is not None
        assert segs_v1[0] == MediaSegment(10.0, 15.0, 1000, 5999)
        assert segs_v1[1] == MediaSegment(15.0, 20.0, 6000, 11999)

    def test_parse_sidx_rejects_hierarchical_sub_sidx(self):
        entry = struct.pack(">III", 0x80000000 | 512, 2000, 0)  # reference_type = 1
        payload = struct.pack(">B3sIIIIHH", 0, b"\x00\x00\x00", 1, 1000, 0, 0, 0, 1) + entry
        box = struct.pack(">I4s", len(payload) + 8, b"sidx") + payload
        assert parse_mp4_sidx(box, sidx_end_offset=500) is None

    def test_probe_mp4_index_with_and_without_ranges(self, tmp_path: Path):
        wav = tmp_path / "src.wav"
        raw_m4a = tmp_path / "raw.m4a"
        sidx_m4a = tmp_path / "sidx.m4a"
        _make_tagged_wav(wav, seconds=12.0)
        try:
            rc, _, err = run_ffmpeg_isolated([
                "-y", "-i", str(wav), "-c:a", "aac",
                "-movflags", "frag_keyframe+empty_moov+default_base_moof",
                "-frag_duration", "2000000", str(raw_m4a),
            ])
            assert rc == 0, err
            init_r, idx_r = _inject_real_sidx_into_fmp4(raw_m4a, sidx_m4a)
            raw_bytes = sidx_m4a.read_bytes()

            def _fetch(s: int, e: int) -> Tuple[bytes, Optional[int]]:
                return raw_bytes[s:e + 1], len(raw_bytes)

            # 1) Fast path using explicit init_range + index_range
            idx_fast = probe_mp4_index(_fetch, init_range=init_r, index_range=idx_r)
            assert idx_fast is not None and idx_fast.kind == "fmp4"
            assert len(idx_fast.segments) >= 5

            # 2) Probe path without init_range / index_range
            idx_probe = probe_mp4_index(_fetch, init_range=None, index_range=None)
            assert idx_probe is not None and idx_probe.kind == "fmp4"
            assert len(idx_probe.segments) == len(idx_fast.segments)
            assert idx_probe.init_bytes == idx_fast.init_bytes
        finally:
            shutdown_persistent_worker()


class TestWebmCuesParser:
    def test_probe_webm_index_and_patch_header_on_real_webm(self, tmp_path: Path):
        wav = tmp_path / "src.wav"
        webm = tmp_path / "src.webm"
        _make_tagged_wav(wav, seconds=14.0)
        try:
            rc, _, err = run_ffmpeg_isolated([
                "-y", "-i", str(wav), "-c:a", "libopus",
                "-cluster_time_limit", "2000", str(webm),
            ])
            assert rc == 0, err
            raw_bytes = webm.read_bytes()

            def _fetch(s: int, e: int) -> Tuple[bytes, Optional[int]]:
                return raw_bytes[s:e + 1], len(raw_bytes)

            c_idx = probe_webm_index(_fetch, init_range=None, index_range=None, duration_sec=14.0)
            assert c_idx is not None and c_idx.kind == "webm"
            assert len(c_idx.segments) >= 5
            assert c_idx.total_size == len(raw_bytes)

            # Build a sliced WebM covering [6.0, 9.0] and verify _ffmpeg.pyd decodes 880 Hz!
            ranges = select_byte_ranges_for_intervals(
                c_idx.segments, [(6.2, 8.8)], c_idx.total_size, len(c_idx.init_bytes),
                min_savings_bytes=0,
            )
            assert ranges is not None
            sliced = bytearray(c_idx.init_bytes)
            for b0, b1 in ranges:
                sliced.extend(raw_bytes[b0:b1 + 1])
            assert len(sliced) < len(raw_bytes) * 0.6

            sliced_p = tmp_path / "sliced.webm"
            sliced_p.write_bytes(bytes(sliced))
            out_opus = tmp_path / "cut.opus"
            rc2, _, err2 = run_ffmpeg_isolated([
                "-y", "-seek_timestamp", "1", "-ss", "6.200", "-t", "2.600",
                "-i", str(sliced_p), "-vn", "-c:a", "copy", "-avoid_negative_ts", "make_zero",
                str(out_opus),
            ])
            assert rc2 == 0, err2
            dec_wav = tmp_path / "dec.wav"
            rc3, _, _ = run_ffmpeg_isolated(["-y", "-i", str(out_opus), str(dec_wav)])
            assert rc3 == 0
            freq, dur = _measure_wav_freq_and_dur(dec_wav)
            assert 2.4 <= dur <= 2.9
            assert abs(freq - 880.0) < 25.0
        finally:
            shutdown_persistent_worker()


class TestPlannerChaptersVttAndScraper:
    def test_select_byte_ranges_padding_merge_and_threshold(self):
        # 10 segments of 10s and 1 MB each (total 10 MB)
        segs = [
            MediaSegment(i * 10.0, (i + 1) * 10.0, 1000 + i * 1_000_000, 1000 + (i + 1) * 1_000_000 - 1)
            for i in range(10)
        ]
        # Single short slice at [32.0, 35.0] -> only segment 3
        r1 = select_byte_ranges_for_intervals(segs, [(32.0, 35.0)], total_size=10_001_000, init_len=1000)
        assert r1 == [(segs[3].byte_start, segs[3].byte_end)]

        # Disjoint SponsorBlock slices [12.0, 15.0] and [72.0, 75.0] -> two separate byte ranges
        r2 = select_byte_ranges_for_intervals(segs, [(12.0, 15.0), (72.0, 75.0)], total_size=10_001_000, init_len=1000)
        assert r2 == [
            (segs[1].byte_start, segs[1].byte_end),
            (segs[7].byte_start, segs[7].byte_end),
        ]

        # Nearly full video [1.0, 99.0] -> exceeds 85% ratio -> returns None (full download)
        assert select_byte_ranges_for_intervals(segs, [(1.0, 99.0)], total_size=10_001_000, init_len=1000) is None

    def test_adjust_chapters_and_trim_vtt(self, tmp_path: Path):
        chapters = [
            {"title": "Intro", "start_time": 0.0, "end_time": 10.0},
            {"title": "Main", "start_time": 10.0, "end_time": 50.0},
            {"title": "Sponsor", "start_time": 50.0, "end_time": 70.0},
            {"title": "Outro", "start_time": 70.0, "end_time": 100.0},
        ]
        # Kept: [20..50] + [70..90] (Sponsor cut out)
        adj = adjust_chapters_for_intervals(chapters, [(20.0, 50.0), (70.0, 90.0)])
        assert adj == [
            {"title": "Main", "start_time": 0.0, "end_time": 30.0},
            {"title": "Outro", "start_time": 30.0, "end_time": 50.0},
        ]

        vtt = tmp_path / "subs.vtt"
        vtt.write_text(
            "WEBVTT\n\n"
            "00:00:02.000 --> 00:00:05.000\nSkipped intro\n\n"
            "00:00:25.000 --> 00:00:30.000\nMain cue\n\n"
            "00:01:00.000 --> 00:01:05.000\nSponsor cue\n\n"
            "00:01:15.000 --> 00:01:20.000\nOutro cue\n",
            encoding="utf-8",
        )
        ok = trim_vtt_file_for_intervals(vtt, [(20.0, 50.0), (70.0, 90.0)])
        assert ok is True
        res = vtt.read_text(encoding="utf-8")
        assert "Skipped intro" not in res
        assert "Sponsor cue" not in res
        assert "00:00:05.000 --> 00:00:10.000\nMain cue" in res
        assert "00:00:35.000 --> 00:00:40.000\nOutro cue" in res

    def test_scraper_preserves_init_and_index_ranges(self):
        scraper = YouTubeScraper()
        raw_fmts = [
            {
                "itag": 137,
                "url": "https://example.com/v137",
                "mimeType": 'video/mp4; codecs="avc1.640028"',
                "width": 1920,
                "height": 1080,
                "fps": 60,
                "bitrate": 4500000,
                "contentLength": "1300000000",
                "initRange": {"start": "0", "end": "740"},
                "indexRange": {"start": "741", "end": "4120"},
            },
            {
                "itag": 251,
                "url": "https://example.com/a251",
                "mimeType": 'audio/webm; codecs="opus"',
                "bitrate": 160000,
                "contentLength": "50000000",
                "initRange": {"start": "0", "end": "280"},
                "indexRange": {"start": "281", "end": "2400"},
            },
        ]
        parsed = scraper._parse_formats(raw_fmts)
        assert len(parsed) == 2
        assert parsed[0].init_range == (0, 740)
        assert parsed[0].index_range == (741, 4120)
        assert parsed[1].init_range == (0, 280)
        assert parsed[1].index_range == (281, 2400)

        # Round-trip through to_dict / from_dict and to_ytdlp_format_dict
        rt = StreamFormat.from_dict(parsed[0].to_dict())
        assert rt.init_range == (0, 740)
        assert rt.index_range == (741, 4120)
        ydl_d = rt.to_ytdlp_format_dict()
        assert ydl_d["init_range"] == [0, 740]
        assert ydl_d["index_range"] == [741, 4120]


# ---------------------------------------------------------------------------
# 2. End-to-End Real HTTP Range + _ffmpeg.pyd + Downloader Integration Tests
# ---------------------------------------------------------------------------

class TestEndToEndHttpRangeDownload:
    @staticmethod
    def _build_fixture_media(tmp_path: Path) -> Dict[str, object]:
        wav = tmp_path / "src.wav"
        _make_tagged_wav(wav, seconds=20.0, sample_rate=48000)

        img = tmp_path / "frame.jpg"
        # Textured 640x360 JPEG (~20 KB/frame -> ~1 MB for 20s @ 5fps) so segments exceed probe/gap sizes
        w_img, h_img = 640, 360
        px = bytearray(w_img * h_img * 3)
        for y in range(h_img):
            row_off = y * w_img * 3
            for x in range(w_img):
                idx = row_off + x * 3
                px[idx] = (x * 7 + y * 13) & 0xFF
                px[idx + 1] = ((x ^ y) * 11) & 0xFF
                px[idx + 2] = (x * 3 + y * 19 + ((x * y) & 0x3F)) & 0xFF
        Image.frombytes("RGB", (w_img, h_img), bytes(px)).save(img, "JPEG", quality=92)
        thumb_webp = tmp_path / "thumb.webp"
        Image.new("RGB", (320, 180), color=(200, 90, 40)).save(thumb_webp, "WEBP")

        raw_v = tmp_path / "raw_v.mp4"
        rc, _, err = run_ffmpeg_isolated([
            "-y", "-loop", "1", "-framerate", "5", "-i", str(img), "-t", "20",
            "-c:v", "mjpeg", "-movflags", "empty_moov+default_base_moof",
            "-frag_duration", "2000000", str(raw_v),
        ])
        assert rc == 0, err
        v_sidx = tmp_path / "v_sidx.mp4"
        v_init_r, v_idx_r = _inject_real_sidx_into_fmp4(raw_v, v_sidx)

        raw_a = tmp_path / "raw_a.m4a"
        rc, _, err = run_ffmpeg_isolated([
            "-y", "-i", str(wav), "-c:a", "aac", "-b:a", "192k",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof",
            "-frag_duration", "2000000", str(raw_a),
        ])
        assert rc == 0, err
        a_sidx = tmp_path / "a_sidx.m4a"
        a_init_r, a_idx_r = _inject_real_sidx_into_fmp4(raw_a, a_sidx)

        a_webm = tmp_path / "a.webm"
        rc, _, err = run_ffmpeg_isolated([
            "-y", "-i", str(wav), "-c:a", "libopus", "-b:a", "160k",
            "-cluster_time_limit", "2000", str(a_webm),
        ])
        assert rc == 0, err

        return {
            "v_sidx": v_sidx, "v_init_r": v_init_r, "v_idx_r": v_idx_r,
            "a_sidx": a_sidx, "a_init_r": a_init_r, "a_idx_r": a_idx_r,
            "a_webm": a_webm, "thumb_webp": thumb_webp,
        }

    def test_video_single_trim_downloads_only_segment_bytes_and_preserves_sync(self, tmp_path: Path, monkeypatch):
        from mutagen.mp4 import MP4
        import downloader.range_downloader as rd_mod

        monkeypatch.setattr(rd_mod, "DEFAULT_MIN_SAVINGS_BYTES", 0)
        fx = self._build_fixture_media(tmp_path)
        out_dir = tmp_path / "out_video"
        out_dir.mkdir()

        try:
            with _RangeTestServer({
                "v.mp4": fx["v_sidx"],
                "a.m4a": fx["a_sidx"],
                "thumb.webp": fx["thumb_webp"],
            }) as srv:
                meta = {
                    "id": "rng_vid_1",
                    "title": "Range Trim Single",
                    "uploader": "TestChannel",
                    "duration": 20.0,
                    "thumbnail": srv.url("thumb.webp"),
                    "webpage_url": "https://example.com/watch?v=rng_vid_1",
                    "extractor": "youtube",
                    "extractor_key": "Youtube",
                    "chapters": [
                        {"title": "Before", "start_time": 0.0, "end_time": 6.0},
                        {"title": "Target", "start_time": 6.0, "end_time": 9.0},
                        {"title": "After", "start_time": 9.0, "end_time": 20.0},
                    ],
                    "formats": [
                        {
                            "format_id": "137",
                            "url": srv.url("v.mp4"),
                            "ext": "mp4",
                            "protocol": "http",
                            "vcodec": "mjpeg",
                            "acodec": "none",
                            "height": 1080,
                            "filesize": fx["v_sidx"].stat().st_size,
                            "init_range": list(fx["v_init_r"]),
                            "index_range": list(fx["v_idx_r"]),
                        },
                        {
                            "format_id": "140",
                            "url": srv.url("a.m4a"),
                            "ext": "m4a",
                            "protocol": "http",
                            "vcodec": "none",
                            "acodec": "mp4a.40.2",
                            "abr": 192,
                            "filesize": fx["a_sidx"].stat().st_size,
                            "init_range": list(fx["a_init_r"]),
                            "index_range": list(fx["a_idx_r"]),
                        },
                    ],
                }

                dl = Downloader(config={
                    "embed_thumbnail": True,
                    "embed_metadata": True,
                    "download_subs": False,
                    "default_video_format": "mp4",
                    "video_audio_codec_mp4": "copy",
                    "allow_direct_youtube": True,
                })
                res = dl.download(
                    url="https://example.com/watch?v=rng_vid_1",
                    output_dir=str(out_dir),
                    format_id="137+140",
                    metadata=meta,
                    trim_start=6.2,
                    trim_end=8.8,
                )
                assert res.success is True, res.error_message
                final_p = Path(res.final_filepath)
                assert final_p.is_file()

                # Verify ONLY a small fraction of full file was transferred over HTTP!
                v_full = fx["v_sidx"].stat().st_size
                a_full = fx["a_sidx"].stat().st_size
                assert srv.bytes_served["v.mp4"] < v_full * 0.55, (
                    f"Expected partial video download, served {srv.bytes_served['v.mp4']}/{v_full}"
                )
                assert srv.bytes_served["a.m4a"] < a_full * 0.55, (
                    f"Expected partial audio download, served {srv.bytes_served['a.m4a']}/{a_full}"
                )

                # Verify exact duration, start=0, and 880 Hz audio from [6.2..8.8]
                dur, start = _probe_media_duration_and_start(final_p)
                assert abs(start) < 0.1
                assert 2.3 <= dur <= 3.1

                dec_wav = tmp_path / "out_dec.wav"
                rc, _, err = run_ffmpeg_isolated(["-y", "-i", str(final_p), "-vn", str(dec_wav)])
                assert rc == 0, err
                freq, _ = _measure_wav_freq_and_dur(dec_wav)
                assert abs(freq - 880.0) < 25.0, f"Expected 880 Hz marker tone, got {freq:.1f} Hz"

                # Verify metadata & cover survived one-pass range finalizer
                tags = MP4(str(final_p))
                assert tags.get("\xa9nam") == ["Range Trim Single"]
                assert "covr" in tags and len(tags["covr"]) == 1
        finally:
            shutdown_persistent_worker()

    def test_video_sponsorblock_multi_cut_skips_middle_over_http(self, tmp_path: Path, monkeypatch):
        import downloader.range_downloader as rd_mod

        monkeypatch.setattr(rd_mod, "DEFAULT_MIN_SAVINGS_BYTES", 0)
        fx = self._build_fixture_media(tmp_path)
        out_dir = tmp_path / "out_sb"
        out_dir.mkdir()

        try:
            with _RangeTestServer({
                "v.mp4": fx["v_sidx"],
                "a.webm": fx["a_webm"],
            }) as srv:
                # Omit init_range/index_range intentionally to exercise 32 KB auto-probe on BOTH fMP4 and WebM!
                meta = {
                    "id": "rng_sb_1",
                    "title": "Range SponsorBlock Cut",
                    "uploader": "TestChannel",
                    "duration": 20.0,
                    "webpage_url": "https://example.com/watch?v=rng_sb_1",
                    "extractor": "youtube",
                    "extractor_key": "Youtube",
                    "formats": [
                        {
                            "format_id": "137",
                            "url": srv.url("v.mp4"),
                            "ext": "mp4",
                            "protocol": "http",
                            "vcodec": "mjpeg",
                            "acodec": "none",
                            "height": 1080,
                            "filesize": fx["v_sidx"].stat().st_size,
                        },
                        {
                            "format_id": "251",
                            "url": srv.url("a.webm"),
                            "ext": "webm",
                            "protocol": "http",
                            "vcodec": "none",
                            "acodec": "opus",
                            "abr": 160,
                            "filesize": fx["a_webm"].stat().st_size,
                        },
                    ],
                }

                dl = Downloader(config={
                    "embed_thumbnail": False,
                    "embed_metadata": True,
                    "download_subs": False,
                    "default_video_format": "mp4",
                    "video_audio_codec_mp4": "aac",
                    "allow_direct_youtube": True,
                })
                # Keep [6.2..8.8] (880 Hz) + [14.2..16.8] (660 Hz), cut [8.8..14.2] (SponsorBlock)
                res = dl.download(
                    url="https://example.com/watch?v=rng_sb_1",
                    output_dir=str(out_dir),
                    format_id="137+251",
                    metadata=meta,
                    trim_start=6.2,
                    trim_end=16.8,
                    cut_segments=[(8.8, 14.2)],
                )
                assert res.success is True, res.error_message
                final_p = Path(res.final_filepath)
                assert final_p.is_file()

                # Middle [9..14s] was NOT downloaded over HTTP!
                assert srv.bytes_served["v.mp4"] < fx["v_sidx"].stat().st_size * 0.70
                assert srv.bytes_served["a.webm"] < fx["a_webm"].stat().st_size * 0.80

                dec_wav = tmp_path / "sb_dec.wav"
                rc, _, err = run_ffmpeg_isolated(["-y", "-i", str(final_p), "-vn", str(dec_wav)])
                assert rc == 0, err
                f_first, tot_dur = _measure_wav_freq_and_dur(dec_wav, 0.1, 0.4)
                f_second, _ = _measure_wav_freq_and_dur(dec_wav, 0.6, 0.9)
                assert 4.6 <= tot_dur <= 6.2
                assert abs(f_first - 880.0) < 30.0, f"First half expected 880 Hz, got {f_first:.1f} Hz"
                assert abs(f_second - 660.0) < 30.0, f"Second half expected 660 Hz, got {f_second:.1f} Hz"
        finally:
            shutdown_persistent_worker()

    def test_audio_only_webm_to_mp3_and_fallback_when_no_range_support(self, tmp_path: Path, monkeypatch):
        import downloader.range_downloader as rd_mod

        monkeypatch.setattr(rd_mod, "DEFAULT_MIN_SAVINGS_BYTES", 0)
        fx = self._build_fixture_media(tmp_path)

        try:
            # 1) Range-capable server: WebM -> MP3 trims & transcodes ONLY segment bytes!
            out_mp3_dir = tmp_path / "out_mp3"
            out_mp3_dir.mkdir()
            with _RangeTestServer({"a.webm": fx["a_webm"]}, support_range=True) as srv:
                meta = {
                    "id": "rng_aud_1",
                    "title": "Range Audio MP3",
                    "uploader": "Artist",
                    "duration": 20.0,
                    "webpage_url": "https://example.com/watch?v=rng_aud_1",
                    "extractor": "youtube",
                    "extractor_key": "Youtube",
                    "formats": [{
                        "format_id": "251",
                        "url": srv.url("a.webm"),
                        "ext": "webm",
                        "protocol": "http",
                        "vcodec": "none",
                        "acodec": "opus",
                        "abr": 160,
                        "filesize": fx["a_webm"].stat().st_size,
                    }],
                }
                dl = Downloader(config={
                    "embed_thumbnail": False,
                    "embed_metadata": True,
                    "default_audio_format": "mp3",
                    "mp3_quality": "best",
                    "allow_direct_youtube": True,
                })
                res = dl.download(
                    url="https://example.com/watch?v=rng_aud_1",
                    output_dir=str(out_mp3_dir),
                    format_id="251",
                    audio_only=True,
                    audio_format="mp3",
                    metadata=meta,
                    trim_start=6.2,
                    trim_end=8.8,
                )
                assert res.success is True, res.error_message
                final_mp3 = Path(res.final_filepath)
                assert final_mp3.suffix.lower() == ".mp3"
                assert srv.bytes_served["a.webm"] < fx["a_webm"].stat().st_size * 0.55

                w = tmp_path / "mp3_dec.wav"
                rc, _, _ = run_ffmpeg_isolated(["-y", "-i", str(final_mp3), str(w)])
                assert rc == 0
                freq, dur = _measure_wav_freq_and_dur(w)
                assert 2.3 <= dur <= 3.0
                assert abs(freq - 880.0) < 25.0

            # 2) Server returning 200 OK (no Range support): cleanly falls back to full HttpFD + media_cutter!
            out_fb_dir = tmp_path / "out_fb"
            out_fb_dir.mkdir()
            with _RangeTestServer({"a.m4a": fx["a_sidx"]}, support_range=False) as srv_no_range:
                meta_fb = {
                    "id": "rng_fb_1",
                    "title": "Fallback Audio M4A",
                    "uploader": "Artist",
                    "duration": 20.0,
                    "webpage_url": "https://example.com/watch?v=rng_fb_1",
                    "extractor": "youtube",
                    "extractor_key": "Youtube",
                    "formats": [{
                        "format_id": "140",
                        "url": srv_no_range.url("a.m4a"),
                        "ext": "m4a",
                        "protocol": "http",
                        "vcodec": "none",
                        "acodec": "mp4a.40.2",
                        "abr": 192,
                        "filesize": fx["a_sidx"].stat().st_size,
                    }],
                }
                dl_fb = Downloader(config={
                    "embed_thumbnail": False,
                    "embed_metadata": True,
                    "default_audio_format": "m4a",
                    "allow_direct_youtube": True,
                })
                res_fb = dl_fb.download(
                    url="https://example.com/watch?v=rng_fb_1",
                    output_dir=str(out_fb_dir),
                    format_id="140",
                    audio_only=True,
                    audio_format="m4a",
                    metadata=meta_fb,
                    trim_start=6.2,
                    trim_end=8.8,
                )
                assert res_fb.success is True, res_fb.error_message
                w_fb = tmp_path / "fb_dec.wav"
                rc, _, _ = run_ffmpeg_isolated(["-y", "-i", str(res_fb.final_filepath), str(w_fb)])
                assert rc == 0
                freq_fb, dur_fb = _measure_wav_freq_and_dur(w_fb)
                assert 2.3 <= dur_fb <= 3.1
                assert abs(freq_fb - 880.0) < 25.0
        finally:
            shutdown_persistent_worker()
