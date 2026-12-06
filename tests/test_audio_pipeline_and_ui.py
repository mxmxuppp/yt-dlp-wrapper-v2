# -*- coding: utf-8 -*-
"""Tests for MP3 presets, stream-copy fixes, RAM multi-core audio pipeline, 80/20 progress, and UI format strings."""

from __future__ import annotations

import array
import math
import wave
from pathlib import Path

import pytest
from mutagen.mp3 import MP3
from mutagen.oggopus import OggOpus

from core.config import (
    MP3_QUALITY_ORDER,
    get_ffmpeg_audio_args,
    get_mp3_lame_args,
    get_mp3_preset,
    normalize_mp3_quality,
)
from core.stream_parser import StreamParser
from downloader.audio_pipeline import (
    encode_pcm_to_mp3_parallel_ram,
    estimate_pcm_max_freq_hz,
    transcode_audio_file,
)
from downloader.ffmpeg_worker import shutdown_persistent_worker
from downloader.models import DownloadProgress, DownloadStatus
from downloader.progress_tracker import ProgressTracker
from scraper.models import MediaMetadata, StreamFormat


def _make_stereo_pcm(duration_sec: float, freqs_hz: tuple[float, ...], sample_rate: int = 48000) -> bytes:
    n = int(duration_sec * sample_rate)
    amp = 14000.0 / max(1, len(freqs_hz))
    arr = array.array("h", [0] * (n * 2))
    two_pi_over_sr = 2.0 * math.pi / sample_rate
    for i in range(n):
        val = 0.0
        for f in freqs_hz:
            val += math.sin(two_pi_over_sr * f * i)
        s = max(-32000, min(32000, int(val * amp)))
        arr[2 * i] = s
        arr[2 * i + 1] = s
    return arr.tobytes()


