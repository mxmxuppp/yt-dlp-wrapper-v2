# -*- coding: utf-8 -*-
"""
downloader/audio_pipeline.py
RAM-first, multi-core, gapless audio transcoding & streaming pipeline:
- Inspects available system RAM via Win32 GlobalMemoryStatusEx; keeps intermediate
  buffers in RAM (via Windows Named Pipes to isolated _ffmpeg.pyd workers) when
  within safe memory budget, automatically falling back to disk staging otherwise.
- Fast pure-Python Goertzel spectral analyzer (< 5 ms, zero numpy) to estimate real
  high-frequency content of decoded PCM before MP3 encoding so LAME preserves full
  audible bandwidth without wasting bits on empty high frequencies.
- Exact 1152-sample frame-aligned parallel MP3 chunk encoding with 2-frame MDCT
  pre-roll overlap, -reservoir 0, gapless frame assembly, and spec-compliant Xing/LAME header.
- Hybrid streaming / RAM download pipeline for single direct audio streams (overlaps
  HTTP download with transcode on slow links or low-core CPUs, and switches to RAM
  multi-core encoding for longer tracks on multi-core CPUs).
"""

from __future__ import annotations

import array
import base64
import ctypes
import io
import logging
import math
import os
import re
import struct
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.config import get_mp3_lame_args, get_mp3_preset, normalize_mp3_quality
from downloader.ffmpeg_worker import (
    get_worker_pool_size,
    prewarm_ffmpeg_pool,
    run_ffmpeg_isolated,
)
from downloader.models import DownloadCancelledError

logger = logging.getLogger("downloader.audio_pipeline")

# Maximum RAM used for in-memory audio staging (capped at both 256 MB and 20% of free RAM)
MAX_RAM_PIPELINE_BYTES: int = 256 * 1024 * 1024
RAM_FREE_FRACTION: float = 0.20

# Minimum track duration (seconds) to engage multi-core MP3 chunking
MIN_PARALLEL_DURATION_SEC: float = 35.0
MP3_SAMPLES_PER_FRAME: int = 1152
MP3_PREROLL_FRAMES: int = 2
MP3_DEFAULT_ENC_DELAY: int = 576

try:
    import win32file
    import win32pipe
    _WIN32_PIPE_AVAILABLE = True
except Exception:
    _WIN32_PIPE_AVAILABLE = False


# ---------------------------------------------------------------------------
# 1. System RAM Budget Detection (Zero external dependencies)
# ---------------------------------------------------------------------------

class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def get_available_ram_bytes() -> int:
    """Returns currently available physical RAM in bytes on Windows (0 on failure)."""
    if os.name != "nt":
        return 0
    try:
        stat = _MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return int(stat.ullAvailPhys)
    except Exception:
        pass
    return 0


def get_ram_budget_bytes() -> int:
    """Returns safe RAM budget for in-memory audio processing (<= 256 MB and <= 20% free RAM)."""
    avail = get_available_ram_bytes()
    if avail <= 0:
        return 0
    return min(MAX_RAM_PIPELINE_BYTES, int(avail * RAM_FREE_FRACTION))


def can_use_ram(estimated_bytes: int) -> bool:
    """True if Windows Named Pipes are available and estimated working set fits safe RAM budget."""
    if not _WIN32_PIPE_AVAILABLE or estimated_bytes <= 0:
        return False
    budget = get_ram_budget_bytes()
    return budget > 0 and estimated_bytes <= budget


# ---------------------------------------------------------------------------
# 2. Pure-Python Goertzel Spectral High-Frequency Estimator (< 5 ms, no numpy)
# ---------------------------------------------------------------------------

_GOERTZEL_WIN_LEN: int = 256
_HANN_WINDOW: Tuple[float, ...] = tuple(
    0.5 * (1.0 - math.cos((2.0 * math.pi * i) / (_GOERTZEL_WIN_LEN - 1)))
    for i in range(_GOERTZEL_WIN_LEN)
)


def _goertzel_power(samples: List[float], target_hz: float, sample_rate: int) -> float:
    n = len(samples)
    if n == 0 or target_hz >= sample_rate * 0.49:
        return 0.0
    k = int(0.5 + (n * target_hz) / sample_rate)
    omega = (2.0 * math.pi * k) / n
    coeff = 2.0 * math.cos(omega)
    s_prev = 0.0
    s_prev2 = 0.0
    for x in samples:
        s = x + coeff * s_prev - s_prev2
        s_prev2 = s_prev
        s_prev = s
    power = s_prev2 * s_prev2 + s_prev * s_prev - coeff * s_prev * s_prev2
    return max(0.0, power)


def estimate_pcm_max_freq_hz(
    pcm_bytes: bytes,
    sample_rate: int = 48000,
    channels: int = 2,
    ceiling_hz: int = 20000,
    floor_hz: int = 14000,
) -> int:
    """
    Samples up to 10 Hann-windowed 256-sample blocks across a 16-bit LE PCM buffer
    and estimates the highest audible frequency band containing meaningful energy.
    Runs in ~3-5 ms in pure Python without numpy.
    """
    bytes_per_sample_frame = channels * 2
    total_sample_frames = len(pcm_bytes) // bytes_per_sample_frame
    win_len = _GOERTZEL_WIN_LEN
    if total_sample_frames < win_len * 4 or sample_rate < 32000:
        return ceiling_hz

    ref_freqs = (1000, 2500, 5000)
    probe_freqs = [f for f in (13500, 15000, 16500, 17500, 18500, 19500, 20000) if f < sample_rate * 0.48 and f <= ceiling_hz + 500]
    if not probe_freqs:
        return ceiling_hz

    band_peaks = {f: 0.0 for f in probe_freqs}
    ref_peak = 0.0
    num_windows = 10

    for i in range(num_windows):
        frac = 0.08 + (0.84 * i) / max(1, num_windows - 1)
        start_sf = int(total_sample_frames * frac)
        start_sf = min(start_sf, total_sample_frames - win_len)
        byte_off = start_sf * bytes_per_sample_frame
        raw_slice = pcm_bytes[byte_off : byte_off + win_len * bytes_per_sample_frame]
        arr = array.array("h")
        arr.frombytes(raw_slice)
        mono_raw = arr[0::channels] if channels > 1 else arr
        # Hann window suppresses rectangular sidelobes below -65 dB
        windowed = [mono_raw[j] * _HANN_WINDOW[j] for j in range(win_len)]

        # Skip silent windows
        energy_ref = 0.0
        for rf in ref_freqs:
            energy_ref += _goertzel_power(windowed, rf, sample_rate)
        if energy_ref < 1e7:
            continue
        if energy_ref > ref_peak:
            ref_peak = energy_ref

        for pf in probe_freqs:
            p = _goertzel_power(windowed, pf, sample_rate)
            if p > band_peaks[pf]:
                band_peaks[pf] = p

    if ref_peak <= 0.0:
        return ceiling_hz

    # Threshold: -55 dB relative to peak mid-band reference energy
    threshold = ref_peak * 3.16e-6
    detected = floor_hz
    for pf in probe_freqs:
        if band_peaks[pf] >= threshold:
            detected = pf

    # Add 800 Hz guard band so we never slice into real harmonic content
    return max(floor_hz, min(ceiling_hz, detected + 800))


# ---------------------------------------------------------------------------
# 3. Windows Named Pipe Bridge to Isolated _ffmpeg.pyd Workers (Zero Disk I/O)
# ---------------------------------------------------------------------------

def _poke_pipe(pipe_name: str, mode: str) -> None:
    """Wakes a thread blocked inside ConnectNamedPipe if FFmpeg exited before opening it."""
    try:
        with open(pipe_name, mode):
            pass
    except Exception:
        pass


