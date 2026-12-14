# -*- coding: utf-8 -*-
"""Tests for quick folders, SponsorBlock client, timeline trimmer/cutter, chapters, and WebBridge wiring."""

from __future__ import annotations

import math
import struct
import threading
import wave
from pathlib import Path

import pytest

from core.config import (
    MAX_QUICK_FOLDERS,
    format_quick_folder_name,
    load_app_config,
    normalize_quick_folders,
    save_app_config,
    validate_quick_folder_path,
)
from downloader.ffmpeg_worker import run_ffmpeg_isolated, shutdown_persistent_worker
from core.registry_store import RegistryStore
from core.sponsorblock import (
    SPONSORBLOCK_CATEGORIES,
    fetch_sponsorblock_segments,
    normalize_sponsorblock_segments,
)
from core.stream_parser import StreamParser
from downloader.media_cutter import (
    compute_kept_intervals,
    cut_and_trim_media_file,
    has_effective_trim_or_cut,
)
from ui.bridge import WebBridge
from ui.daemon_client import DaemonClient


def _make_wav_tone(path: Path, seconds: float = 5.0, sample_rate: int = 16000) -> None:
    n_samples = int(seconds * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n_samples):
            val = int(12000 * math.sin(2.0 * math.pi * 440.0 * i / sample_rate))
            frames.extend(struct.pack("<h", val))
        wf.writeframes(bytes(frames))


class TestQuickFoldersConfig:
    def test_format_quick_folder_name_truncation(self):
        assert format_quick_folder_name(r"C:\Users\User\Desktop") == "Desktop"
        assert format_quick_folder_name(r"C:\editing sfx\\") == "editing sfx"
        assert format_quick_folder_name(r"C:\12345678901234") == "12345678901234"  # exactly 14 chars
        assert format_quick_folder_name(r"C:\123456789012345") == "123456...012345"  # 15 chars -> 6...6
        assert format_quick_folder_name(r"C:\Users\User\ultralongfolderdownloads") == "ultral...nloads"
        assert format_quick_folder_name("C:\\") == "C:"

    def test_validate_quick_folder_path_strict_filters(self, tmp_path: Path):
        valid_dir = tmp_path / "editing sfx"
        valid_dir.mkdir()
        ok, resolved, err = validate_quick_folder_path(f'  "{valid_dir}"  ')
        assert ok is True and resolved == valid_dir.resolve() and err == ""

        # Reject empty / relative / UNC / illegal chars / reserved names / file path
        assert validate_quick_folder_path("")[0] is False
        assert validate_quick_folder_path("   ")[0] is False
        assert validate_quick_folder_path(r"relative\folder")[0] is False
        assert validate_quick_folder_path(r"\\server\share\dir")[0] is False
        assert validate_quick_folder_path(str(tmp_path / "bad*name"))[0] is False
        assert validate_quick_folder_path(str(tmp_path / "bad|name"))[0] is False
        assert validate_quick_folder_path(str(tmp_path / "CON"))[0] is False
        assert validate_quick_folder_path(str(tmp_path / "NUL" / "sub"))[0] is False

        file_path = tmp_path / "not_a_dir.txt"
        file_path.write_text("hi", encoding="utf-8")
        ok_f, _, err_f = validate_quick_folder_path(str(file_path))
        assert ok_f is False
        assert "файл" in err_f.lower()

        # Non-existent folder under valid drive passes syntax validation (bridge asks user to create)
        missing_dir = tmp_path / "brand_new_dir"
        ok_m, res_m, err_m = validate_quick_folder_path(str(missing_dir))
        assert ok_m is True and res_m == missing_dir.resolve() and err_m == ""

    def test_quick_folders_registry_persistence_and_dedup(self, isolated_registry: RegistryStore, tmp_path: Path):
        d1 = tmp_path / "Desktop"
        d2 = tmp_path / "ultralongfolderdownloads"
        d1.mkdir()
        d2.mkdir()

        save_app_config({"quick_folders": [str(d1), str(d1).lower(), str(d2), "bad*path"]})
        cfg = load_app_config()
        assert len(cfg["quick_folders"]) == 2
        assert normalize_quick_folders(cfg["quick_folders"]) == [str(d1.resolve()), str(d2.resolve())]


