# -*- coding: utf-8 -*-
"""Tests for YouTube-only URL filters, StreamParser, and unified core.options."""

from __future__ import annotations

import threading
from pathlib import Path
import pytest

from ui.filters import filter_media_url
from core.stream_parser import StreamParser
from core.options import build_ydl_options
from downloader.models import DownloadCancelledError
from scraper.models import MediaMetadata, StreamFormat


class TestUrlFilters:
    @pytest.mark.parametrize(
        "url,expected_platform,expected_type",
        [
            ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "youtube", "video"),
            ("https://youtu.be/dQw4w9WgXcQ?t=42", "youtube", "video"),
            ("https://www.youtube.com/shorts/abcdefghijk", "youtube", "shorts"),
            ("https://www.youtube.com/live/abcdefghijk", "youtube", "live"),
            ("https://www.youtube.com/embed/dQw4w9WgXcQ", "youtube", "video"),
            ("https://music.youtube.com/watch?v=dQw4w9WgXcQ", "youtube_music", "track"),
            ("https://www.youtube.com/playlist?list=PL1234567890", "youtube", "playlist"),
            ("https://music.youtube.com/playlist?list=OLAK5uy_abc123", "youtube_music", "playlist"),
        ],
    )
    def test_accepts_youtube_and_ytm(self, url, expected_platform, expected_type):
        res = filter_media_url(url)
        assert res.is_valid is True
        assert res.platform == expected_platform
        assert res.media_type == expected_type
        assert res.clean_url is not None

    @pytest.mark.parametrize(
        "bad_url",
        [
            "https://www.instagram.com/reel/CxYz12345/",
            "https://instagram.com/p/CxYz12345/",
            "https://instagr.am/p/CxYz12345/",
            "https://tiktok.com/@user/video/123",
            "https://vk.com/video-1_2",
            "https://example.com/watch?v=123",
            "not a url at all",
            "",
            "https://www.youtube.com/",
        ],
    )
    def test_rejects_instagram_and_unsupported(self, bad_url):
        res = filter_media_url(bad_url)
        assert res.is_valid is False


class TestStreamParser:
    def _sample_metadata(self) -> MediaMetadata:
        return MediaMetadata(
            id="abc12345678",
            title="Test Video",
            webpage_url="https://www.youtube.com/watch?v=abc12345678",
            author="Channel",
            duration=180,
            thumbnail_url="https://i.ytimg.com/vi/abc12345678/maxresdefault.jpg",
            formats=[
                StreamFormat(format_id="313", url="https://example.com/313", ext="webm", resolution="3840x2160", height=2160, fps=60, vcodec="vp9", acodec="none", has_video=True, has_audio=False, filesize=200_000_000),
                StreamFormat(format_id="137", url="https://example.com/137", ext="mp4", resolution="1920x1080", height=1080, fps=30, vcodec="avc1.640028", acodec="none", has_video=True, has_audio=False, filesize=50_000_000),
                StreamFormat(format_id="251", url="https://example.com/251", ext="webm", vcodec="none", acodec="opus", abr=160, has_video=False, has_audio=True, filesize=3_500_000),
                StreamFormat(format_id="140", url="https://example.com/140", ext="m4a", vcodec="none", acodec="mp4a.40.2", abr=128, has_video=False, has_audio=True, filesize=2_800_000),
            ],
        )

    def test_parses_video_audio_and_thumb(self):
        parser = StreamParser()
        summary = parser.parse(self._sample_metadata())

        assert summary.is_playlist is False
        assert len(summary.video_options) >= 2
        assert summary.video_options[0].height == 2160
        assert any(o.height == 1080 for o in summary.video_options)
        assert len(summary.audio_options) >= 2
        assert summary.audio_options[0].abr >= 160
        assert len(summary.thumbnail_options) >= 1
        assert summary.thumbnail_options[0].type == "thumbnail"

    def test_parses_playlist_options(self):
        meta = MediaMetadata(
            id="PL_test",
            title="My Playlist",
            webpage_url="https://www.youtube.com/playlist?list=PL_test",
            is_playlist=True,
            playlist_count=12,
            thumbnail_url="https://i.ytimg.com/vi/abc12345678/hqdefault.jpg",
        )
        summary = StreamParser().parse(meta)
        assert summary.is_playlist is True
        assert summary.entries_count == 12
        assert len(summary.video_options) > 0
        assert len(summary.audio_menu_options) > 0


