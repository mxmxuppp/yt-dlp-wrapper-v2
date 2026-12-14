# -*- coding: utf-8 -*-
"""Tests for ScraperPipeline cooperative cancellation, WebBridge, and UI arg parsing."""

from __future__ import annotations

import time
import threading
import pytest

from core.registry_store import RegistryStore
from scraper.pipeline import ScraperPipeline
from scraper.cache import MetadataCache
from scraper.models import Platform, MediaMetadata, clean_ytm_author
from scraper.ytdlp_fallback import YtdlpFallback
from downloader.engine import RobustYoutubeDL
from ui.bridge import WebBridge
from ui.daemon_client import DaemonClient
from ui.window import parse_ui_args


class TestScraperPipeline:
    def test_detect_platform_youtube_only(self):
        pipe = ScraperPipeline(cache=MetadataCache())
        try:
            assert pipe.detect_platform("https://www.youtube.com/watch?v=abc") == Platform.YOUTUBE
            assert pipe.detect_platform("https://youtu.be/abc") == Platform.YOUTUBE
            assert pipe.detect_platform("https://music.youtube.com/watch?v=abc") == Platform.YOUTUBE_MUSIC
            assert pipe.detect_platform("https://www.instagram.com/reel/123/") == Platform.OTHER
        finally:
            pipe.close()

    def test_cooperative_cancel_returns_quickly(self, monkeypatch):
        pipe = ScraperPipeline(cache=MetadataCache())

        def slow_scrape(*args, **kwargs):
            time.sleep(3.0)
            return MediaMetadata(id="slow", title="Slow", webpage_url="https://www.youtube.com/watch?v=slow")

        monkeypatch.setattr(pipe.youtube_scraper, "scrape", slow_scrape)
        monkeypatch.setattr(pipe.ytdlp_fallback, "extract", slow_scrape)
        monkeypatch.setattr(pipe, "is_direct_allowed", lambda svc: True)

        cancel_ev = threading.Event()
        threading.Timer(0.12, cancel_ev.set).start()

        t0 = time.time()
        try:
            res = pipe.scrape(
                "https://www.youtube.com/watch?v=slow1234567",
                use_cache=False,
                cancel_event=cancel_ev,
            )
        finally:
            pipe.close()

        elapsed = time.time() - t0
        assert res.success is False
        assert res.error_code == "CANCELLED"
        assert elapsed < 0.8

    def test_rotates_via_safehop_instead_of_settling_for_360p_stub(self, monkeypatch):
        from scraper.models import StreamFormat

        class FakeProxyManager:
            def __init__(self):
                self.http_proxy_url = "http://127.0.0.1:12211"
                self.current_country = "KR"
                self.current_node_tag = "node-kr-flagged"
                self.rotations = 0

            def is_direct_allowed(self, svc):
                return False

            def ensure_running(self):
                return True

            def rotate_safe_region(self):
                self.rotations += 1
                self.current_country = "NL"
                self.current_node_tag = f"node-nl-{self.rotations}"
                return "NL"

        pm = FakeProxyManager()
        pipe = ScraperPipeline(proxy_manager=pm, cache=MetadataCache(), max_retries=2)

        def fake_scrape(url, session=None, proxy_url=None, timeout=6.0, client_profile=None):
            if pm.rotations == 0:
                # Initial flagged proxy only returns 1 progressive 360p SABR fallback
                return MediaMetadata(
                    id="vid12345678",
                    title="Degraded",
                    formats=[StreamFormat(format_id="18", url="https://ex/18", height=360, has_video=True, has_audio=True)],
                )
            # After Safe-Hop rotation, VISIONOS returns full adaptive streams
            return MediaMetadata(
                id="vid12345678",
                title="Full 2K",
                formats=[
                    StreamFormat(format_id="308", url="https://ex/308", height=1440, has_video=True, has_audio=False),
                    StreamFormat(format_id="251", url="https://ex/251", has_video=False, has_audio=True),
                ],
            )

        monkeypatch.setattr(pipe.youtube_scraper, "scrape", fake_scrape)
        monkeypatch.setattr(pipe.ytdlp_fallback, "extract", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("ytdlp failed")))

        try:
            res = pipe.scrape("https://www.youtube.com/watch?v=vid12345678", use_cache=False)
        finally:
            pipe.close()

        assert res.success is True
        assert pm.rotations == 1
        assert res.data is not None
        assert res.data.has_rich_formats is True
        assert any(f.height == 1440 for f in res.data.formats)

    def test_degraded_360p_returned_only_after_safehop_exhausted_and_not_cached(self, monkeypatch):
        from scraper.models import StreamFormat

        class FakeProxyManager:
            def __init__(self):
                self.http_proxy_url = "http://127.0.0.1:12211"
                self.current_country = "KR"
                self.current_node_tag = "node-1"
                self.rotations = 0

            def is_direct_allowed(self, svc):
                return False

            def ensure_running(self):
                return True

            def rotate_safe_region(self):
                self.rotations += 1
                return "DE"

        pm = FakeProxyManager()
        cache = MetadataCache()
        pipe = ScraperPipeline(proxy_manager=pm, cache=cache, max_retries=2)
        stub_meta = MediaMetadata(
            id="only360aaaa",
            title="Only 360p",
            formats=[StreamFormat(format_id="18", url="https://ex/18", height=360, has_video=True, has_audio=True)],
        )
        monkeypatch.setattr(pipe.youtube_scraper, "scrape", lambda *a, **kw: stub_meta)
        monkeypatch.setattr(pipe.ytdlp_fallback, "extract", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("ytdlp failed")))

        url = "https://www.youtube.com/watch?v=only360aaaa"
        try:
            res = pipe.scrape(url, use_cache=True)
        finally:
            pipe.close()

        assert res.success is True
        assert pm.rotations == 2
        assert res.data is not None
        assert len(res.data.formats) == 1
        assert cache.get(url) is None

    def test_bridge_ignores_non_rich_daemon_cache(self, isolated_registry: RegistryStore, monkeypatch):
        from scraper.models import StreamFormat, ScrapeResult

        stub_dict = MediaMetadata(
            id="abc12345678",
            title="Cached 360p",
            formats=[StreamFormat(format_id="18", url="https://ex/18", height=360, has_video=True, has_audio=True)],
        ).to_dict()
        rich_meta = MediaMetadata(
            id="abc12345678",
            title="Live 2K",
            formats=[
                StreamFormat(format_id="308", url="https://ex/308", height=1440, has_video=True, has_audio=False),
                StreamFormat(format_id="251", url="https://ex/251", has_video=False, has_audio=True),
            ],
        )

        fake_client = DaemonClient(pipe_name=r"\\.\pipe\yt_dlp_wrapper_nonexistent_test_pipe")
        bridge = WebBridge(window=None, daemon_client=fake_client)
        monkeypatch.setattr(fake_client, "get_metadata", lambda u: stub_dict)
        monkeypatch.setattr(bridge._pipeline, "scrape", lambda u, **kw: ScrapeResult(success=True, data=rich_meta))

        try:
            res = bridge.scrape_url("https://www.youtube.com/watch?v=abc12345678")
        finally:
            bridge._pipeline.close()
            bridge._downloader.shutdown()

        assert res["success"] is True
        assert res["summary"]["title"] == "Live 2K"
        assert any(o["height"] == 1440 for o in res["summary"]["video_options"])

    def test_direct_allowed_does_not_race_proxy_before_direct_fails(self, monkeypatch):
        from scraper.models import StreamFormat

        class FakeProxyManager:
            def __init__(self):
                self.http_proxy_url = "http://127.0.0.1:12211"
                self.current_country = "NL"
                self.current_node_tag = "node-nl-1"

            def is_direct_allowed(self, svc):
                return True

            def ensure_running(self):
                return True

            def rotate_safe_region(self):
                return "NL"

        seen_proxies: list = []

        def fake_scrape(url, session=None, proxy_url=None, timeout=6.0, client_profile=None):
            seen_proxies.append(proxy_url)
            return MediaMetadata(
                id="dir12345678",
                title="Direct Video",
                formats=[
                    StreamFormat(format_id="308", url="https://ex/308", height=1440, has_video=True, has_audio=False),
                    StreamFormat(format_id="251", url="https://ex/251", has_video=False, has_audio=True),
                ],
            )

        pm = FakeProxyManager()
        pipe = ScraperPipeline(proxy_manager=pm, cache=MetadataCache())
        monkeypatch.setattr(pipe.youtube_scraper, "scrape", fake_scrape)
        monkeypatch.setattr(pipe.ytdlp_fallback, "extract", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("skip")))

        try:
            res = pipe.scrape("https://www.youtube.com/watch?v=dir12345678", use_cache=False)
        finally:
            pipe.close()

        assert res.success is True
        assert res.used_proxy is False
        assert seen_proxies and all(p is None for p in seen_proxies)

    def test_fast_innertube_win_does_not_spawn_ytdlp(self, monkeypatch):
        from scraper.models import StreamFormat

        ytdlp_calls = []
        pipe = ScraperPipeline(cache=MetadataCache())
        monkeypatch.setattr(pipe, "is_direct_allowed", lambda svc: True)
        monkeypatch.setattr(
            pipe.youtube_scraper,
            "scrape",
            lambda *a, **kw: MediaMetadata(
                id="fast1234567",
                title="Fast",
                formats=[
                    StreamFormat(format_id="137", url="https://ex/137", height=1080, has_video=True, has_audio=False),
                    StreamFormat(format_id="251", url="https://ex/251", has_video=False, has_audio=True),
                ],
            ),
        )
        monkeypatch.setattr(pipe.ytdlp_fallback, "extract", lambda *a, **kw: ytdlp_calls.append(a))

        try:
            res = pipe.scrape("https://www.youtube.com/watch?v=fast1234567", use_cache=False)
        finally:
            pipe.close()

        assert res.success is True
        assert ytdlp_calls == []

    def test_no_pool_starvation_after_many_hung_scrapes(self, monkeypatch):
        from scraper.models import StreamFormat

        pipe = ScraperPipeline(cache=MetadataCache(), overall_timeout=10.0)
        monkeypatch.setattr(pipe, "is_direct_allowed", lambda svc: True)

        hang_mode = {"hang": True}

        def fake_scrape(*args, **kwargs):
            if hang_mode["hang"]:
                time.sleep(3.0)
            return MediaMetadata(
                id="ok123456789",
                title="Recovered",
                formats=[
                    StreamFormat(format_id="137", url="https://ex/137", height=1080, has_video=True, has_audio=False),
                    StreamFormat(format_id="251", url="https://ex/251", has_video=False, has_audio=True),
                ],
            )

        monkeypatch.setattr(pipe.youtube_scraper, "scrape", fake_scrape)
        monkeypatch.setattr(pipe.ytdlp_fallback, "extract", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("skip")))

        try:
            # Fire 10 hung scrapes (more than old max_workers=8) and cancel each quickly
            for idx in range(10):
                ev = threading.Event()
                threading.Timer(0.03, ev.set).start()
                r = pipe.scrape(f"https://www.youtube.com/watch?v=hang{idx:07d}", use_cache=False, cancel_event=ev)
                assert r.error_code == "CANCELLED"

            # Next healthy scrape must complete immediately without waiting for hung workers
            hang_mode["hang"] = False
            t0 = time.monotonic()
            ok = pipe.scrape("https://www.youtube.com/watch?v=ok123456789", use_cache=False)
            elapsed = time.monotonic() - t0
        finally:
            pipe.close()

        assert ok.success is True
        assert elapsed < 0.6

    def test_overall_timeout_prevents_infinite_scrape(self, monkeypatch):
        pipe = ScraperPipeline(cache=MetadataCache(), max_retries=3, overall_timeout=1.0)
        monkeypatch.setattr(pipe, "is_direct_allowed", lambda svc: True)
        monkeypatch.setattr(pipe.youtube_scraper, "scrape", lambda *a, **kw: time.sleep(4.0))
        monkeypatch.setattr(pipe.ytdlp_fallback, "extract", lambda *a, **kw: time.sleep(4.0))

        t0 = time.monotonic()
        try:
            res = pipe.scrape("https://www.youtube.com/watch?v=tout1234567", use_cache=False, timeout=1.0)
        finally:
            pipe.close()
        elapsed = time.monotonic() - t0

        assert res.success is False
        assert res.error_code == "TIMEOUT"
        assert elapsed < 1.8

    def test_playlist_url_forces_extract_flat_for_ytdlp(self, monkeypatch):
        from scraper.models import PlaylistEntry

        captured = {}
        pipe = ScraperPipeline(cache=MetadataCache(), max_retries=0)
        monkeypatch.setattr(pipe, "is_direct_allowed", lambda svc: True)
        monkeypatch.setattr(pipe.youtube_scraper, "scrape", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("no innertube")))

        def fake_extract(url, proxy_url=None, extract_flat=False, cancel_event=None):
            captured["extract_flat"] = extract_flat
            return MediaMetadata(
                id="PL123456789012",
                title="Playlist",
                is_playlist=True,
                entries=[PlaylistEntry(id="vid12345678", title="One", url="https://www.youtube.com/watch?v=vid12345678")],
            )

        monkeypatch.setattr(pipe.ytdlp_fallback, "extract", fake_extract)
        try:
            res = pipe.scrape("https://www.youtube.com/playlist?list=PL123456789012", use_cache=False)
        finally:
            pipe.close()

        assert res.success is True
        assert captured.get("extract_flat") is True

    def test_ytdlp_fallback_respects_cancel_between_authed_and_anon_passes(self, monkeypatch, tmp_path):
        import contextlib
        import yt_dlp

        class FakeCookieMgr:
            is_ready = True

            @contextlib.contextmanager
            def netscape_temp_file(self):
                p = tmp_path / "c.txt"
                p.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
                yield p

        calls = []
        cancel_ev = threading.Event()

        class FakeYDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download=False):
                calls.append(bool(self.opts.get("cookiefile")))
                cancel_ev.set()
                raise yt_dlp.utils.ExtractorError("Sign in to confirm you're not a bot")

        monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
        fb = YtdlpFallback(cookie_manager=FakeCookieMgr())
        with pytest.raises(Exception):
            fb.extract("https://www.youtube.com/watch?v=abc12345678", cancel_event=cancel_ev)

        assert calls == [True]