class TestWebBridgeQuickFolders:
    def _make_bridge(self) -> WebBridge:
        client = DaemonClient(pipe_name=r"\\.\pipe\ytdlp_nonexistent_test_qf")
        return WebBridge(daemon_client=client)

    def test_add_select_create_remove_flow(self, isolated_registry: RegistryStore, tmp_path: Path):
        bridge = self._make_bridge()
        try:
            existing = tmp_path / "editing sfx"
            existing.mkdir()
            long_missing = tmp_path / "ultralongfolderdownloads"

            # Add existing directory
            res = bridge.add_quick_folder(str(existing), create_if_missing=False)
            assert res["success"] is True
            assert res["already_present"] is False
            assert res["label"] == "editing sfx"
            assert bridge._current_dir == str(existing.resolve())
            assert len(res["quick_folders"]) == 1
            assert res["quick_folders"][0]["active"] is True

            # Duplicate add does not duplicate
            res_dup = bridge.add_quick_folder(str(existing), create_if_missing=False)
            assert res_dup["success"] is True
            assert res_dup["already_present"] is True
            assert len(res_dup["quick_folders"]) == 1

            # Missing directory without create_if_missing prompts instead of creating
            res_ask = bridge.add_quick_folder(str(long_missing), create_if_missing=False)
            assert res_ask["success"] is False
            assert res_ask["needs_create"] is True
            assert res_ask["label"] == "ultral...nloads"
            assert long_missing.exists() is False

            # Confirmed creation creates directory, adds truncated pill, and switches current_dir
            res_mk = bridge.add_quick_folder(str(long_missing), create_if_missing=True)
            assert res_mk["success"] is True
            assert res_mk["created"] is True
            assert res_mk["label"] == "ultral...nloads"
            assert long_missing.is_dir() is True
            assert len(res_mk["quick_folders"]) == 2
            assert bridge._current_dir == str(long_missing.resolve())

            # Switch back via select_quick_folder
            res_sel = bridge.select_quick_folder(str(existing))
            assert res_sel["success"] is True
            assert bridge._current_dir == str(existing.resolve())
            active_paths = [x["path"] for x in res_sel["quick_folders"] if x["active"]]
            assert active_paths == [str(existing.resolve())]

            # Remove quick folder
            res_rm = bridge.remove_quick_folder(str(long_missing))
            assert res_rm["success"] is True
            assert res_rm["removed"] is True
            assert len(res_rm["quick_folders"]) == 1

            # Reloaded config reflects removal
            assert len(load_app_config()["quick_folders"]) == 1

            # pick_folder_path returns chosen dir without mutating current_dir
            picked_dir = tmp_path / "picked_folder"
            picked_dir.mkdir()
            prev_dir = bridge._current_dir
            import ui.bridge as bridge_mod
            orig_picker = bridge_mod.choose_directory_dialog
            bridge_mod.choose_directory_dialog = lambda **kw: picked_dir
            try:
                pick_res = bridge.pick_folder_path()
            finally:
                bridge_mod.choose_directory_dialog = orig_picker
            assert pick_res == {"success": True, "path": str(picked_dir.resolve())}
            assert bridge._current_dir == prev_dir
        finally:
            bridge._pipeline.close()
            bridge._downloader.shutdown()