class TestMp3PresetsAndStreamCopy:
    def test_mp3_preset_normalization_and_lame_args(self):
        assert normalize_mp3_quality("best") == "best"
        assert normalize_mp3_quality("good") == "good"
        assert normalize_mp3_quality("low") == "low"
        # Legacy numeric compatibility
        assert normalize_mp3_quality("320") == "best"
        assert normalize_mp3_quality("256") == "good"
        assert normalize_mp3_quality("192") == "low"
        assert normalize_mp3_quality("0") == "best"
        assert normalize_mp3_quality("2") == "good"
        assert normalize_mp3_quality("4") == "low"

        assert get_mp3_preset("best")["comp"] == "3"
        assert get_mp3_preset("good")["comp"] == "5"
        assert get_mp3_preset("low")["comp"] == "7"

        best_args = get_mp3_lame_args("best")
        assert "-q:a" in best_args and best_args[best_args.index("-q:a") + 1] == "0"
        assert "-compression_level" in best_args and best_args[best_args.index("-compression_level") + 1] == "3"
        assert "-cutoff" in best_args and best_args[best_args.index("-cutoff") + 1] == "20000"

        # Spectral cutoff respects preset ceiling & floor
        clamped = get_mp3_lame_args("low", cutoff_hz=20000)
        assert clamped[clamped.index("-cutoff") + 1] == "18000"
        adapted = get_mp3_lame_args("best", cutoff_hz=16500)
        assert adapted[adapted.index("-cutoff") + 1] == "16500"

        # get_ffmpeg_audio_args supports both new presets and legacy explicit kbps
        assert "-compression_level" in get_ffmpeg_audio_args("mp3", "best")
        assert get_ffmpeg_audio_args("mp3", "192") == ["-c:a", "libmp3lame", "-b:a", "192k"]

    def test_spectral_cutoff_estimator_distinguishes_bandwidth(self):
        low_bw_pcm = _make_stereo_pcm(2.0, (440.0, 1800.0, 4200.0))
        high_bw_pcm = _make_stereo_pcm(2.0, (440.0, 1800.0, 19500.0))

        low_est = estimate_pcm_max_freq_hz(low_bw_pcm, sample_rate=48000, channels=2, ceiling_hz=20000)
        high_est = estimate_pcm_max_freq_hz(high_bw_pcm, sample_rate=48000, channels=2, ceiling_hz=20000)

        assert low_est <= 15500
        assert high_est >= 19500

    def test_webm_opus_to_opus_uses_lossless_stream_copy(self, tmp_path):
        from downloader.ffmpeg_worker import run_ffmpeg_isolated

        try:
            wav = tmp_path / "src.wav"
            with wave.open(str(wav), "wb") as wf:
                wf.setnchannels(2)
                wf.setsampwidth(2)
                wf.setframerate(48000)
                wf.writeframes(_make_stereo_pcm(1.5, (440.0, 880.0)))

            webm = tmp_path / "src.webm"
            rc, _, err = run_ffmpeg_isolated(["-y", "-i", str(wav), "-c:a", "libopus", "-b:a", "128k", str(webm)])
            assert rc == 0, err

            out_opus = tmp_path / "out.opus"
            ok = transcode_audio_file(webm, out_opus, target_fmt="opus", src_codec="opus")
            assert ok is True
            assert out_opus.is_file() and out_opus.stat().st_size > 1000

            ogg = OggOpus(str(out_opus))
            assert abs(ogg.info.length - 1.5) < 0.15
        finally:
            shutdown_persistent_worker()

    def test_parallel_ram_mp3_encoding_is_valid_gapless_and_accurate(self, tmp_path):
        try:
            dur = 38.0  # > MIN_PARALLEL_DURATION_SEC (35s) to trigger multi-core chunking
            pcm = _make_stereo_pcm(dur, (220.0, 660.0, 2640.0, 18500.0), sample_rate=48000)
            prog_events: list[float] = []

            mp3_bytes = encode_pcm_to_mp3_parallel_ram(
                pcm,
                mp3_quality="good",
                sample_rate=48000,
                channels=2,
                workers=4,
                progress_cb=lambda frac, _desc: prog_events.append(frac),
            )
            assert len(mp3_bytes) > 50_000
            assert prog_events and prog_events[-1] == pytest.approx(1.0)
            assert b"Xing" in mp3_bytes[:512]

            out_mp3 = tmp_path / "parallel.mp3"
            out_mp3.write_bytes(mp3_bytes)

            info = MP3(str(out_mp3)).info
            assert info.sample_rate == 48000
            assert abs(info.length - dur) < 0.12
        finally:
            shutdown_persistent_worker()

    def test_ram_budget_exceeded_falls_back_to_disk_cleanly(self, tmp_path, monkeypatch):
        import downloader.audio_pipeline as ap

        try:
            wav = tmp_path / "in.wav"
            with wave.open(str(wav), "wb") as wf:
                wf.setnchannels(2)
                wf.setsampwidth(2)
                wf.setframerate(48000)
                wf.writeframes(_make_stereo_pcm(1.5, (440.0, 1200.0)))

            # Force RAM check to fail so disk fallback path is exercised
            monkeypatch.setattr(ap, "can_use_ram", lambda _n: False)
            out_mp3 = tmp_path / "disk_fallback.mp3"
            ok = transcode_audio_file(wav, out_mp3, target_fmt="mp3", mp3_preset="low")
            assert ok is True
            assert out_mp3.is_file() and out_mp3.stat().st_size > 2000
            assert abs(MP3(str(out_mp3)).info.length - 1.5) < 0.15
        finally:
            shutdown_persistent_worker()