class TestWebBridgeAndWindowArgs:
    def test_parse_ui_args(self):
        parsed = parse_ui_args([
            "--ui",
            "--url", "https://youtu.be/dQw4w9WgXcQ",
            "--open-dir", r"C:\Temp",
            "--mode", "audio",
            "--shift",
            "--settings",
        ])
        assert parsed["url"] == "https://youtu.be/dQw4w9WgXcQ"
        assert parsed["dir"] == r"C:\Temp"
        assert parsed["mode"] == "audio"
        assert parsed["shift"] is True
        assert parsed["open_settings"] is True

    def test_bridge_settings_and_cancel_scrape(self, isolated_registry: RegistryStore):
        # Use unreachable pipe so DaemonClient gracefully returns None without hitting production daemon
        fake_client = DaemonClient(pipe_name=r"\\.\pipe\yt_dlp_wrapper_nonexistent_test_pipe")
        bridge = WebBridge(window=None, daemon_client=fake_client)
        try:
            # Verify initial state & settings
            post = bridge.get_postprocess_state()
            assert "embed_thumbnail" in post
            assert "sub_langs" in post

            updated = bridge.toggle_postprocess_setting("download_subs")
            assert updated["download_subs"] is True

            dl_set = bridge.get_download_settings_state()
            assert dl_set["default_video_format"] == "mp4"
            assert dl_set["default_audio_format"] == "opus"

            # Cancel active scrape increments scrape_id and sets cancel event
            ev = threading.Event()
            bridge._active_scrape_cancel = ev
            prev_id = bridge._active_scrape_id
            res = bridge.cancel_scrape()
            assert res["success"] is True
            assert ev.is_set() is True
            assert bridge._active_scrape_id == prev_id + 1

            # Reject Instagram URL in scrape_url
            bad = bridge.scrape_url("https://www.instagram.com/reel/CxYz12345/")
            assert bad["success"] is False

            # Download status when idle
            assert bridge.is_download_active() is False

            # Auto-close setting cycle and direct set (0=immediate, 1..30s, 31/never=never)
            assert dl_set["auto_close_after_download"] == "never"
            assert bridge.cycle_auto_close_after_download()["auto_close_after_download"] == "immediate"
            assert bridge.cycle_auto_close_after_download()["auto_close_after_download"] == "2"
            assert bridge.set_auto_close_after_download("1")["auto_close_after_download"] == "1"
            assert bridge.set_auto_close_after_download("17")["auto_close_after_download"] == "17"
            assert bridge.set_auto_close_after_download("30")["auto_close_after_download"] == "30"
            assert bridge.set_auto_close_after_download("31")["auto_close_after_download"] == "never"
            assert bridge.set_auto_close_after_download("0")["auto_close_after_download"] == "immediate"
            assert bridge.set_auto_close_after_download("invalid")["auto_close_after_download"] == "never"

            # Post-hide callback notifies JS onWindowHidden
            eval_calls = []
            bridge._eval_js = lambda code: eval_calls.append(code)
            bridge._on_window_hidden()
            assert any("onWindowHidden" in c for c in eval_calls)
        finally:
            bridge._pipeline.close()
            bridge._downloader.shutdown()