class TestSponsorBlockClient:
    def test_normalize_all_categories_and_poi(self):
        raw = [
            {"UUID": "u1", "category": "sponsor", "actionType": "skip", "segment": [10.0, 25.5]},
            {"UUID": "u1", "category": "sponsor", "actionType": "skip", "segment": [10.0, 25.5]},  # dup
            {"UUID": "u2", "category": "poi_highlight", "actionType": "poi", "segment": [42.0, 42.0]},
            {"UUID": "u3", "category": "chapter", "actionType": "chapter", "segment": [0.0, 50.0], "description": "Вступление"},
            {"UUID": "u4", "category": "outro", "actionType": "skip", "segment": [95.0, 150.0]},  # clamped to dur=100
            {"UUID": "u5", "category": "filler", "actionType": "skip", "segment": [50.0, 49.0]},  # invalid end <= start
            {"UUID": "u6", "category": "selfpromo", "actionType": "skip", "segment": [float("nan"), 10.0]},
        ]
        norm = normalize_sponsorblock_segments(raw, duration=100.0)
        ids = [s["uuid"] for s in norm]
        assert ids == ["u3", "u1", "u2", "u4"]

        by_id = {s["uuid"]: s for s in norm}
        assert by_id["u1"]["is_cuttable"] is True
        assert by_id["u1"]["is_poi"] is False
        assert by_id["u2"]["is_poi"] is True
        assert by_id["u2"]["is_cuttable"] is False
        assert by_id["u3"]["is_cuttable"] is False
        assert by_id["u3"]["label"] == "Вступление"
        assert by_id["u4"]["end_time"] == 100.0
        assert len(SPONSORBLOCK_CATEGORIES) >= 12

    def test_fetch_sponsorblock_404_returns_empty(self, monkeypatch):
        import urllib.error

        class FakeOpener:
            def open(self, req, timeout=None):
                raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)

        monkeypatch.setattr("core.sponsorblock.urllib.request.build_opener", lambda *a, **kw: FakeOpener())
        assert fetch_sponsorblock_segments("dQw4w9WgXcQ", duration=200.0) == []