def run_ffmpeg_with_pipes(
    cmd_builder: Callable[[Optional[str], Optional[str]], List[str]],
    input_bytes: Optional[bytes] = None,
    input_iter: Optional[Any] = None,
    capture_output: bool = False,
    timeout: float = 600.0,
    cancel_event: Optional[threading.Event] = None,
) -> Tuple[int, bytes, str]:
    """
    Runs an isolated _ffmpeg.pyd command using Windows Named Pipes for zero-disk I/O.
    - If input_bytes or input_iter is provided, creates an outbound Named Pipe and passes
      'file:\\\\.\\pipe\\...' as in_pipe_arg to cmd_builder(in_pipe_arg, out_pipe_arg).
    - If capture_output is True, creates an inbound Named Pipe and returns the captured bytes.
    """
    if not _WIN32_PIPE_AVAILABLE:
        raise RuntimeError("win32pipe is unavailable")

    uid = f"{os.getpid()}_{uuid.uuid4().hex[:12]}"
    in_pipe_name = rf"\\.\pipe\ytdlp_in_{uid}" if (input_bytes is not None or input_iter is not None) else None
    out_pipe_name = rf"\\.\pipe\ytdlp_out_{uid}" if capture_output else None

    stop_ev = threading.Event()
    feeder_thread: Optional[threading.Thread] = None
    reader_thread: Optional[threading.Thread] = None
    out_chunks: List[bytes] = []
    pipe_errors: List[str] = []

    if in_pipe_name is not None:
        h_in = win32pipe.CreateNamedPipe(
            in_pipe_name,
            win32pipe.PIPE_ACCESS_OUTBOUND,
            win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_WAIT,
            1,
            262144,
            262144,
            0,
            None,
        )

        def _feed() -> None:
            try:
                win32pipe.ConnectNamedPipe(h_in, None)
                if stop_ev.is_set():
                    return
                if input_bytes is not None:
                    mv = memoryview(input_bytes)
                    pos = 0
                    total = len(mv)
                    while pos < total:
                        if stop_ev.is_set() or (cancel_event and cancel_event.is_set()):
                            break
                        _, written = win32file.WriteFile(h_in, mv[pos : pos + 65536])
                        pos += written
                elif input_iter is not None:
                    for chunk in input_iter:
                        if stop_ev.is_set() or (cancel_event and cancel_event.is_set()):
                            break
                        if not chunk:
                            continue
                        mv = memoryview(chunk)
                        pos = 0
                        total = len(mv)
                        while pos < total:
                            if stop_ev.is_set() or (cancel_event and cancel_event.is_set()):
                                break
                            _, written = win32file.WriteFile(h_in, mv[pos : pos + 65536])
                            pos += written
            except Exception as exc:
                if not stop_ev.is_set():
                    pipe_errors.append(f"in_pipe: {exc}")
            finally:
                try:
                    win32file.CloseHandle(h_in)
                except Exception:
                    pass

        feeder_thread = threading.Thread(target=_feed, name=f"PipeFeed_{uid[:6]}", daemon=True)
        feeder_thread.start()

    if out_pipe_name is not None:
        h_out = win32pipe.CreateNamedPipe(
            out_pipe_name,
            win32pipe.PIPE_ACCESS_INBOUND,
            win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_WAIT,
            1,
            262144,
            262144,
            0,
            None,
        )

        def _read() -> None:
            try:
                win32pipe.ConnectNamedPipe(h_out, None)
                if stop_ev.is_set():
                    return
                while True:
                    if cancel_event and cancel_event.is_set():
                        break
                    _, buf = win32file.ReadFile(h_out, 65536)
                    if not buf:
                        break
                    out_chunks.append(buf)
            except Exception as exc:
                # ERROR_BROKEN_PIPE (109) is normal EOF when FFmpeg closes output pipe
                if not stop_ev.is_set() and getattr(exc, "winerror", None) != 109:
                    pipe_errors.append(f"out_pipe: {exc}")
            finally:
                try:
                    win32file.CloseHandle(h_out)
                except Exception:
                    pass

        reader_thread = threading.Thread(target=_read, name=f"PipeRead_{uid[:6]}", daemon=True)
        reader_thread.start()

    in_arg = f"file:{in_pipe_name}" if in_pipe_name else None
    out_arg = f"file:{out_pipe_name}" if out_pipe_name else None
    cmd = cmd_builder(in_arg, out_arg)

    try:
        rc, _, stderr = run_ffmpeg_isolated(cmd, timeout=timeout)
    finally:
        stop_ev.set()
        if feeder_thread is not None and feeder_thread.is_alive():
            _poke_pipe(in_pipe_name, "rb")  # type: ignore[arg-type]
            feeder_thread.join(timeout=2.0)
        if reader_thread is not None:
            reader_thread.join(timeout=2.0)
            if reader_thread.is_alive():
                _poke_pipe(out_pipe_name, "wb")  # type: ignore[arg-type]
                reader_thread.join(timeout=2.0)

    out_bytes = b"".join(out_chunks) if capture_output else b""
    if pipe_errors and rc == 0:
        logger.debug("Pipe warnings: %s", "; ".join(pipe_errors))
    return rc, out_bytes, stderr


# ---------------------------------------------------------------------------
# 4. MPEG-1 Layer III Frame Parser & Spec-Compliant Xing/LAME Header Builder
# ---------------------------------------------------------------------------

_MPEG1_L3_BITRATES = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
_MPEG2_L3_BITRATES = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)
_SAMPLE_RATES = {
    3: (44100, 48000, 32000),  # MPEG-1
    2: (22050, 24000, 16000),  # MPEG-2
    0: (11025, 12000, 8000),   # MPEG-2.5
}


def _parse_mp3_frames(data: bytes) -> Tuple[List[bytes], Optional[Tuple[int, int, int]]]:
    """
    Splits raw MP3 byte stream into audio frames (stripping any ID3v2 header and Xing/Info frames).
    Returns (audio_frames, (version_id, sample_rate_idx, channel_mode)).
    """
    n = len(data)
    pos = 0

    # Skip leading ID3v2 tag if present
    if n >= 10 and data[:3] == b"ID3":
        tag_sz = (
            ((data[6] & 0x7F) << 21)
            | ((data[7] & 0x7F) << 14)
            | ((data[8] & 0x7F) << 7)
            | (data[9] & 0x7F)
        )
        pos = 10 + tag_sz

    frames: List[bytes] = []
    meta: Optional[Tuple[int, int, int]] = None

    while pos + 4 <= n:
        b0 = data[pos]
        if b0 != 0xFF:
            pos += 1
            continue
        b1 = data[pos + 1]
        if (b1 & 0xE0) != 0xE0:
            pos += 1
            continue
        version_id = (b1 >> 3) & 0x03
        layer = (b1 >> 1) & 0x03
        if version_id == 1 or layer != 1:  # Layer III only
            pos += 1
            continue

        b2 = data[pos + 2]
        br_idx = (b2 >> 4) & 0x0F
        sr_idx = (b2 >> 2) & 0x03
        pad = (b2 >> 1) & 0x01
        if br_idx == 0 or br_idx == 15 or sr_idx == 3:
            pos += 1
            continue

        sr = _SAMPLE_RATES[version_id][sr_idx]
        if version_id == 3:
            br = _MPEG1_L3_BITRATES[br_idx]
            frame_len = (144000 * br) // sr + pad
        else:
            br = _MPEG2_L3_BITRATES[br_idx]
            frame_len = (72000 * br) // sr + pad

        if frame_len < 24 or pos + frame_len > n:
            break

        frame = data[pos : pos + frame_len]
        b3 = data[pos + 3]
        ch_mode = (b3 >> 6) & 0x03
        if meta is None:
            meta = (version_id, sr_idx, ch_mode)

        # Skip Xing / Info header frame (we build a single unified one for the merged stream)
        if not frames and (b"Xing" in frame[:64] or b"Info" in frame[:64]):
            pos += frame_len
            continue

        frames.append(frame)
        pos += frame_len

    return frames, meta