class TestYtmTopicFilter:
    def test_clean_ytm_author_variants(self):
        assert clean_ytm_author("Daft Punk - Topic") == "Daft Punk"
        assert clean_ytm_author("Кино — Topic") == "Кино"
        assert clean_ytm_author("Artist – topic ") == "Artist"
        assert clean_ytm_author("Regular Channel") == "Regular Channel"
        assert clean_ytm_author("- Topic") == "- Topic"
        assert clean_ytm_author("") == ""

    def test_metadata_to_ytdlp_dict_strips_topic_only_for_ytm(self):
        ytm_meta = MediaMetadata(
            id="abc12345678",
            title="Track Name",
            author="Artist Name - Topic",
            platform=Platform.YOUTUBE_MUSIC,
            webpage_url="https://music.youtube.com/watch?v=abc12345678",
        )
        ytm_d = ytm_meta.to_ytdlp_dict()
        assert ytm_d["artist"] == "Artist Name"
        assert ytm_d["uploader"] == "Artist Name"
        assert ytm_d["channel"] == "Artist Name"

        yt_meta = MediaMetadata(
            id="xyz12345678",
            title="Video Name",
            author="Artist Name - Topic",
            platform=Platform.YOUTUBE,
            webpage_url="https://www.youtube.com/watch?v=xyz12345678",
        )
        yt_d = yt_meta.to_ytdlp_dict()
        assert yt_d["uploader"] == "Artist Name - Topic"
        assert "artist" not in yt_d

    def test_ytdlp_fallback_normalizes_ytm_topic_author(self):
        fb = YtdlpFallback()
        meta = fb._normalize_ytdlp_info(
            {
                "id": "abc12345678",
                "title": "Song",
                "uploader": "Some Band - Topic",
                "channel": "Some Band - Topic",
                "webpage_url": "https://music.youtube.com/watch?v=abc12345678",
                "formats": [],
            },
            elapsed=10,
            proxy_url=None,
            original_url="https://music.youtube.com/watch?v=abc12345678",
        )
        assert meta.platform == Platform.YOUTUBE_MUSIC
        assert meta.author == "Some Band"

    def test_robust_ytdl_process_info_strips_topic_for_ytm(self, monkeypatch):
        captured = {}
        monkeypatch.setattr("yt_dlp.YoutubeDL.process_info", lambda self, info: captured.update(info) or info)
        with RobustYoutubeDL({"quiet": True, "strip_ytm_topic": True}) as ydl:
            ydl.process_info({
                "id": "abc12345678",
                "title": "Song",
                "uploader": "Artist — Topic",
                "channel": "Artist - Topic",
                "artist": "Artist - Topic",
                "artists": ["Artist - Topic", "Guest - Topic"],
                "webpage_url": "https://music.youtube.com/watch?v=abc12345678",
            })
        assert captured["uploader"] == "Artist"
        assert captured["channel"] == "Artist"
        assert captured["artist"] == "Artist"
        assert captured["artists"] == ["Artist", "Guest"]