class TestMediaCutterAndBridgeTrim:
    def test_compute_kept_intervals_logic(self):
        assert has_effective_trim_or_cut(100.0, 0.0, 100.0, []) is False
        assert has_effective_trim_or_cut(100.0, 5.0, 100.0, []) is True
        assert has_effective_trim_or_cut(100.0, 0.0, 100.0, [(10.0, 20.0)]) is True

        # Overlapping cuts + out-of-range cut
        kept = compute_kept_intervals(
            duration=100.0,
            trim_start=5.0,
            trim_end=90.0,
            cut_segments=[(0.0, 3.0), (15.0, 30.0), (25.0, 40.0), (60.0, 70.0), (95.0, 99.0)],
        )
        assert kept == [(5.0, 15.0), (40.0, 60.0), (70.0, 90.0)]

        # 100% cut raises ValueError
        with pytest.raises(ValueError):
            compute_kept_intervals(duration=60.0, trim_start=10.0, trim_end=20.0, cut_segments=[(5.0, 25.0)])

    def test_real_ffmpeg_trim_and_multi_segment_concat_cut(self, tmp_path: Path):
        wav = tmp_path / "src.wav"
        opus = tmp_path / "src.opus"
        _make_wav_tone(wav, seconds=6.0)
        try:
            rc, _, err = run_ffmpeg_isolated(["-y", "-i", str(wav), "-c:a", "libopus", "-b:a", "64k", str(opus)])
            assert rc == 0, err
            orig_size = opus.stat().st_size

            # 1) Single trim: keep [1.0, 4.0]
            trimmed_copy = tmp_path / "trim_only.opus"
            trimmed_copy.write_bytes(opus.read_bytes())
            out_trim = cut_and_trim_media_file(
                trimmed_copy,
                duration=6.0,
                trim_start=1.0,
                trim_end=4.0,
                cut_segments=[],
            )
            assert out_trim == trimmed_copy
            assert trimmed_copy.is_file()
            assert 0 < trimmed_copy.stat().st_size < orig_size

            # 2) Multi-segment SponsorBlock cut: keep [0.5, 2.0] + [3.5, 5.5]
            sb_copy = tmp_path / "sb_cut.opus"
            sb_copy.write_bytes(opus.read_bytes())
            out_sb = cut_and_trim_media_file(
                sb_copy,
                duration=6.0,
                trim_start=0.5,
                trim_end=5.5,
                cut_segments=[(2.0, 3.5)],
            )
            assert out_sb == sb_copy
            assert sb_copy.is_file()
            assert 0 < sb_copy.stat().st_size < orig_size
        finally:
            shutdown_persistent_worker()

    def test_stream_parser_normalizes_chapters_and_bridge_forwards_trim_opts(
        self, isolated_registry: RegistryStore, monkeypatch
    ):
        raw = {
            "id": "abc12345678",
            "title": "Test Chapters",
            "uploader": "Author",
            "duration": 600,
            "chapters": [
                {"title": "Intro", "start_time": 0, "end_time": 60},
                {"title": "Main", "start_time": 60},
                {"title": "End", "start_time": 500, "end_time": 700},
            ],
            "formats": [
                {"format_id": "137", "vcodec": "avc1", "acodec": "none", "height": 1080, "fps": 30, "filesize": 100_000_000},
                {"format_id": "136", "vcodec": "avc1", "acodec": "none", "height": 720, "fps": 30, "filesize": 50_000_000},
                {"format_id": "134", "vcodec": "avc1", "acodec": "none", "height": 360, "fps": 30, "filesize": 20_000_000},
                {"format_id": "251", "vcodec": "none", "acodec": "opus", "abr": 160, "filesize": 10_000_000},
            ],
        }
        summary = StreamParser.parse(raw)
        assert len(summary.chapters) == 3
        assert summary.chapters[1]["end_time"] == 500.0
        assert summary.chapters[2]["end_time"] == 600.0
        assert len(summary.to_dict()["chapters"]) == 3

        client = DaemonClient(pipe_name=r"\\.\pipe\ytdlp_nonexistent_test_trim")
        bridge = WebBridge(daemon_client=client)
        try:
            bridge._last_summary = summary
            bridge._last_clean_url = "https://www.youtube.com/watch?v=abc12345678"

            # Reject invalid end <= start
            bad = bridge.start_download("audio_opus", {"start": 100, "end": 50})
            assert bad["success"] is False

            # Reject 100% cut
            bad_all = bridge.start_download("audio_opus", {"start": 10, "end": 30, "cut_segments": [[0, 60]]})
            assert bad_all["success"] is False

            # Valid trim + SB cut forwards kwargs to Downloader.download
            captured = {}
            done = threading.Event()

            def fake_download(*args, **kwargs):
                captured.update(kwargs)
                done.set()
                from downloader.manager import DownloadResult
                return DownloadResult(success=False, error="stop-test")

            monkeypatch.setattr(bridge._downloader, "download", fake_download)
            ok = bridge.start_download("audio_opus", {"start": 60, "end": 500, "cut_segments": [[100, 140]]})
            assert ok["success"] is True
            assert "01:00–08:20" in ok["format_label"]
            assert "-SB:1" in ok["format_label"]
            assert done.wait(timeout=2.0)
            assert captured["trim_start"] == 60.0
            assert captured["trim_end"] == 500.0
            assert captured["cut_segments"] == [(100.0, 140.0)]
        finally:
            bridge._pipeline.close()
            bridge._downloader.shutdown()