class TestUnifiedYdlOptions:
    def test_video_options_with_remux_and_audio_codec(self, tmp_path):
        cancel_ev = threading.Event()
        opts = build_ydl_options(
            staging_dir=tmp_path,
            format_id="137+251",
            is_audio=False,
            merge_output_format="mp4",
            video_audio_codec="aac",
            download_subs=True,
            sub_langs=["ru", "en"],
            available_sub_langs=["en", "fr"],
            proxy_url="socks5://127.0.0.1:12211",
            cancel_event=cancel_ev,
        )

        assert opts["merge_output_format"] == "mp4"
        assert opts["proxy"] == "socks5://127.0.0.1:12211"
        assert opts["js_runtimes"] == {"quickjs": {}}
        assert opts["writesubtitles"] is True
        assert opts["subtitleslangs"] == ["en"]
        assert opts["cancel_event"] is cancel_ev
        pp_args = opts.get("postprocessor_args", {})
        assert "merger" in pp_args
        assert "-c:a" in pp_args["merger"] and "aac" in pp_args["merger"]

        # Cancel event raises immediately in retry sleep hook
        cancel_ev.set()
        with pytest.raises(DownloadCancelledError):
            opts["retry_sleep_functions"]["http"](0)

    def test_audio_options_mp3_and_opus(self, tmp_path):
        mp3_opts = build_ydl_options(
            staging_dir=tmp_path,
            format_id="bestaudio",
            is_audio=True,
            audio_format="mp3",
            mp3_quality="320",
            embed_thumbnail=True,
            embed_metadata=True,
        )
        pp_keys = [p["key"] for p in mp3_opts["postprocessors"]]
        assert "FFmpegExtractAudio" in pp_keys
        assert "FFmpegMetadata" in pp_keys
        assert "EmbedThumbnail" in pp_keys
        extract_pp = next(p for p in mp3_opts["postprocessors"] if p["key"] == "FFmpegExtractAudio")
        assert extract_pp["preferredcodec"] == "mp3"
        assert extract_pp["preferredquality"] == "320"

        opus_opts = build_ydl_options(
            staging_dir=tmp_path,
            format_id="251",
            is_audio=True,
            audio_format="opus",
        )
        extract_opus = next(p for p in opus_opts["postprocessors"] if p["key"] == "FFmpegExtractAudio")
        assert extract_opus["preferredcodec"] == "opus"

    def test_audio_never_enables_subtitles(self, tmp_path):
        opts = build_ydl_options(
            staging_dir=tmp_path,
            format_id="bestaudio",
            is_audio=True,
            audio_format="mp3",
            download_subs=True,
            sub_langs=["ru", "en"],
            available_sub_langs=["ru", "en"],
        )
        assert "writesubtitles" not in opts
        assert "writeautomaticsub" not in opts
        assert "subtitlesformat" not in opts
        assert "subtitleslangs" not in opts
        pp_keys = [p["key"] for p in opts.get("postprocessors", [])]
        assert "FFmpegEmbedSubtitle" not in pp_keys

    def test_downloader_audio_ignores_subs_and_skips_sidecar_vtt(self, tmp_path, monkeypatch):
        from downloader.manager import Downloader
        from downloader.engine import YtdlpDownloadEngine

        captured_opts = {}

        def _fake_execute(url, ydl_opts, is_audio=False, **kwargs):
            captured_opts.update(ydl_opts)
            staging = Path(ydl_opts["paths"]["home"])
            (staging / "Track.mp3").write_bytes(b"ID3" + b"\x00" * 64)
            (staging / "Track.en.vtt").write_text("WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nhi\n", encoding="utf-8")
            return {"duration": 10}, []

        monkeypatch.setattr(YtdlpDownloadEngine, "execute", staticmethod(_fake_execute))
        monkeypatch.setattr("downloader.manager.prewarm_ffmpeg_worker", lambda: None)
        monkeypatch.setattr("downloader.manager.prewarm_ffmpeg_pool", lambda: None)

        out_dir = tmp_path / "out"
        out_dir.mkdir()
        dl = Downloader(config={
            "download_subs": True,
            "sub_langs": ["ru", "en"],
            "default_audio_format": "mp3",
        })
        res = dl.download(
            url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            output_dir=str(out_dir),
            audio_only=True,
            audio_format="mp3",
            proxy_url="http://127.0.0.1:10808",
            available_sub_langs=["ru", "en"],
        )
        assert res.success is True
        assert "writesubtitles" not in captured_opts
        assert "writeautomaticsub" not in captured_opts
        assert (out_dir / "Track.mp3").is_file()
        assert not (out_dir / "Track.en.vtt").exists()