class TestAudioCodecAndSubtitlesFix:
    def test_subtitle_languages_include_translations_and_robust_ytdl_keeps_them(self):
        from scraper.models import SubtitleTrack

        meta = MediaMetadata(
            id="subtest1234",
            title="Sub Test",
            subtitles=[
                SubtitleTrack(language="en", name="English (auto)", url="https://yt/timedtext?v=1&fmt=vtt", is_auto=True, ext="vtt", is_translation=False),
                SubtitleTrack(language="ru", name="Russian (auto)", url="https://yt/timedtext?v=1&fmt=vtt&tlang=ru", is_auto=True, ext="vtt", is_translation=True),
            ],
        )
        langs = meta.get_available_subtitle_languages()
        assert "en" in langs
        assert "ru" in langs

        info = meta.to_ytdlp_dict()
        assert "subtitles" not in info
        assert "ru" in info["automatic_captions"]
        assert "en" in info["automatic_captions"]

        with RobustYoutubeDL({
            "quiet": True,
            "writesubtitles": True,
            "writeautomaticsub": True,
            "subtitleslangs": ["ru", "en"],
            "subtitlesformat": "vtt/srt/best",
        }) as ydl:
            selected = ydl.process_subtitles("subtest1234", info.get("subtitles") or {}, info.get("automatic_captions") or {})

        assert selected is not None
        assert "ru" in selected and "&tlang=ru" in selected["ru"]["url"]
        assert "en" in selected and "fmt=vtt" in selected["en"]["url"]

    def test_ffmpeg_merger_respects_mp3_codec_for_mp4_over_opus(self, tmp_path):
        import wave
        from downloader.ffmpeg_worker import run_ffmpeg_isolated, shutdown_persistent_worker
        from yt_dlp.postprocessor.ffmpeg import FFmpegMergerPP
        from yt_dlp.utils._media_engine_embedded import in_process_get_audio_codec

        try:
            # Build minimal valid wav -> aac (m4a) to simulate video/audio merge with target mp3
            wav = tmp_path / "tone.wav"
            with wave.open(str(wav), "wb") as wf:
                wf.setnchannels(2)
                wf.setsampwidth(2)
                wf.setframerate(44100)
                wf.writeframes(b"\x00\x00" * 22050)

            a_m4a = tmp_path / "audio.m4a"
            rc, _, err = run_ffmpeg_isolated(["-y", "-i", str(wav), "-c:a", "aac", "-b:a", "128k", str(a_m4a)])
            assert rc == 0, err

            out_mp4 = tmp_path / "merged.mp4"
            with RobustYoutubeDL({
                "quiet": True,
                "postprocessor_args": {"merger": ["-c:a", "libmp3lame", "-b:a", "320k"]},
            }) as ydl:
                pp = FFmpegMergerPP(ydl)
                info = {
                    "filepath": str(out_mp4),
                    "ext": "mp4",
                    "__files_to_merge": [str(a_m4a)],
                    "requested_formats": [
                        {"filepath": str(a_m4a), "vcodec": "none", "acodec": "mp4a.40.2", "protocol": "https"},
                    ],
                }
                pp.run(info)

            assert out_mp4.is_file() and out_mp4.stat().st_size > 0
            assert info.get("__audio_transcoded") is True
            assert in_process_get_audio_codec(out_mp4) == "mp3"
        finally:
            shutdown_persistent_worker()