def _build_xing_header_frame(
    version_id: int,
    sr_idx: int,
    ch_mode: int,
    audio_frames: List[bytes],
    enc_delay: int = MP3_DEFAULT_ENC_DELAY,
    enc_padding: int = 0,
) -> bytes:
    """
    Builds a valid MPEG Layer III Xing + LAME VBR header frame with exact
    frame count, total byte size, 100-entry seek TOC, and gapless delay/padding.
    """
    sr = _SAMPLE_RATES[version_id][sr_idx]
    # Pick 128 kbps for MPEG-1 (384..417 bytes) or 64 kbps for MPEG-2 (192..208 bytes) — plenty of room for Xing+LAME
    if version_id == 3:
        br_idx = 9  # 128 kbps
        frame_len = (144000 * 128) // sr
        xing_offset = 4 + (17 if ch_mode == 3 else 32)
    else:
        br_idx = 8  # 64 kbps
        frame_len = (72000 * 64) // sr
        xing_offset = 4 + (9 if ch_mode == 3 else 17)

    buf = bytearray(frame_len)
    # 4-byte MPEG frame header (no CRC protection bit set = 1)
    buf[0] = 0xFF
    buf[1] = 0xE0 | (version_id << 3) | (1 << 1) | 0x01
    buf[2] = (br_idx << 4) | (sr_idx << 2)
    buf[3] = (ch_mode << 6) | 0x04  # original=1

    num_frames = len(audio_frames)
    audio_bytes = sum(len(f) for f in audio_frames)
    total_bytes = frame_len + audio_bytes

    # Build 100-entry seek TOC
    cum_offsets: List[int] = []
    acc = frame_len
    for f in audio_frames:
        cum_offsets.append(acc)
        acc += len(f)

    toc = bytearray(100)
    if num_frames > 0 and total_bytes > 0:
        for i in range(100):
            f_idx = min(num_frames - 1, int((i * num_frames) / 100))
            toc[i] = min(255, int((cum_offsets[f_idx] * 256) / total_bytes))

    # Xing tag: 4 ("Xing") + 4 (flags=0x07: frames|bytes|TOC) + 4 (frames) + 4 (bytes) + 100 (TOC) = 116 bytes
    struct.pack_into(">4sIII", buf, xing_offset, b"Xing", 0x00000007, num_frames, total_bytes)
    buf[xing_offset + 16 : xing_offset + 116] = toc

    # Optional LAME gapless extension right after Xing (120 bytes offset from Xing start)
    lame_off = xing_offset + 120
    if lame_off + 24 <= frame_len:
        buf[lame_off : lame_off + 9] = b"LAME3.100"
        d_clamped = max(0, min(4095, int(enc_delay)))
        p_clamped = max(0, min(4095, int(enc_padding)))
        dp = (d_clamped << 12) | p_clamped
        buf[lame_off + 21] = (dp >> 16) & 0xFF
        buf[lame_off + 22] = (dp >> 8) & 0xFF
        buf[lame_off + 23] = dp & 0xFF

    return bytes(buf)


# ---------------------------------------------------------------------------
# 5. Multi-Core Gapless MP3 Encoding (RAM-first with Disk Fallback)
# ---------------------------------------------------------------------------