class TestOnePassVideoFinalizeAndProxyFixes:
    def test_one_pass_merger_embeds_chapters_metadata_and_webp_cover_in_single_ffmpeg_call(self, tmp_path, monkeypatch):
        from PIL import Image
        from mutagen.mp4 import MP4
        from downloader.engine import RobustYoutubeDL
        from yt_dlp.postprocessor.ffmpeg import FFmpegMergerPP, FFmpegMetadataPP
        from yt_dlp.postprocessor.embedthumbnail import EmbedThumbnailPP
        import downloader.ytdlp_hooks as hooks

        wav = tmp_path / "src.wav"
        _make_wav_tone(wav, seconds=3.0, sample_rate=48000)
        vid_mp4 = tmp_path / "v.f137.mp4"
        aud_webm = tmp_path / "a.f251.webm"
        thumb_webp = tmp_path / "cover.webp"
        frame_jpg = tmp_path / "frame.jpg"
        Image.new("RGB", (320, 180), color=(40, 120, 180)).save(thumb_webp, "WEBP")
        Image.new("RGB", (320, 180), color=(20, 60, 110)).save(frame_jpg, "JPEG", quality=85)

        try:
            # Synthesize tiny 3s MJPEG MP4 video + Opus WebM audio via embedded _ffmpeg.pyd
            rc1, _, e1 = run_ffmpeg_isolated([
                "-y", "-loop", "1", "-framerate", "10", "-t", "3", "-i", str(frame_jpg),
                "-c:v", "copy", str(vid_mp4),
            ])
            assert rc1 == 0, e1
            rc2, _, e2 = run_ffmpeg_isolated([
                "-y", "-i", str(wav), "-c:a", "libopus", "-b:a", "96k", str(aud_webm),
            ])
            assert rc2 == 0, e2

            # Count every _ffmpeg.pyd invocation during the full post-processing pipeline
            ff_calls = []
            orig_runner = hooks._get_embedded_ffmpeg_runner()

            def _counting_runner(cmd):
                ff_calls.append(list(cmd))
                return orig_runner(cmd)

            monkeypatch.setattr(hooks, "_get_embedded_ffmpeg_runner", lambda: _counting_runner)

            out_mp4 = tmp_path / "final.mp4"
            with RobustYoutubeDL({
                "quiet": True,
                "postprocessor_args": {"merger": ["-c:a", "aac", "-b:a", "128k"]},
                "postprocessors": [
                    {"key": "FFmpegMetadata", "add_chapters": True, "add_metadata": True},
                    {"key": "EmbedThumbnail"},
                ],
            }) as ydl:
                info = {
                    "filepath": str(out_mp4),
                    "ext": "mp4",
                    "title": "OnePass Demo",
                    "uploader": "ChannelX",
                    "upload_date": "20261215",
                    "duration": 3.0,
                    "chapters": [
                        {"title": "Start", "start_time": 0.0, "end_time": 1.5},
                        {"title": "Finish", "start_time": 1.5, "end_time": 3.0},
                    ],
                    "thumbnails": [{"filepath": str(thumb_webp)}],
                    "__files_to_merge": [str(vid_mp4), str(aud_webm)],
                    "requested_formats": [
                        {"filepath": str(vid_mp4), "vcodec": "mp4v", "acodec": "none", "protocol": "https"},
                        {"filepath": str(aud_webm), "vcodec": "none", "acodec": "opus", "protocol": "https"},
                    ],
                }
                FFmpegMergerPP(ydl).run(info)
                assert info.get("__audio_transcoded") is True
                assert info.get("__metadata_embedded") is True
                assert info.get("__thumbnail_embedded") is True

                # Subsequent Metadata & EmbedThumbnail PPs must short-circuit with ZERO extra FFmpeg calls!
                FFmpegMetadataPP(ydl, add_chapters=True, add_metadata=True).run(info)
                EmbedThumbnailPP(ydl).run(info)

            assert len(ff_calls) == 1, f"Expected 1 FFmpeg call, got {len(ff_calls)}"
            assert out_mp4.is_file() and out_mp4.stat().st_size > 0
            mp4_tags = MP4(str(out_mp4))
            assert mp4_tags.get("\xa9nam") == ["OnePass Demo"]
            assert mp4_tags.get("\xa9ART") == ["ChannelX"]
            assert mp4_tags.get("covr") and len(mp4_tags["covr"]) == 1
        finally:
            shutdown_persistent_worker()

    def test_proxy_state_has_any_nodes_and_legacy_mirror_keeps_default(self, isolated_registry: RegistryStore):
        from network.proxy_manager import ProxyManager
        from network.models import ProxyNode

        pm = ProxyManager(store=isolated_registry, auto_start=False)
        node = ProxyNode(tag="nl-1", type="vless", server="1.2.3.4", server_port=443, country="NL", is_alive=True, is_active=True, latency_yt=120, available_services=["youtube", "youtube_music"])
        pm.profiles["default"].nodes = [node]
        pm.profiles["default"].current_node_tag = "nl-1"
        pm.profiles["default"].shared_node_tag = "nl-1"
        pm.shared_port_enabled = True
        pm.save()

        ok, err, p2 = pm.create_profile(name="Empty Custom", source_type="custom", custom_text="")
        assert ok is True and p2 is not None
        pm.set_shared_profile("default")
        pm.active_profile_id = p2.id
        pm.save()

        st = pm.get_state_dict()
        assert st["has_nodes"] is False
        assert st["has_any_nodes"] is True
        # Legacy top-level SourceType must remain mirrored from default, not clobbered by custom p2
        assert isolated_registry.get_str("Proxy", "SourceType") == "url"

    def test_mp4_muxer_rejects_fragmented_fmp4_and_codec_detects_mp3_in_mp4(self, tmp_path):
        import struct
        from PIL import Image
        from downloader.mp4_muxer import remux_mp4, rebuild_box
        from downloader.ytdlp_hooks import in_process_get_audio_codec

        # 1) Fragmented fMP4 (moof + multiple mdat) MUST be rejected so One-Pass FFmpeg handles it
        fmp4_v = tmp_path / "frag_v.mp4"
        fmp4_a = tmp_path / "frag_a.m4a"
        fake_fmp4 = (
            rebuild_box(b"ftyp", b"isom\x00\x00\x02\x00isom")
            + rebuild_box(b"moov", rebuild_box(b"mvex", b"\x00" * 8))
            + rebuild_box(b"moof", b"\x00" * 16)
            + rebuild_box(b"mdat", b"\x11" * 32)
            + rebuild_box(b"moof", b"\x00" * 16)
            + rebuild_box(b"mdat", b"\x22" * 32)
        )
        fmp4_v.write_bytes(fake_fmp4)
        fmp4_a.write_bytes(fake_fmp4)
        out_fmp4 = tmp_path / "should_not_exist.mp4"
        assert remux_mp4(fmp4_v, fmp4_a, out_fmp4) is False
        assert not out_fmp4.exists()

        # 3) Legacy "aac" audio format normalizes to "m4a" (supports EmbedThumbnail + iTunes metadata)
        from core.options import build_ydl_options
        aac_opts = build_ydl_options(staging_dir=tmp_path, is_audio=True, audio_format="aac", embed_thumbnail=True)
        aac_pp_keys = [pp.get("key") for pp in aac_opts.get("postprocessors", [])]
        extract_pp = next(pp for pp in aac_opts["postprocessors"] if pp.get("key") == "FFmpegExtractAudio")
        assert extract_pp["preferredcodec"] == "m4a"
        assert "EmbedThumbnail" in aac_pp_keys

        # 2) MP4 containing video esds (mp4v) + MP3 audio esds (mp4a/0x6b) must detect "mp3", not "aac"
        wav = tmp_path / "tone.wav"
        _make_wav_tone(wav, seconds=1.0, sample_rate=44100)
        mp3 = tmp_path / "a.mp3"
        vid = tmp_path / "v.mp4"
        muxed = tmp_path / "v_mp3.mp4"
        frame_jpg = tmp_path / "f.jpg"
        Image.new("RGB", (64, 64), (10, 20, 30)).save(frame_jpg, "JPEG")
        try:
            rc1, _, e1 = run_ffmpeg_isolated(["-y", "-i", str(wav), "-c:a", "libmp3lame", "-b:a", "128k", str(mp3)])
            assert rc1 == 0, e1
            rc2, _, e2 = run_ffmpeg_isolated(["-y", "-loop", "1", "-framerate", "10", "-t", "1", "-i", str(frame_jpg), "-c:v", "copy", str(vid)])
            assert rc2 == 0, e2
            rc3, _, e3 = run_ffmpeg_isolated(["-y", "-i", str(vid), "-i", str(mp3), "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-movflags", "+faststart", str(muxed)])
            assert rc3 == 0, e3
            assert in_process_get_audio_codec(muxed) == "mp3"
        finally:
            shutdown_persistent_worker()