class TestProxyIntegrationV3:
    def test_zero_downtime_sync_does_not_block_scrape(self, monkeypatch):
        from scraper.models import StreamFormat

        class LiveSyncingProxy:
            is_syncing = True
            is_running = True
            http_proxy_url = "http://127.0.0.1:12211"
            current_country = "NL"
            current_node_tag = "NL-1"

            def is_direct_allowed(self, svc):
                return False

            def ensure_running(self):
                return True

        pipe = ScraperPipeline(proxy_manager=LiveSyncingProxy(), cache=MetadataCache())
        monkeypatch.setattr(
            pipe.youtube_scraper,
            "scrape",
            lambda *a, **kw: MediaMetadata(
                id="zd123456789",
                title="Zero Downtime",
                formats=[
                    StreamFormat(format_id="137", url="https://ex/137", height=1080, has_video=True, has_audio=False),
                    StreamFormat(format_id="251", url="https://ex/251", has_video=False, has_audio=True),
                ],
            ),
        )
        try:
            res = pipe.scrape("https://www.youtube.com/watch?v=zd123456789", use_cache=False)
        finally:
            pipe.close()
        assert res.success is True
        assert res.data and res.data.title == "Zero Downtime"

    def test_downloader_403_escalation_rotates_proxy_and_reports_feedback(self, tmp_path, monkeypatch):
        from downloader.manager import Downloader
        from downloader.engine import YtdlpDownloadEngine

        class FakeProxy:
            enabled = True
            is_syncing = True
            is_running = True
            http_proxy_url = "http://127.0.0.1:12211"
            current_node_tag = "Node-1"

            def __init__(self):
                self.rotations = []
                self.feedback = []

            def is_direct_allowed(self, svc):
                return False

            def ensure_running(self):
                return True

            def switch_to_node(self, tag):
                self.current_node_tag = tag
                return True

            def rotate_same_location_or_next(self, exclude_tags=None):
                self.rotations.append(set(exclude_tags or set()))
                self.current_node_tag = f"Node-{len(self.rotations) + 1}"
                return self.current_node_tag, "NL"

            def report_download_feedback(self, node_tag=None, speed_kbps=None, ok=True, error_kind=""):
                self.feedback.append((node_tag, speed_kbps, ok, error_kind))

        px = FakeProxy()
        dl = Downloader(
            config={"last_directory": str(tmp_path), "default_video_format": "mp4", "embed_thumbnail": False, "embed_metadata": False},
            proxy_provider=px,
        )
        monkeypatch.setattr("downloader.manager.prewarm_ffmpeg_worker", lambda: None)

        attempts = []

        def fake_execute(url, ydl_opts, **kw):
            attempts.append((px.current_node_tag, list(ydl_opts.get("extractor_args", {}).get("youtube", {}).get("player_client", []))))
            if px.current_node_tag == "Node-1":
                raise RuntimeError("HTTP Error 403: Forbidden")
            # Produce a >64KB file on Node-2 so speed feedback is reported
            out_dir = Path(ydl_opts["paths"]["home"])
            (out_dir / "video.mp4").write_bytes(b"\x00" * (128 * 1024))
            return {"id": "abc12345678", "title": "OK", "duration": 10}, []

        from pathlib import Path
        monkeypatch.setattr(YtdlpDownloadEngine, "execute", staticmethod(fake_execute))

        res = dl.download("https://www.youtube.com/watch?v=abc12345678", output_dir=str(tmp_path))
        assert res.success is True
        # Must try at most 2 attempts on Node-1 (initial + 1 client fallback), then rotate to Node-2!
        assert [a[0] for a in attempts] == ["Node-1", "Node-1", "Node-2"]
        assert len(px.rotations) == 1 and "Node-1" in px.rotations[0]
        # Negative 403 feedback recorded for Node-1, positive speed feedback recorded for Node-2
        assert any(tag == "Node-1" and ok is False and "403" in ek for tag, _, ok, ek in px.feedback)
        assert any(tag == "Node-2" and ok is True and (sp or 0) > 0 for tag, sp, ok, _ in px.feedback)