def _make_wav_header(pcm_len: int, sample_rate: int = 48000, channels: int = 2) -> bytes:
    """Builds a 44-byte RIFF/WAVE PCM s16le header (slim _ffmpeg.pyd enables wav, not raw s16le)."""
    bits_per_sample = 16
    byte_rate = sample_rate * channels * (bits_per_sample // 8)
    block_align = channels * (bits_per_sample // 8)
    data_size = min(pcm_len, 0xFFFFFFFF - 36)
    riff_size = data_size + 36
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        riff_size,
        b"WAVE",
        b"fmt ",
        16,
        1,  # PCM
        channels,
        sample_rate,
        byte_rate,
        block_align,
        bits_per_sample,
        b"data",
        data_size,
    )


def _extract_pcm_from_wav(wav_bytes: bytes) -> bytes:
    """Extracts raw s16le PCM payload from a RIFF/WAVE stream (skips any INFO/LIST chunks)."""
    n = len(wav_bytes)
    if n < 44 or wav_bytes[:4] != b"RIFF" or wav_bytes[8:12] != b"WAVE":
        return wav_bytes
    pos = 12
    while pos + 8 <= n:
        cid = wav_bytes[pos : pos + 4]
        csz = struct.unpack_from("<I", wav_bytes, pos + 4)[0]
        pos += 8
        if cid == b"data":
            # On non-seekable pipes FFmpeg writes placeholder 0xFFFFFFFF/0 size -> take rest of stream
            if csz == 0 or csz >= n - pos:
                return wav_bytes[pos:]
            return wav_bytes[pos : pos + csz]
        pos += csz + (csz & 1)
    return wav_bytes[44:]


def _decode_to_pcm_ram(
    input_path: Optional[Path] = None,
    input_bytes: Optional[bytes] = None,
    sample_rate: int = 48000,
    channels: int = 2,
    cancel_event: Optional[threading.Event] = None,
) -> Optional[bytes]:
    """Decodes an audio file or in-RAM bytes to s16le PCM in RAM via Named Pipes (WAV framing)."""
    if not _WIN32_PIPE_AVAILABLE:
        return None
    if input_path is not None:
        rc, wav_raw, err = run_ffmpeg_with_pipes(
            lambda _in, out_p: [
                "-y", "-i", str(input_path), "-vn",
                "-ac", str(channels), "-ar", str(sample_rate),
                "-acodec", "pcm_s16le", "-f", "wav", out_p,  # type: ignore[list-item]
            ],
            capture_output=True,
            cancel_event=cancel_event,
        )
    elif input_bytes is not None:
        rc, wav_raw, err = run_ffmpeg_with_pipes(
            lambda in_p, out_p: [
                "-y", "-i", in_p, "-vn",  # type: ignore[list-item]
                "-ac", str(channels), "-ar", str(sample_rate),
                "-acodec", "pcm_s16le", "-f", "wav", out_p,  # type: ignore[list-item]
            ],
            input_bytes=input_bytes,
            capture_output=True,
            cancel_event=cancel_event,
        )
    else:
        return None

    if rc == 0 and wav_raw:
        return _extract_pcm_from_wav(wav_raw)
    logger.warning("RAM PCM decode failed (rc=%s): %s", rc, (err or "")[-200:])
    return None


def _encode_pcm_chunk_mp3_ram(
    pcm_chunk: bytes,
    sample_rate: int,
    channels: int,
    lame_args: List[str],
    cancel_event: Optional[threading.Event] = None,
) -> bytes:
    """Encodes a raw s16le PCM slice into MP3 bytes completely in RAM via Named Pipes."""
    wav_hdr = _make_wav_header(len(pcm_chunk), sample_rate=sample_rate, channels=channels)
    rc, mp3_bytes, err = run_ffmpeg_with_pipes(
        lambda in_p, out_p: [
            "-y",
            "-f", "wav", "-i", in_p,  # type: ignore[list-item]
            *lame_args,
            "-reservoir", "0",
            "-write_xing", "0",
            "-f", "mp3", out_p,  # type: ignore[list-item]
        ],
        input_iter=(wav_hdr, pcm_chunk),
        capture_output=True,
        cancel_event=cancel_event,
    )
    if rc != 0 or not mp3_bytes:
        raise RuntimeError(f"Chunk MP3 encode failed (rc={rc}): {(err or '')[-240:]}")
    return mp3_bytes


def encode_pcm_to_mp3_parallel_ram(
    pcm_bytes: bytes,
    mp3_quality: Any = "best",
    sample_rate: int = 48000,
    channels: int = 2,
    workers: Optional[int] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> bytes:
    """
    Encodes raw s16le PCM bytes in RAM to a gapless, spec-compliant MP3 byte buffer:
    1. Runs fast (< 5 ms) Goertzel spectral check to determine effective high-frequency cutoff.
    2. Splits PCM on exact 1152-sample MP3 frame boundaries with 2-frame MDCT pre-roll overlap.
    3. Encodes slices concurrently across isolated FFmpeg worker pool via Named Pipes.
    4. Trims warm-up/overlap frames and prepends a single accurate Xing/LAME header.
    """
    if cancel_event and cancel_event.is_set():
        raise DownloadCancelledError("Загрузка отменена")

    bytes_per_sf = channels * 2
    total_samples = len(pcm_bytes) // bytes_per_sf
    if total_samples <= 0:
        raise ValueError("Empty PCM buffer")

    duration_sec = total_samples / float(sample_rate)
    preset = get_mp3_preset(mp3_quality)
    cutoff_hz = estimate_pcm_max_freq_hz(
        pcm_bytes,
        sample_rate=sample_rate,
        channels=channels,
        ceiling_hz=int(preset["cutoff"]),
    )
    lame_args = get_mp3_lame_args(mp3_quality, cutoff_hz=cutoff_hz)

    n_workers = workers if workers is not None else get_worker_pool_size()
    # Keep single worker for short tracks or low-core CPUs
    if n_workers <= 1 or duration_sec < MIN_PARALLEL_DURATION_SEC:
        if progress_cb:
            progress_cb(0.15, f"Кодирование MP3 ({preset['label']})")
        wav_hdr = _make_wav_header(len(pcm_bytes), sample_rate=sample_rate, channels=channels)
        rc, mp3_raw, err = run_ffmpeg_with_pipes(
            lambda in_p, out_p: [
                "-y",
                "-f", "wav", "-i", in_p,  # type: ignore[list-item]
                *lame_args,
                "-write_xing", "0",
                "-f", "mp3", out_p,  # type: ignore[list-item]
            ],
            input_iter=(wav_hdr, pcm_bytes),
            capture_output=True,
            cancel_event=cancel_event,
        )
        if rc != 0 or not mp3_raw:
            raise RuntimeError(f"Single-worker RAM MP3 encode failed (rc={rc}): {(err or '')[-240:]}")
        frames, meta = _parse_mp3_frames(mp3_raw)
        if not frames or meta is None:
            return mp3_raw
        enc_pad = max(0, len(frames) * MP3_SAMPLES_PER_FRAME - total_samples - MP3_DEFAULT_ENC_DELAY)
        xing = _build_xing_header_frame(meta[0], meta[1], meta[2], frames, MP3_DEFAULT_ENC_DELAY, enc_pad)
        if progress_cb:
            progress_cb(1.0, f"Кодирование MP3 ({preset['label']}) завершено")
        return xing + b"".join(frames)

    # Frame-aligned chunk boundaries
    total_logical_frames = math.ceil(total_samples / MP3_SAMPLES_PER_FRAME)
    n_chunks = min(n_workers, max(1, total_logical_frames // 20))
    if n_chunks <= 1:
        return encode_pcm_to_mp3_parallel_ram(
            pcm_bytes, mp3_quality=mp3_quality, sample_rate=sample_rate,
            channels=channels, workers=1, progress_cb=progress_cb, cancel_event=cancel_event,
        )

    bytes_per_frame = MP3_SAMPLES_PER_FRAME * bytes_per_sf
    chunk_specs: List[Tuple[int, int, int, int]] = []  # (idx, start_f, end_f, drop_leading)
    for i in range(n_chunks):
        start_f = (i * total_logical_frames) // n_chunks
        end_f = ((i + 1) * total_logical_frames) // n_chunks
        drop_leading = MP3_PREROLL_FRAMES if i > 0 else 0
        chunk_specs.append((i, start_f, end_f, drop_leading))

    if progress_cb:
        progress_cb(0.05, f"Многопоточное кодирование MP3 ({preset['label']}, {n_chunks} потоков)")

    encoded_parts: Dict[int, bytes] = {}
    completed = 0

    def _run_chunk(spec: Tuple[int, int, int, int]) -> Tuple[int, bytes]:
        idx, start_f, end_f, drop_leading = spec
        if cancel_event and cancel_event.is_set():
            raise DownloadCancelledError("Загрузка отменена")
        slice_start_f = max(0, start_f - drop_leading)
        # Add 2 trailing frames for non-last chunks so MDCT has real lookahead samples
        is_last = (idx == n_chunks - 1)
        b_start = slice_start_f * bytes_per_frame
        if is_last:
            pcm_slice = pcm_bytes[b_start:]
        else:
            b_end = min(len(pcm_bytes), (end_f + MP3_PREROLL_FRAMES) * bytes_per_frame)
            pcm_slice = pcm_bytes[b_start:b_end]
        return idx, _encode_pcm_chunk_mp3_ram(pcm_slice, sample_rate, channels, lame_args, cancel_event=cancel_event)

    with ThreadPoolExecutor(max_workers=n_chunks, thread_name_prefix="MP3Chunk") as ex:
        futs = [ex.submit(_run_chunk, sp) for sp in chunk_specs]
        for fut in as_completed(futs):
            if cancel_event and cancel_event.is_set():
                raise DownloadCancelledError("Загрузка отменена")
            c_idx, c_bytes = fut.result()
            encoded_parts[c_idx] = c_bytes
            completed += 1
            if progress_cb:
                frac = 0.05 + 0.90 * (completed / float(n_chunks))
                progress_cb(frac, f"Кодирование MP3 ({preset['label']}): {completed}/{n_chunks}")

    # Gapless assembly: strip pre-roll + right-overlap frames from each chunk
    merged_frames: List[bytes] = []
    meta_ref: Optional[Tuple[int, int, int]] = None
    for idx, start_f, end_f, drop_leading in chunk_specs:
        frames, meta = _parse_mp3_frames(encoded_parts[idx])
        if meta_ref is None and meta is not None:
            meta_ref = meta
        is_last = (idx == n_chunks - 1)
        expected_count = end_f - start_f
        if is_last:
            kept = frames[drop_leading:]
        else:
            kept = frames[drop_leading : drop_leading + expected_count]
        merged_frames.extend(kept)

    if not merged_frames or meta_ref is None:
        raise RuntimeError("Parallel MP3 assembly produced zero valid frames")

    enc_pad = max(0, len(merged_frames) * MP3_SAMPLES_PER_FRAME - total_samples - MP3_DEFAULT_ENC_DELAY)
    xing = _build_xing_header_frame(meta_ref[0], meta_ref[1], meta_ref[2], merged_frames, MP3_DEFAULT_ENC_DELAY, enc_pad)
    if progress_cb:
        progress_cb(1.0, f"Кодирование MP3 ({preset['label']}) завершено")
    return xing + b"".join(merged_frames)


def _transcode_mp3_disk_fallback(
    input_path: Path,
    dest_path: Path,
    mp3_quality: Any = "best",
    duration_sec: Optional[float] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> bool:
    """
    Disk-based fallback when available RAM cannot hold decoded PCM (e.g. multi-hour podcasts on 4-8 GB machines).
    Uses single-pass libmp3lame with preset flags directly on disk.
    """
    if cancel_event and cancel_event.is_set():
        raise DownloadCancelledError("Загрузка отменена")
    preset = get_mp3_preset(mp3_quality)
    lame_args = get_mp3_lame_args(mp3_quality)
    if progress_cb:
        progress_cb(0.15, f"Кодирование MP3 на диске ({preset['label']})")
    cmd = ["-y", "-i", str(input_path), "-vn", *lame_args, str(dest_path)]
    rc, _, err = run_ffmpeg_isolated(cmd)
    if rc == 0 and dest_path.is_file() and dest_path.stat().st_size > 0:
        if progress_cb:
            progress_cb(1.0, f"Кодирование MP3 ({preset['label']}) завершено")
        return True
    logger.warning("Disk MP3 fallback failed (rc=%s): %s", rc, (err or "")[-240:])
    return False


def transcode_audio_file(
    input_path: Path,
    dest_path: Path,
    target_fmt: str,
    src_codec: Optional[str] = None,
    preferred_quality: Any = None,
    mp3_preset: Optional[str] = None,
    duration_sec: Optional[float] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> bool:
    """
    Unified smart audio transcoder used by FFmpegExtractAudioPP hook:
    - Stream-copy (-c:a copy) when source codec already matches target (e.g. WebM/Opus -> .opus, M4A/AAC -> .aac/.m4a).
    - Fast FLAC (-compression_level 2, 100% lossless).
    - RAM-first multi-core gapless MP3 with spectral cutoff analysis, falling back cleanly to disk if RAM is tight.
    """
    if cancel_event and cancel_event.is_set():
        raise DownloadCancelledError("Загрузка отменена")

    fmt = target_fmt.lower().lstrip(".")
    src_c = (src_codec or "").lower()

    # 1. Lossless stream-copy when codec already matches target (0% quality loss, ~20 ms)
    if fmt == "opus" and src_c == "opus":
        if progress_cb:
            progress_cb(0.3, "Переупаковка Opus без потери качества")
        rc, _, err = run_ffmpeg_isolated(["-y", "-i", str(input_path), "-vn", "-c:a", "copy", str(dest_path)])
        if rc == 0 and dest_path.is_file() and dest_path.stat().st_size > 0:
            if progress_cb:
                progress_cb(1.0, "Переупаковка Opus завершена")
            return True
        logger.warning("Opus stream-copy fallback to re-encode (rc=%s): %s", rc, (err or "")[-200:])

    if fmt in ("aac", "m4a") and src_c == "aac":
        if progress_cb:
            progress_cb(0.3, f"Переупаковка {fmt.upper()} без потери качества")
        cmd = ["-y", "-i", str(input_path), "-vn", "-c:a", "copy"]
        if fmt == "m4a" and input_path.suffix.lower() == ".aac":
            cmd += ["-bsf:a", "aac_adtstoasc"]
        if fmt == "m4a":
            cmd += ["-movflags", "+faststart"]
        cmd.append(str(dest_path))
        rc, _, err = run_ffmpeg_isolated(cmd)
        if rc == 0 and dest_path.is_file() and dest_path.stat().st_size > 0:
            if progress_cb:
                progress_cb(1.0, f"Переупаковка {fmt.upper()} завершена")
            return True
        logger.warning("AAC stream-copy fallback to re-encode (rc=%s): %s", rc, (err or "")[-200:])

    # 2. MP3: RAM-first multi-core gapless encoding with spectral cutoff + disk fallback
    if fmt == "mp3":
        quality_spec = mp3_preset if mp3_preset else normalize_mp3_quality(preferred_quality)
        # Estimate PCM working memory: ~192 KB/s stereo 48kHz s16le (+ ~30% for encoded chunks)
        est_dur = float(duration_sec or 0.0)
        if est_dur <= 0.0:
            # Conservative estimate from compressed size (~16 KB/s for 128k Opus -> 12x expansion to PCM)
            est_dur = max(10.0, input_path.stat().st_size / 16000.0)
        est_ram_bytes = int(est_dur * 48000 * 2 * 2 * 1.35)

        if can_use_ram(est_ram_bytes):
            try:
                if est_dur >= MIN_PARALLEL_DURATION_SEC and get_worker_pool_size() > 1:
                    prewarm_ffmpeg_pool()
                if progress_cb:
                    progress_cb(0.05, "Декодирование аудио в RAM")
                pcm = _decode_to_pcm_ram(input_path=input_path, cancel_event=cancel_event)
                if pcm:
                    mp3_bytes = encode_pcm_to_mp3_parallel_ram(
                        pcm,
                        mp3_quality=quality_spec,
                        progress_cb=progress_cb,
                        cancel_event=cancel_event,
                    )
                    dest_path.write_bytes(mp3_bytes)
                    if dest_path.is_file() and dest_path.stat().st_size > 0:
                        return True
            except DownloadCancelledError:
                raise
            except Exception as exc:
                logger.warning("RAM MP3 pipeline fallback to disk: %s", exc)

        return _transcode_mp3_disk_fallback(
            input_path=input_path,
            dest_path=dest_path,
            mp3_quality=quality_spec,
            duration_sec=duration_sec,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
        )

    # 3. Other target formats (AAC, Opus re-encode, Vorbis, FLAC, ALAC, WAV)
    cmd = ["-y", "-i", str(input_path), "-vn"]
    if fmt in ("m4a", "aac"):
        q = str(int(preferred_quality)) if preferred_quality and _safe_float(preferred_quality) > 10 else "256"
        cmd += ["-acodec", "aac", "-b:a", f"{q}k"]
        if fmt == "m4a":
            cmd += ["-movflags", "+faststart"]
    elif fmt == "opus":
        cmd += ["-acodec", "libopus", "-b:a", "160k"]
    elif fmt == "vorbis":
        cmd += ["-acodec", "libvorbis", "-b:a", "192k"]
    elif fmt == "flac":
        cmd += ["-acodec", "flac", "-compression_level", "2"]
    elif fmt == "alac":
        cmd += ["-acodec", "alac"]
    elif fmt == "wav":
        cmd += ["-acodec", "pcm_s16le"]
    else:
        cmd += ["-c:a", "copy"]
    cmd.append(str(dest_path))

    if progress_cb:
        progress_cb(0.2, f"Конвертация в {fmt.upper()}")
    rc, _, err = run_ffmpeg_isolated(cmd)
    if rc == 0 and dest_path.is_file() and dest_path.stat().st_size > 0:
        if progress_cb:
            progress_cb(1.0, f"Конвертация в {fmt.upper()} завершена")
        return True
    logger.warning("Audio transcode failed (fmt=%s rc=%s): %s", fmt, rc, (err or "")[-240:])
    return False


def _safe_float(val: Any) -> float:
    try:
        return float(val)
    except Exception:
        return 0.0


# ---------------------------------------------------------------------------
# 6. In-RAM Tagging & Cover Embedding (mutagen BytesIO, Zero Disk Rewrites)
# ---------------------------------------------------------------------------

def _fetch_and_prepare_cover_bytes(
    thumb_url: str,
    crop_music_cover: bool = True,
    proxy_url: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Optional[Tuple[bytes, str]]:
    """Downloads cover thumbnail into RAM, crops monotone sidebars to 1:1 if requested, returns (jpeg_bytes, mime)."""
    if not thumb_url or not thumb_url.startswith(("http://", "https://")):
        return None
    if cancel_event and cancel_event.is_set():
        raise DownloadCancelledError("Загрузка отменена")

    import requests
    from PIL import Image

    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    try:
        resp = requests.get(thumb_url, headers=headers, proxies=proxies, timeout=6.0)
        if resp.status_code != 200 or not resp.content:
            return None
        raw = resp.content
    except Exception:
        return None

    try:
        with Image.open(io.BytesIO(raw)) as im:
            w, h = im.size
            need_crop = False
            if crop_music_cover and w > h and (w / h) >= 1.4:
                border_w = (w - h) // 2
                if border_w > 2:
                    rgb = im.convert("RGB")
                    left_s = [rgb.getpixel((int(border_w * 0.5), int(h * f))) for f in (0.1, 0.3, 0.5, 0.7, 0.9)]
                    right_s = [rgb.getpixel((w - int(border_w * 0.5), int(h * f))) for f in (0.1, 0.3, 0.5, 0.7, 0.9)]

                    def _uniform(samples: List[Tuple[int, int, int]]) -> bool:
                        b0, b1, b2 = samples[0]
                        return all(abs(r - b0) <= 18 and abs(g - b1) <= 18 and abs(b - b2) <= 18 for r, g, b in samples[1:])

                    need_crop = _uniform(left_s) and _uniform(right_s)

            if need_crop:
                offset = (w - h) // 2
                im = im.crop((offset, 0, offset + h, h))

            out_buf = io.BytesIO()
            rgb_im = im.convert("RGB") if im.mode != "RGB" else im
            rgb_im.save(out_buf, "JPEG", quality=95)
            return out_buf.getvalue(), "image/jpeg"
    except Exception:
        return None


def _normalize_chapters(info: Dict[str, Any]) -> List[Tuple[float, float, str]]:
    """Extracts and normalizes chapters from info['chapters'] into (start_sec, end_sec, title) tuples."""
    raw_chapters = info.get("chapters")
    if not isinstance(raw_chapters, list) or not raw_chapters:
        return []

    parsed: List[Tuple[float, Optional[float], str]] = []
    for ch in raw_chapters:
        if not isinstance(ch, dict):
            continue
        start_raw = ch.get("start_time")
        if start_raw is None:
            continue
        try:
            start_s = max(0.0, float(start_raw))
        except (TypeError, ValueError):
            continue
        end_raw = ch.get("end_time")
        end_s: Optional[float] = None
        if end_raw is not None:
            try:
                end_s = float(end_raw)
            except (TypeError, ValueError):
                end_s = None
        title = str(ch.get("title") or "").strip()
        parsed.append((start_s, end_s, title))

    if not parsed:
        return []

    total_dur = _safe_float(info.get("duration"))
    result: List[Tuple[float, float, str]] = []
    for i, (start_s, end_s, title) in enumerate(parsed):
        if end_s is None or end_s <= start_s:
            if i + 1 < len(parsed) and parsed[i + 1][0] > start_s:
                end_s = parsed[i + 1][0]
            elif total_dur > start_s:
                end_s = total_dur
            else:
                end_s = start_s
        result.append((start_s, end_s, title))
    return result


def _format_vorbis_chapter_time(seconds: float) -> str:
    """Formats seconds as HH:MM:SS.mmm for Xiph Vorbis Comment CHAPTERxxx tags."""
    total_ms = int(round(max(0.0, seconds) * 1000.0))
    ms = total_ms % 1000
    total_s = total_ms // 1000
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def _tag_audio_bytes_in_ram(
    audio_bytes: bytes,
    target_fmt: str,
    info: Dict[str, Any],
    embed_metadata: bool = True,
    cover_tuple: Optional[Tuple[bytes, str]] = None,
) -> bytes:
    """Applies ID3 / OggOpus metadata, chapters, and cover art directly in RAM via mutagen BytesIO."""
    fmt = target_fmt.lower().lstrip(".")
    if not embed_metadata and not cover_tuple:
        return audio_bytes

    title = str(info.get("title") or "")
    artist = str(info.get("artist") or info.get("uploader") or info.get("channel") or "")
    album = str(info.get("album") or "")
    year = str(info.get("release_year") or str(info.get("upload_date") or "")[:4] or "")
    description = str(info.get("description") or "")
    chapters = _normalize_chapters(info) if embed_metadata else []

    try:
        if fmt == "mp3":
            from mutagen.id3 import APIC, CHAP, COMM, CTOC, CTOCFlags, ID3, ID3NoHeaderError, TALB, TDRC, TIT2, TPE1

            buf = io.BytesIO(audio_bytes)
            try:
                tags = ID3(buf)
            except ID3NoHeaderError:
                tags = ID3()
            if embed_metadata:
                if title:
                    tags["TIT2"] = TIT2(encoding=3, text=title)
                if artist:
                    tags["TPE1"] = TPE1(encoding=3, text=artist)
                if album:
                    tags["TALB"] = TALB(encoding=3, text=album)
                if year:
                    tags["TDRC"] = TDRC(encoding=3, text=year)
                if description:
                    tags["COMM"] = COMM(encoding=3, lang="eng", desc="", text=description)
                if chapters:
                    child_ids: List[str] = []
                    for idx, (start_s, end_s, ch_title) in enumerate(chapters):
                        eid = f"chp{idx}"
                        child_ids.append(eid)
                        sub_frames = [TIT2(encoding=3, text=[ch_title])] if ch_title else []
                        tags.add(CHAP(
                            element_id=eid,
                            start_time=int(round(start_s * 1000.0)),
                            end_time=int(round(end_s * 1000.0)),
                            start_offset=0xFFFFFFFF,
                            end_offset=0xFFFFFFFF,
                            sub_frames=sub_frames,
                        ))
                    tags.add(CTOC(
                        element_id="toc",
                        flags=CTOCFlags.TOP_LEVEL | CTOCFlags.ORDERED,
                        child_element_ids=child_ids,
                        sub_frames=[],
                    ))
            if cover_tuple:
                cov_bytes, mime = cover_tuple
                tags["APIC"] = APIC(encoding=3, mime=mime, type=3, desc="Cover", data=cov_bytes)
            buf.seek(0)
            tags.save(buf, v2_version=3)
            return buf.getvalue()

        if fmt == "opus":
            from mutagen.flac import Picture
            from mutagen.oggopus import OggOpus

            buf = io.BytesIO(audio_bytes)
            ogg = OggOpus(buf)
            if embed_metadata:
                if title:
                    ogg["title"] = [title]
                if artist:
                    ogg["artist"] = [artist]
                if album:
                    ogg["album"] = [album]
                if year:
                    ogg["date"] = [year]
                if chapters:
                    for idx, (start_s, _end_s, ch_title) in enumerate(chapters, 1):
                        key = f"CHAPTER{idx:03d}"
                        ogg[key] = [_format_vorbis_chapter_time(start_s)]
                        if ch_title:
                            ogg[f"{key}NAME"] = [ch_title]
            if cover_tuple:
                cov_bytes, mime = cover_tuple
                pic = Picture()
                pic.data = cov_bytes
                pic.type = 3
                pic.mime = mime
                pic.desc = "Cover"
                ogg["metadata_block_picture"] = [base64.b64encode(pic.write()).decode("ascii")]
            buf.seek(0)
            ogg.save(buf)
            return buf.getvalue()
    except Exception as exc:
        logger.warning("In-RAM mutagen tagging failed (%s): %s", fmt, exc)
    return audio_bytes


# ---------------------------------------------------------------------------
# 7. Filename Rendering Helper & Fast RAM Streaming / Hybrid Audio Pipeline
# ---------------------------------------------------------------------------

_WIN_FORBIDDEN_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _sanitize_win_filename(name: str, max_len: int = 185) -> str:
    cleaned = _WIN_FORBIDDEN_RE.sub("_", name or "").strip().strip(".")
    if not cleaned:
        cleaned = "audio"
    return cleaned[:max_len].rstrip(" .")


def _render_audio_filename(template: str, info: Dict[str, Any], ext: str) -> str:
    """Renders standard yt-dlp audio filename templates safely without spawning yt-dlp."""
    title = str(info.get("title") or "audio")
    artist = str(info.get("artist") or info.get("uploader") or info.get("channel") or "")
    album = str(info.get("album") or "")
    year = str(info.get("release_year") or str(info.get("upload_date") or "")[:4] or "")
    upload_date = str(info.get("upload_date") or "")
    date_iso = f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:8]}" if len(upload_date) == 8 else upload_date
    vid_id = str(info.get("id") or "")

    # Strip playlist_index conditional prefix for single tracks
    tmpl = re.sub(r"%\(playlist_index[^)]*\)s", "", template or "%(artist,uploader)s - %(title)s.%(ext)s")
    repl = {
        "%(artist,uploader)s": artist or "Unknown",
        "%(uploader,channel)s": artist or "Unknown",
        "%(artist)s": artist or "Unknown",
        "%(uploader)s": artist or "Unknown",
        "%(channel)s": artist or "Unknown",
        "%(title)s": title,
        "%(album)s": album,
        "%(release_year,upload_date>%Y)s": year,
        "%(release_year)s": year,
        "%(upload_date>%Y)s": year,
        "%(upload_date>%Y-%m-%d)s": date_iso,
        "%(upload_date)s": upload_date,
        "%(id)s": vid_id,
        "%(ext)s": ext,
    }
    out = tmpl
    for k, v in repl.items():
        if k in out:
            out = out.replace(k, v)
    # If any unrecognized %(...)s tokens remain, bail out so yt-dlp handles custom complex templates
    if re.search(r"%\([^)]+\)[a-zA-Z]", out):
        raise ValueError("Unsupported complex filename template")

    # Preserve subdirectory separators ("/") while sanitizing each path segment
    parts = [p.strip() for p in out.replace("\\", "/").split("/") if p.strip()]
    sanitized_parts = [_sanitize_win_filename(p) for p in parts]
    rel = "/".join(sanitized_parts)
    if not rel.lower().endswith(f".{ext.lower()}"):
        rel = f"{rel}.{ext}"
    return rel


_CONTENT_RANGE_RE = re.compile(r"bytes\s+\d+-\d+/(\d+)", re.IGNORECASE)


def _parse_content_range_total(header_val: Optional[str]) -> Optional[int]:
    if not header_val:
        return None
    m = _CONTENT_RANGE_RE.search(str(header_val))
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def try_fast_ram_audio_pipeline(
    pre_extracted_info: Optional[Dict[str, Any]],
    format_id: str,
    target_format: str,
    mp3_quality: str,
    output_dir: Path,
    filename_template: str,
    no_overwrites: bool = True,
    embed_metadata: bool = True,
    embed_thumbnail: bool = True,
    crop_music_cover: bool = True,
    proxy_url: Optional[str] = None,
    cookie_file: Optional[str] = None,
    progress_tracker: Optional[Any] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Optional[Tuple[Path, int, Dict[str, Any]]]:
    """
    Fast RAM-first audio download + transcode pipeline for direct single-track audio URLs.
    Returns (final_path, file_size_bytes, info_dict) on success, or None to fall back to yt-dlp.

    Modes:
    - Target 'opus' (when source is Opus): downloads into RAM -> Named-Pipe stream-copy remux -> RAM OggOpus tags/cover -> 1 disk write.
    - Target 'mp3' (short <= 35s OR single-core CPU): true live streaming pipeline (HTTP chunks -> Named Pipe -> FFmpeg -> MP3 bytes in RAM) -> RAM ID3/cover -> 1 disk write.
    - Target 'mp3' (long > 35s on multi-core CPU): downloads Opus into RAM -> RAM PCM decode + Goertzel spectral cutoff + multi-core gapless LAME -> RAM ID3/cover -> 1 disk write.
    - Automatically falls back to None (yt-dlp disk path) if RAM budget is exceeded, URL is not direct HTTP, or network fails.
    """
    if not _WIN32_PIPE_AVAILABLE or not isinstance(pre_extracted_info, dict):
        return None
    if pre_extracted_info.get("_type") == "playlist" or pre_extracted_info.get("entries"):
        return None

    fmt_clean = (target_format or "opus").lower().strip(".")
    if fmt_clean not in ("mp3", "opus"):
        return None

    formats = pre_extracted_info.get("formats") or []
    if not isinstance(formats, list) or not formats:
        return None

    # Locate the exact requested audio format with a direct HTTP(S) URL
    chosen = None
    want_id = str(format_id or "").split("/")[0].strip()
    for f in formats:
        if isinstance(f, dict) and str(f.get("format_id") or "") == want_id:
            chosen = f
            break
    if chosen is None:
        audio_only_fmts = [
            f for f in formats
            if isinstance(f, dict) and f.get("url")
            and f.get("acodec") not in (None, "none")
            and f.get("vcodec") in (None, "none")
        ]
        if audio_only_fmts:
            chosen = max(
                audio_only_fmts,
                key=lambda f: (1 if "opus" in str(f.get("acodec") or "").lower() else 0, int(f.get("abr") or 0)),
            )
    if not chosen:
        return None

    stream_url = str(chosen.get("url") or "")
    protocol = str(chosen.get("protocol") or "https").lower()
    if not stream_url.startswith(("http://", "https://")) or protocol not in ("http", "https"):
        return None

    src_acodec = str(chosen.get("acodec") or "").lower()
    if fmt_clean == "opus" and "opus" not in src_acodec:
        return None

    duration = float(pre_extracted_info.get("duration") or 0.0)
    est_dl_bytes = int(chosen.get("filesize") or chosen.get("filesize_approx") or 0)
    if est_dl_bytes <= 0 and duration > 0:
        est_dl_bytes = int(duration * (float(chosen.get("abr") or 160) * 1000.0 / 8.0))

    # Calculate RAM working set budget (download buffer + PCM/MP3 buffer)
    if fmt_clean == "mp3":
        est_pcm = int(max(duration, est_dl_bytes / 16000.0 if est_dl_bytes else 120.0) * 48000 * 2 * 2 * 1.4)
        need_ram = max(est_dl_bytes * 2, est_pcm)
    else:
        need_ram = max(est_dl_bytes * 3, 4 * 1024 * 1024)

    if not can_use_ram(need_ram):
        logger.info("RAM budget insufficient (%d MB needed), using disk staging via yt-dlp", need_ram // (1024 * 1024))
        return None

    # Validate filename template before doing network I/O
    try:
        rel_filename = _render_audio_filename(filename_template, pre_extracted_info, fmt_clean)
    except Exception:
        return None

    if cancel_event and cancel_event.is_set():
        raise DownloadCancelledError("Загрузка отменена")

    import requests
    from downloader.storage import safe_move

    req_headers: Dict[str, str] = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    }
    if isinstance(chosen.get("http_headers"), dict):
        req_headers.update({str(k): str(v) for k, v in chosen["http_headers"].items()})

    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    sess = requests.Session()
    if cookie_file and Path(cookie_file).is_file():
        try:
            import http.cookiejar as cookiejar
            cj = cookiejar.MozillaCookieJar(cookie_file)
            cj.load(ignore_discard=True, ignore_expires=True)
            sess.cookies = cj  # type: ignore[assignment]
        except Exception:
            pass

    # Pre-fetch cover art in parallel with audio download so it adds ~0 ms!
    thumb_url = str(pre_extracted_info.get("thumbnail") or pre_extracted_info.get("thumbnail_url") or "")
    cover_box: Dict[str, Optional[Tuple[bytes, str]]] = {"val": None}
    cover_thread: Optional[threading.Thread] = None
    if embed_thumbnail and thumb_url:
        def _dl_cover() -> None:
            try:
                cover_box["val"] = _fetch_and_prepare_cover_bytes(
                    thumb_url, crop_music_cover=crop_music_cover, proxy_url=proxy_url, cancel_event=cancel_event,
                )
            except Exception:
                cover_box["val"] = None
        cover_thread = threading.Thread(target=_dl_cover, name="CoverPrefetch", daemon=True)
        cover_thread.start()

    pool_workers = get_worker_pool_size()
    use_live_stream = (
        fmt_clean == "mp3"
        and (pool_workers <= 1 or (duration > 0 and duration < MIN_PARALLEL_DURATION_SEC))
    )
    if fmt_clean == "mp3" and not use_live_stream and pool_workers > 1:
        prewarm_ffmpeg_pool(pool_workers)

    def _emit_dl(downloaded: int, total: int, speed: float, eta: Optional[int], desc: str, pct_cap: float = 80.0) -> None:
        if progress_tracker is not None and hasattr(progress_tracker, "emit_custom"):
            raw_pct = (downloaded / float(total) * 100.0) if total > 0 else 0.0
            scaled = min(pct_cap, raw_pct * (pct_cap / 100.0))
            progress_tracker.emit_custom(
                percentage=scaled,
                downloaded_bytes=downloaded,
                total_bytes=total,
                speed_bytes_sec=speed,
                eta_seconds=eta,
                step_description=desc,
                is_processing=False,
            )

    def _emit_proc(pct: float, desc: str, ceiling: Optional[float] = None) -> None:
        if progress_tracker is not None and hasattr(progress_tracker, "emit_custom"):
            progress_tracker.emit_custom(
                percentage=pct,
                step_description=desc,
                is_processing=True,
                heartbeat_ceiling=ceiling,
            )

    # YouTube CDN throttles un-ranged adaptive audio GETs to ~33 KB/s; chunked Range requests get full speed.
    range_chunk_size = (2 * 1024 * 1024) if proxy_url else (4 * 1024 * 1024)
    base_headers = {k: v for k, v in req_headers.items() if k.lower() != "range"}

    def _open_range_response(start_byte: int, end_byte: int):
        hdrs = dict(base_headers)
        hdrs["Range"] = f"bytes={start_byte}-{end_byte}"
        return sess.get(stream_url, headers=hdrs, proxies=proxies, stream=True, timeout=(10.0, 25.0))

    try:
        first_end = (min(est_dl_bytes, range_chunk_size) - 1) if est_dl_bytes > 0 else (range_chunk_size - 1)
        resp = _open_range_response(0, max(0, first_end))
        if resp.status_code not in (200, 206):
            resp.close()
            return None

        if resp.status_code == 206:
            cr_total = _parse_content_range_total(resp.headers.get("Content-Range"))
            total_bytes = cr_total or est_dl_bytes or int(resp.headers.get("Content-Length") or 0)
        else:
            total_bytes = int(resp.headers.get("Content-Length") or est_dl_bytes or 0)

        if total_bytes > 0 and not can_use_ram(max(total_bytes * 3, need_ram)):
            resp.close()
            return None

        t_dl_start = time.perf_counter()
        preset = get_mp3_preset(mp3_quality) if fmt_clean == "mp3" else None
        out_audio_bytes: Optional[bytes] = None
        stream_errors: List[Exception] = []

        def _iter_ranged_stream(first_resp, read_size: int):
            nonlocal total_bytes
            offset = 0
            single_full = first_resp.status_code == 200
            cur_resp = first_resp
            try:
                try:
                    for piece in cur_resp.iter_content(chunk_size=read_size):
                        if cancel_event and cancel_event.is_set():
                            raise DownloadCancelledError("Загрузка отменена")
                        if not piece:
                            continue
                        offset += len(piece)
                        yield piece
                finally:
                    cur_resp.close()

                if single_full:
                    return

                while total_bytes == 0 or offset < total_bytes:
                    if cancel_event and cancel_event.is_set():
                        raise DownloadCancelledError("Загрузка отменена")
                    req_end = offset + range_chunk_size - 1
                    if total_bytes > 0:
                        req_end = min(req_end, total_bytes - 1)

                    slice_done = False
                    last_exc: Optional[Exception] = None
                    for _attempt in range(3):
                        if cancel_event and cancel_event.is_set():
                            raise DownloadCancelledError("Загрузка отменена")
                        req_start = offset
                        expected_len = req_end - req_start + 1
                        r_next = None
                        got_in_slice = 0
                        try:
                            r_next = _open_range_response(req_start, req_end)
                            if r_next.status_code == 416 and offset > 0:
                                r_next.close()
                                return
                            if r_next.status_code != 206:
                                st_code = r_next.status_code
                                r_next.close()
                                raise RuntimeError(f"Unexpected HTTP {st_code} for byte range {req_start}-{req_end}")
                            if total_bytes == 0:
                                parsed_tot = _parse_content_range_total(r_next.headers.get("Content-Range"))
                                if parsed_tot:
                                    total_bytes = parsed_tot
                            try:
                                resp_cl = int(r_next.headers.get("Content-Length") or 0)
                            except (TypeError, ValueError):
                                resp_cl = 0
                            for piece in r_next.iter_content(chunk_size=read_size):
                                if cancel_event and cancel_event.is_set():
                                    raise DownloadCancelledError("Загрузка отменена")
                                if not piece:
                                    continue
                                offset += len(piece)
                                got_in_slice += len(piece)
                                yield piece
                            if got_in_slice == 0:
                                return
                            if resp_cl > 0 and got_in_slice < resp_cl:
                                last_exc = RuntimeError(f"Truncated range slice ({got_in_slice}/{resp_cl}) at {offset}/{total_bytes}")
                                continue
                            if total_bytes == 0 and got_in_slice < expected_len:
                                return
                            slice_done = True
                            break
                        except DownloadCancelledError:
                            raise
                        except Exception as exc:
                            last_exc = exc
                        finally:
                            if r_next is not None:
                                try:
                                    r_next.close()
                                except Exception:
                                    pass
                    if not slice_done:
                        raise last_exc or RuntimeError("Failed to fetch audio byte range")
            except DownloadCancelledError:
                raise
            except Exception as exc:
                stream_errors.append(exc)
                raise

        if use_live_stream and preset is not None:
            # TRUE STREAMING PIPELINE: HTTP Range chunks -> Named Pipe -> LAME -> MP3 bytes in RAM
            lame_args = get_mp3_lame_args(mp3_quality)
            dl_state = {"downloaded": 0, "last_emit": 0.0}

            def _http_chunk_gen():
                for chunk in _iter_ranged_stream(resp, read_size=65536):
                    dl_state["downloaded"] += len(chunk)
                    now = time.perf_counter()
                    if now - dl_state["last_emit"] >= 0.08:
                        dl_state["last_emit"] = now
                        dt = max(0.01, now - t_dl_start)
                        spd = dl_state["downloaded"] / dt
                        eta = int((total_bytes - dl_state["downloaded"]) / spd) if (total_bytes > dl_state["downloaded"] and spd > 0) else None
                        _emit_dl(
                            dl_state["downloaded"], total_bytes, spd, eta,
                            f"Потоковая загрузка + кодирование MP3 ({preset['label']})",
                            pct_cap=92.0,
                        )
                    yield chunk

            rc, raw_mp3, err = run_ffmpeg_with_pipes(
                lambda in_p, out_p: [
                    "-y", "-i", in_p, "-vn",  # type: ignore[list-item]
                    *lame_args, "-write_xing", "0", "-f", "mp3", out_p,  # type: ignore[list-item]
                ],
                input_iter=_http_chunk_gen(),
                capture_output=True,
                cancel_event=cancel_event,
            )
            if stream_errors:
                logger.warning("Live stream range download failed, fallback to yt-dlp: %s", stream_errors[0])
                return None
            if total_bytes > 0 and dl_state["downloaded"] < total_bytes:
                logger.warning("Live stream truncated (%d/%d), fallback to yt-dlp", dl_state["downloaded"], total_bytes)
                return None
            if rc != 0 or not raw_mp3:
                logger.warning("Live stream MP3 failed (rc=%s), fallback to yt-dlp: %s", rc, (err or "")[-200:])
                return None
            frames, meta = _parse_mp3_frames(raw_mp3)
            if frames and meta is not None:
                est_samples = int(duration * 48000) if duration > 0 else len(frames) * MP3_SAMPLES_PER_FRAME
                enc_pad = max(0, len(frames) * MP3_SAMPLES_PER_FRAME - est_samples - MP3_DEFAULT_ENC_DELAY)
                out_audio_bytes = _build_xing_header_frame(meta[0], meta[1], meta[2], frames, MP3_DEFAULT_ENC_DELAY, enc_pad) + b"".join(frames)
            else:
                out_audio_bytes = raw_mp3
        else:
            # Download entire stream into RAM buffer via chunked Range requests (0% -> 80%)
            dl_chunks: List[bytes] = []
            downloaded = 0
            last_emit = 0.0
            for chunk in _iter_ranged_stream(resp, read_size=131072):
                dl_chunks.append(chunk)
                downloaded += len(chunk)
                now = time.perf_counter()
                if now - last_emit >= 0.08:
                    last_emit = now
                    dt = max(0.01, now - t_dl_start)
                    spd = downloaded / dt
                    eta = int((total_bytes - downloaded) / spd) if (total_bytes > downloaded and spd > 0) else None
                    _emit_dl(downloaded, total_bytes, spd, eta, "Загрузка аудиопотока в RAM", pct_cap=80.0)
            if downloaded == 0 or (total_bytes > 0 and downloaded < total_bytes):
                return None
            raw_source = b"".join(dl_chunks)
            _emit_dl(downloaded, downloaded, downloaded / max(0.01, time.perf_counter() - t_dl_start), 0, "Загрузка аудиопотока завершена", pct_cap=80.0)

            if fmt_clean == "opus":
                _emit_proc(83.0, "Переупаковка Opus в RAM (без потери качества)", ceiling=94.0)
                rc, remuxed, err = run_ffmpeg_with_pipes(
                    lambda in_p, out_p: [
                        "-y", "-i", in_p, "-vn", "-c:a", "copy", "-f", "opus", out_p,  # type: ignore[list-item]
                    ],
                    input_bytes=raw_source,
                    capture_output=True,
                    cancel_event=cancel_event,
                )
                if rc != 0 or not remuxed:
                    logger.warning("RAM Opus remux failed (rc=%s), fallback to yt-dlp: %s", rc, (err or "")[-200:])
                    return None
                out_audio_bytes = remuxed
            elif fmt_clean == "mp3":
                _emit_proc(81.0, "Декодирование Opus в RAM", ceiling=85.0)
                pcm = _decode_to_pcm_ram(input_bytes=raw_source, cancel_event=cancel_event)
                if not pcm:
                    return None

                def _mp3_prog(frac: float, desc: str) -> None:
                    _emit_proc(84.0 + frac * 10.0, desc, ceiling=94.5)

                out_audio_bytes = encode_pcm_to_mp3_parallel_ram(
                    pcm,
                    mp3_quality=mp3_quality,
                    progress_cb=_mp3_prog,
                    cancel_event=cancel_event,
                )

        if not out_audio_bytes:
            return None

        if cover_thread is not None:
            cover_thread.join(timeout=4.0)

        if embed_metadata or cover_box["val"]:
            _emit_proc(95.0, "Вшивание тегов и обложки в RAM", ceiling=98.0)
            out_audio_bytes = _tag_audio_bytes_in_ram(
                out_audio_bytes,
                target_fmt=fmt_clean,
                info=pre_extracted_info,
                embed_metadata=embed_metadata,
                cover_tuple=cover_box["val"],
            )

        _emit_proc(98.5, "Сохранение готового файла", ceiling=99.5)
        dest_path = (output_dir / rel_filename).resolve()
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        # Write via temp file in destination folder then atomic safe_move (respects no_overwrites)
        tmp_out = dest_path.parent / f".ytdlp_ram_{uuid.uuid4().hex[:8]}.{fmt_clean}"
        try:
            tmp_out.write_bytes(out_audio_bytes)
            final_path = safe_move(tmp_out, dest_path, no_overwrites=no_overwrites)
        finally:
            if tmp_out.exists():
                try:
                    tmp_out.unlink()
                except Exception:
                    pass

        return final_path, final_path.stat().st_size, dict(pre_extracted_info)
    except DownloadCancelledError:
        raise
    except Exception as exc:
        logger.warning("Fast RAM audio pipeline fallback to yt-dlp: %s", exc)
        return None
    finally:
        try:
            sess.close()
        except Exception:
            pass