class TestProgress8020AndUIFormats:
    def test_progress_tracker_scales_download_to_80_and_postprocess_to_100(self):
        events: list[DownloadProgress] = []
        tracker = ProgressTracker(callback=events.append)

        tracker.on_progress_hook({
            "status": "downloading",
            "filename": "track.webm",
            "downloaded_bytes": 500,
            "total_bytes": 1000,
            "speed": 100000.0,
            "eta": 5,
        })
        assert events[-1].percentage == pytest.approx(40.0)

        tracker.on_progress_hook({
            "status": "finished",
            "filename": "track.webm",
            "downloaded_bytes": 1000,
            "total_bytes": 1000,
        })
        assert events[-1].percentage == pytest.approx(80.0)

        tracker.on_postprocessor_hook({"postprocessor": "FFmpegExtractAudio", "status": "started"})
        assert 80.0 <= events[-1].percentage <= 84.0
        assert events[-1].status == DownloadStatus.PROCESSING

        tracker.emit_processing_subprogress(0.5, "Кодирование MP3: 3/6")
        assert events[-1].percentage == pytest.approx(87.0)

        tracker.on_postprocessor_hook({"postprocessor": "FFmpegMetadata", "status": "finished"})
        assert events[-1].percentage == pytest.approx(96.5)

        tracker.on_postprocessor_hook({"postprocessor": "EmbedThumbnail", "status": "finished"})
        assert events[-1].percentage == pytest.approx(98.0)

        tracker.stop_heartbeat()

        # Strictly monotonic
        pcts = [e.percentage for e in events]
        assert pcts == sorted(pcts)

    def test_progress_heartbeat_advances_continuously_and_dash_two_stream_scaling(self):
        import time

        events: list[DownloadProgress] = []
        tracker = ProgressTracker(callback=events.append)
        try:
            # 2-stream DASH video (0..70%) followed by audio (70..80%)
            tracker.on_progress_hook({
                "status": "downloading",
                "filename": "v.f137.mp4",
                "downloaded_bytes": 1000,
                "total_bytes": 1000,
                "info_dict": {"format_id": "137", "vcodec": "avc1", "acodec": "none"},
            })
            assert events[-1].percentage == pytest.approx(70.0)
            assert "видеопотока" in events[-1].step_description.lower()

            tracker.on_progress_hook({
                "status": "downloading",
                "filename": "a.f251.webm",
                "downloaded_bytes": 500,
                "total_bytes": 1000,
                "info_dict": {"format_id": "251", "vcodec": "none", "acodec": "opus"},
            })
            assert events[-1].percentage == pytest.approx(75.0)
            assert "аудиопотока" in events[-1].step_description.lower()

            tracker.on_postprocessor_hook({"postprocessor": "FFmpegMerger", "status": "started"})
            start_pct = events[-1].percentage
            time.sleep(0.65)
            assert events[-1].percentage > start_pct
            assert events[-1].step_description == "Объединение видео и аудио (FFmpeg)"
        finally:
            tracker.emit(DownloadProgress(status=DownloadStatus.COMPLETED, percentage=100.0))

    def test_patched_postprocessors_still_fire_postprocessor_hooks(self, tmp_path):
        from downloader.engine import RobustYoutubeDL
        from yt_dlp.postprocessor.ffmpeg import FFmpegMetadataPP

        hook_events: list[tuple[str, str]] = []
        mp3_file = tmp_path / "t.mp3"
        mp3_file.write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 413)

        with RobustYoutubeDL({
            "quiet": True,
            "postprocessor_hooks": [lambda d: hook_events.append((str(d.get("postprocessor")), str(d.get("status"))))],
        }) as ydl:
            pp = FFmpegMetadataPP(ydl)
            pp.run({"filepath": str(mp3_file), "ext": "mp3", "title": "Track"})

        assert any(name == "Metadata" and st == "started" for name, st in hook_events)
        assert any(name == "Metadata" and st == "finished" for name, st in hook_events)

    def test_stream_parser_audio_labels_and_inline_mp3_variants(self):
        meta = MediaMetadata(
            id="vid12345678",
            title="Song",
            webpage_url="https://music.youtube.com/watch?v=vid12345678",
            author="Artist",
            duration=200,
            formats=[
                StreamFormat(
                    format_id="251",
                    url="https://example.com/251",
                    ext="webm",
                    vcodec="none",
                    acodec="opus",
                    abr=160,
                    has_video=False,
                    has_audio=True,
                    filesize=3_200_000,
                ),
            ],
        )
        summary = StreamParser.parse(meta, config={"default_audio_format": "mp3", "mp3_quality": "good"})
        labels = [o.label for o in summary.audio_menu_options]

        assert "Opus (оригинал • best)" in labels
        assert "Opus → MP3" in labels
        assert "Opus → AAC (best)" in labels
        assert "Opus → WAV (lossless)" in labels
        assert "Opus → FLAC (lossless)" in labels
        assert not any("320 kbps" in lbl for lbl in labels)

        # Exactly ONE MP3 row holding all 3 inline variant cells (best, good, low)
        mp3_rows = [o for o in summary.audio_menu_options if o.extra.get("target_format") == "mp3"]
        assert len(mp3_rows) == 1
        variants = mp3_rows[0].extra.get("mp3_variants")
        assert [v["key"] for v in variants] == MP3_QUALITY_ORDER
        assert mp3_rows[0].extra.get("active_variant") == "good"
        assert mp3_rows[0].id == "audio_mp3_good"

    def test_bridge_cycles_mp3_quality_best_good_low(self, isolated_registry):
        from ui.bridge import WebBridge
        from ui.daemon_client import DaemonClient

        fake_client = DaemonClient(pipe_name=r"\\.\pipe\yt_dlp_wrapper_nonexistent_test_pipe")
        bridge = WebBridge(window=None, daemon_client=fake_client)
        try:
            assert bridge.get_download_settings_state()["mp3_quality"] == "best"
            assert bridge.cycle_mp3_quality()["mp3_quality"] == "good"
            assert bridge.cycle_mp3_quality()["mp3_quality"] == "low"
            assert bridge.cycle_mp3_quality()["mp3_quality"] == "best"
        finally:
            bridge._pipeline.close()
            bridge._downloader.shutdown()

    def test_ram_tagger_embeds_chapters_in_mp3_and_opus(self, tmp_path):
        import io
        from mutagen.id3 import ID3, CTOCFlags
        from mutagen.oggopus import OggOpus
        from downloader.audio_pipeline import _tag_audio_bytes_in_ram, _format_vorbis_chapter_time
        from downloader.ffmpeg_worker import run_ffmpeg_isolated

        assert _format_vorbis_chapter_time(0.0) == "00:00:00.000"
        assert _format_vorbis_chapter_time(59.9999) == "00:01:00.000"
        assert _format_vorbis_chapter_time(3661.25) == "01:01:01.250"

        info = {
            "title": "OST Mix",
            "artist": "Composer",
            "duration": 180.0,
            "chapters": [
                {"start_time": 0.0, "end_time": 65.5, "title": "Intro"},
                {"start_time": 65.5, "title": "Main Theme"},
                {"start_time": 120.0, "end_time": 180.0, "title": "Outro"},
            ],
        }

        # Generate tiny real WAV -> MP3 and Opus via embedded _ffmpeg.pyd
        wav = tmp_path / "src.wav"
        with wave.open(str(wav), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(48000)
            wf.writeframes(_make_stereo_pcm(0.25, (440.0,)))

        mp3_src = tmp_path / "src.mp3"
        rc_mp3, _, mp3_err = run_ffmpeg_isolated(["-y", "-i", str(wav), "-c:a", "libmp3lame", str(mp3_src)])
        assert rc_mp3 == 0, mp3_err

        # 1. MP3 (ID3v2.3 CHAP + CTOC)
        raw_mp3 = mp3_src.read_bytes()
        tagged_mp3 = _tag_audio_bytes_in_ram(raw_mp3, "mp3", info, embed_metadata=True)
        id3 = ID3(io.BytesIO(tagged_mp3))

        ctoc = id3.getall("CTOC")
        assert len(ctoc) == 1
        assert ctoc[0].flags == (CTOCFlags.TOP_LEVEL | CTOCFlags.ORDERED)
        assert ctoc[0].child_element_ids == ["chp0", "chp1", "chp2"]

        chaps = {c.element_id: c for c in id3.getall("CHAP")}
        assert len(chaps) == 3
        assert chaps["chp0"].start_time == 0
        assert chaps["chp0"].end_time == 65500
        assert chaps["chp0"].sub_frames["TIT2"].text == ["Intro"]
        assert chaps["chp1"].start_time == 65500
        assert chaps["chp1"].end_time == 120000
        assert chaps["chp1"].sub_frames["TIT2"].text == ["Main Theme"]
        assert chaps["chp2"].start_time == 120000
        assert chaps["chp2"].end_time == 180000
        assert chaps["chp2"].sub_frames["TIT2"].text == ["Outro"]

        # Verify embedded FFmpeg recognizes the ID3 chapters
        mp3_path = tmp_path / "chapters.mp3"
        mp3_path.write_bytes(tagged_mp3)
        _rc, _out, ff_err = run_ffmpeg_isolated(["-i", str(mp3_path)])
        assert "Chapter #0:0" in ff_err and "Intro" in ff_err
        assert "Chapter #0:1" in ff_err and "Main Theme" in ff_err
        assert "Chapter #0:2" in ff_err and "Outro" in ff_err

        # embed_metadata=False skips chapters
        untagged_mp3 = _tag_audio_bytes_in_ram(raw_mp3, "mp3", info, embed_metadata=False)
        assert untagged_mp3 == raw_mp3

        # 2. OggOpus (Xiph Vorbis Comment CHAPTERxxx / CHAPTERxxxNAME)
        opus_src = tmp_path / "src.opus"
        rc_gen, _, gen_err = run_ffmpeg_isolated(["-y", "-i", str(wav), "-c:a", "libopus", str(opus_src)])
        assert rc_gen == 0, gen_err
        tagged_opus = _tag_audio_bytes_in_ram(opus_src.read_bytes(), "opus", info, embed_metadata=True)
        ogg = OggOpus(io.BytesIO(tagged_opus))
        assert ogg["chapter001"] == ["00:00:00.000"]
        assert ogg["chapter001name"] == ["Intro"]
        assert ogg["chapter002"] == ["00:01:05.500"]
        assert ogg["chapter002name"] == ["Main Theme"]
        assert ogg["chapter003"] == ["00:02:00.000"]
        assert ogg["chapter003name"] == ["Outro"]

    def test_fast_ram_audio_pipeline_uses_chunked_range_headers(self, tmp_path, monkeypatch):
        import requests
        import downloader.audio_pipeline as ap
        from downloader.ffmpeg_worker import run_ffmpeg_isolated

        assert ap._parse_content_range_total("bytes 0-1048575/3433755") == 3433755
        assert ap._parse_content_range_total("bytes 0-10/*") is None
        assert ap._parse_content_range_total(None) is None

        try:
            # Build a valid small WebM/Opus payload
            wav = tmp_path / "src.wav"
            with wave.open(str(wav), "wb") as wf:
                wf.setnchannels(2)
                wf.setsampwidth(2)
                wf.setframerate(48000)
                wf.writeframes(_make_stereo_pcm(1.0, (440.0, 880.0)))
            webm = tmp_path / "src.webm"
            rc, _, err = run_ffmpeg_isolated(["-y", "-i", str(wav), "-c:a", "libopus", "-b:a", "128k", str(webm)])
            assert rc == 0, err
            payload = webm.read_bytes()
            total = len(payload)
            assert total > 4000

            seen_ranges: list[str] = []

            class _FakeResp:
                def __init__(self, start: int, end: int):
                    actual_end = min(end, total - 1)
                    self._slice = payload[start : actual_end + 1]
                    self.status_code = 206
                    self.headers = {
                        "Content-Range": f"bytes {start}-{actual_end}/{total}",
                        "Content-Length": str(len(self._slice)),
                    }
                    self.closed = False

                def iter_content(self, chunk_size: int = 65536):
                    # Serve in two pieces to also test streaming loop
                    mid = max(1, len(self._slice) // 2)
                    yield self._slice[:mid]
                    if mid < len(self._slice):
                        yield self._slice[mid:]

                def close(self):
                    self.closed = True

            def _fake_get(self_sess, url, headers=None, **kwargs):
                rng = (headers or {}).get("Range", "")
                seen_ranges.append(rng)
                assert rng.startswith("bytes="), f"Expected Range header, got {rng!r}"
                s_str, e_str = rng[6:].split("-", 1)
                start = int(s_str)
                # Deliberately cap each server 206 response to 4096 bytes to force multi-range iteration
                end = min(int(e_str), start + 4095)
                return _FakeResp(start, end)

            monkeypatch.setattr(requests.Session, "get", _fake_get)

            pre_info = {
                "id": "rngtest1234",
                "title": "Range Song",
                "artist": "Tester",
                "duration": 1.0,
                "formats": [{
                    "format_id": "251",
                    "url": "https://rr1---sn.googlevideo.com/videoplayback?itag=251",
                    "protocol": "https",
                    "acodec": "opus",
                    "vcodec": "none",
                    "abr": 128,
                    "filesize": total,
                }],
            }
            res = ap.try_fast_ram_audio_pipeline(
                pre_extracted_info=pre_info,
                format_id="251",
                target_format="opus",
                mp3_quality="best",
                output_dir=tmp_path,
                filename_template="%(artist)s - %(title)s.%(ext)s",
                embed_metadata=True,
                embed_thumbnail=False,
            )
            assert res is not None
            out_path, out_sz, _ = res
            assert out_path.is_file() and out_sz > 1000
            assert len(seen_ranges) >= 2
            assert seen_ranges[0].startswith("bytes=0-")
            assert abs(OggOpus(str(out_path)).info.length - 1.0) < 0.15
        finally:
            shutdown_persistent_worker()