class TestScraperAndDownloaderHardening:
    def test_unplayable_invalidates_visitor_data_and_not_false_login_error(self, monkeypatch):
        import scraper.youtube as yt_mod
        from scraper.session import ContentNotFoundError, LoginRequiredError

        scraper = yt_mod.YouTubeScraper(cookie_manager=None)
        scraper._visitor_data = "stale-visitor-token"
        scraper._visitor_data_ts = time.time()

        # 1. Plain UNPLAYABLE ("This video is not available.") must NOT claim login is required
        #    and MUST invalidate cached visitorData for VISIONOS.
        monkeypatch.setattr(
            yt_mod,
            "request_json",
            lambda **kw: {
                "playabilityStatus": {
                    "status": "UNPLAYABLE",
                    "reason": "This video is not available.",
                }
            },
        )
        with pytest.raises(ContentNotFoundError) as exc_info:
            scraper.scrape_video("abc12345678", client_profile="VISIONOS", timeout=1.0)
        assert "Видео недоступно" in str(exc_info.value)
        assert "авторизация" not in str(exc_info.value).lower()
        assert scraper._visitor_data is None

        # 2. Explicit LOGIN_REQUIRED still raises LoginRequiredError
        scraper._visitor_data = "fresh-token"
        scraper._visitor_data_ts = time.time()
        monkeypatch.setattr(
            yt_mod,
            "request_json",
            lambda **kw: {
                "playabilityStatus": {
                    "status": "LOGIN_REQUIRED",
                    "reason": "Sign in to confirm your identity",
                }
            },
        )
        with pytest.raises(LoginRequiredError):
            scraper.scrape_video("abc12345678", client_profile="VISIONOS", timeout=1.0)
        assert scraper._visitor_data is None

    def test_safehop_rotation_invalidates_visitor_data(self, monkeypatch):
        from scraper.models import StreamFormat

        class FakeProxyManager:
            def __init__(self):
                self.http_proxy_url = "http://127.0.0.1:12211"
                self.current_country = "US"
                self.current_node_tag = "node-1"
                self.rotations = 0

            def is_direct_allowed(self, svc):
                return False

            def ensure_running(self):
                return True

            def rotate_safe_region(self, exclude_tags=None):
                self.rotations += 1
                self.current_node_tag = f"node-{self.rotations + 1}"
                return "NL"

        pm = FakeProxyManager()
        pipe = ScraperPipeline(proxy_manager=pm, cache=MetadataCache(), max_retries=1)
        pipe.youtube_scraper._visitor_data = "ip1-visitor"
        pipe.youtube_scraper._visitor_data_ts = time.time()

        seen_visitor_after_rotate = []

        def fake_scrape(url, session=None, proxy_url=None, timeout=6.0, client_profile=None):
            if pm.rotations == 0:
                return MediaMetadata(id="vid12345678", title="Empty", formats=[])
            seen_visitor_after_rotate.append(pipe.youtube_scraper._visitor_data)
            return MediaMetadata(
                id="vid12345678",
                title="OK",
                formats=[
                    StreamFormat(format_id="251", url="https://ex/251", has_video=False, has_audio=True),
                ],
            )

        monkeypatch.setattr(pipe.youtube_scraper, "scrape", fake_scrape)
        monkeypatch.setattr(pipe.ytdlp_fallback, "extract", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("skip")))

        try:
            res = pipe.scrape("https://music.youtube.com/watch?v=vid12345678", use_cache=False)
        finally:
            pipe.close()

        assert res.success is True
        assert pm.rotations == 1
        assert seen_visitor_after_rotate and all(v is None for v in seen_visitor_after_rotate)

    def test_ytdlp_fallback_skips_second_pass_when_deadline_nearly_expired(self, monkeypatch, tmp_path):
        import contextlib
        import yt_dlp

        class FakeCookieMgr:
            is_ready = True

            @contextlib.contextmanager
            def netscape_temp_file(self):
                p = tmp_path / "c.txt"
                p.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
                yield p

        calls = []

        class FakeYDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download=False):
                calls.append((bool(self.opts.get("cookiefile")), self.opts.get("extractor_args", {}).get("youtube", {}).get("player_client")))
                raise yt_dlp.utils.ExtractorError("Video unavailable")

        monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
        fb = YtdlpFallback(cookie_manager=FakeCookieMgr())
        # Give only 1.8s remaining -> authed pass runs, anonymous second pass must be skipped (< 2.5s left)
        with pytest.raises(Exception) as exc_info:
            fb.extract("https://music.youtube.com/watch?v=abc12345678", deadline=time.monotonic() + 1.8)
        assert len(calls) == 1
        assert calls[0][0] is True
        assert "visionos" not in (calls[0][1] or [])
        assert "unavailable" in str(exc_info.value).lower()

    def test_downloader_logs_unexpected_error_and_formats_unbound_local_retry(self, tmp_path, monkeypatch, caplog):
        import logging
        from pathlib import Path
        from downloader.manager import Downloader
        from downloader.engine import YtdlpDownloadEngine

        class FakeProxy:
            enabled = True
            is_syncing = False
            is_running = True
            http_proxy_url = "http://127.0.0.1:12211"
            current_node_tag = "PL-1"

            def __init__(self):
                self.rotations = 0

            def is_direct_allowed(self, svc):
                return False

            def ensure_running(self):
                return True

            def rotate_same_location_or_next(self, exclude_tags=None):
                self.rotations += 1
                self.current_node_tag = f"NL-{self.rotations}"
                return self.current_node_tag, "NL"

        # 1. YtdlpDownloadEngine logs full traceback on unexpected UnboundLocalError
        class BrokenYDL:
            def __init__(self, opts):
                self.params = opts
                self._pps = {}

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def add_post_processor(self, pp):
                pass

            def extract_info(self, url, download=True):
                raise UnboundLocalError("cannot access local variable 'err' where it is not associated with a value")

        monkeypatch.setattr("downloader.engine.RobustYoutubeDL", BrokenYDL)
        with caplog.at_level(logging.ERROR, logger="downloader.engine"):
            with pytest.raises(Exception) as exc_info:
                YtdlpDownloadEngine.execute("https://www.youtube.com/watch?v=abc12345678", {"quiet": True})
        assert "cannot access local variable 'err'" in str(exc_info.value)
        assert any("Непредвиденный сбой загрузчика" in r.message for r in caplog.records)

        # 2. Downloader retry loop emits readable message and rotates proxy
        px = FakeProxy()
        dl = Downloader(
            config={"last_directory": str(tmp_path), "default_video_format": "mp4", "embed_thumbnail": False, "embed_metadata": False},
            proxy_provider=px,
        )
        monkeypatch.setattr("downloader.manager.prewarm_ffmpeg_worker", lambda: None)

        seen_steps = []
        attempt_n = {"n": 0}

        def fake_execute(url, ydl_opts, **kw):
            attempt_n["n"] += 1
            if attempt_n["n"] == 1:
                raise RuntimeError("Непредвиденный сбой загрузчика: cannot access local variable 'err' where it is not associated with a value")
            out_dir = Path(ydl_opts["paths"]["home"])
            (out_dir / "track.opus").write_bytes(b"\x00" * 1024)
            return {"id": "abc12345678", "title": "OK", "duration": 10}, []

        monkeypatch.setattr(YtdlpDownloadEngine, "execute", staticmethod(fake_execute))
        res = dl.download(
            "https://www.youtube.com/watch?v=abc12345678",
            output_dir=str(tmp_path),
            audio_only=True,
            audio_format="opus",
            progress_callback=lambda p: seen_steps.append(p.step_description),
        )
        assert res.success is True
        assert px.rotations == 1
        assert any("Сбой HTTP-загрузчика yt-dlp" in s for s in seen_steps)
