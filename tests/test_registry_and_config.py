# -*- coding: utf-8 -*-
"""Tests for RegistryStore and core.config (zero disk config files, YouTube/YTM only)."""

from __future__ import annotations

import json
import winreg
import pytest

from core.registry_store import RegistryStore, DEFAULT_REG_ROOT
from core.config import (
    DEFAULT_CONFIG,
    load_app_config,
    save_app_config,
    normalize_service_name,
    get_video_audio_codec,
    set_video_audio_codec,
    get_ffmpeg_audio_args,
    is_direct_allowed_for_service,
)


class TestRegistryStore:
    def test_typed_roundtrip(self, isolated_registry: RegistryStore):
        isolated_registry.set_str("Settings", "Name", "Привет Ютуб")
        isolated_registry.set_int("Settings", "Threads", 7)
        isolated_registry.set_int("Settings", "BigNum", 10**12)
        isolated_registry.set_bool("Settings", "FlagTrue", True)
        isolated_registry.set_bool("Settings", "FlagFalse", False)
        isolated_registry.set_json("Settings", "Langs", ["ru", "en"])

        assert isolated_registry.get_str("Settings", "Name") == "Привет Ютуб"
        assert isolated_registry.get_int("Settings", "Threads") == 7
        assert isolated_registry.get_int("Settings", "BigNum") == 10**12
        assert isolated_registry.get_bool("Settings", "FlagTrue") is True
        assert isolated_registry.get_bool("Settings", "FlagFalse") is False
        assert isolated_registry.get_json("Settings", "Langs") == ["ru", "en"]
        assert isolated_registry.get_str("Settings", "Missing", "def") == "def"

    def test_compressed_binary_zlib_level9(self, isolated_registry: RegistryStore):
        payload = [
            {"t": f"DE-Node-{i}", "y": "vless", "s": f"node{i}.example.net", "p": 443, "c": "DE", "yt": 120 + i}
            for i in range(40)
        ]
        raw_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        stored_len = isolated_registry.set_compressed_json("Proxy", "WorkingNodes", payload)

        # Stored strictly as REG_BINARY (no base64 +33% bloat) and dramatically smaller than raw JSON
        found, raw_val, reg_type = isolated_registry._get_raw("Proxy", "WorkingNodes")
        assert found is True
        assert reg_type == winreg.REG_BINARY
        assert isinstance(raw_val, bytes)
        assert stored_len == len(raw_val)
        assert stored_len < len(raw_bytes) * 0.45

        restored = isolated_registry.get_compressed_json("Proxy", "WorkingNodes")
        assert restored == payload

    def test_empty_compressed_payload_deletes_value(self, isolated_registry: RegistryStore):
        isolated_registry.set_compressed_json("Proxy", "WorkingNodes", [{"t": "x"}])
        assert isolated_registry.has_value("Proxy", "WorkingNodes") is True

        written = isolated_registry.set_compressed_json("Proxy", "WorkingNodes", [])
        assert written == 0
        assert isolated_registry.has_value("Proxy", "WorkingNodes") is False

    def test_refuses_to_delete_production_root_without_force(self):
        prod_store = RegistryStore(DEFAULT_REG_ROOT)
        with pytest.raises(ValueError):
            prod_store.delete_root_tree(force=False)


class TestAppConfig:
    def test_defaults_have_no_instagram(self, isolated_registry: RegistryStore):
        cfg = load_app_config()
        assert set(cfg["direct_services"].keys()) == {"youtube", "youtube_music"}
        assert "instagram" not in cfg["direct_services"]
        assert cfg["default_video_format"] == "mp4"
        assert cfg["default_audio_format"] == "opus"

    def test_save_and_reload_registry_persistence(self, isolated_registry: RegistryStore):
        cfg = load_app_config()
        cfg["default_video_format"] = "mkv"
        cfg["default_audio_format"] = "mp3"
        cfg["mp3_quality"] = "256"
        cfg["download_subs"] = True
        cfg["sub_langs"] = ["en", "de"]
        cfg["direct_services"] = {"youtube": True, "youtube_music": False}
        cfg["concurrent_fragments"] = 8
        cfg["auto_close_after_download"] = "5"
        save_app_config(cfg)

        reloaded = load_app_config()
        assert reloaded["default_video_format"] == "mkv"
        assert reloaded["default_audio_format"] == "mp3"
        assert reloaded["mp3_quality"] == "256"
        assert reloaded["download_subs"] is True
        assert reloaded["sub_langs"] == ["en", "de"]
        assert reloaded["direct_services"] == {"youtube": True, "youtube_music": False}
        assert reloaded["concurrent_fragments"] == 8
        assert reloaded["auto_close_after_download"] == "5"

        # Invalid auto_close_after_download value falls back to "never"
        isolated_registry.set_str("Settings", "AutoCloseAfterDownload", "bogus")
        assert load_app_config()["auto_close_after_download"] == "never"

    def test_service_normalization_and_direct_rules(self, isolated_registry: RegistryStore):
        assert normalize_service_name("yt") == "youtube"
        assert normalize_service_name("YouTube") == "youtube"
        assert normalize_service_name("ytm") == "youtube_music"
        assert normalize_service_name("music") == "youtube_music"
        assert normalize_service_name("instagram") == "other"

        cfg = dict(DEFAULT_CONFIG)
        cfg["direct_services"] = {"youtube": True, "youtube_music": False}
        assert is_direct_allowed_for_service("youtube", cfg) is True
        assert is_direct_allowed_for_service("youtube_music", cfg) is False
        assert is_direct_allowed_for_service("other", cfg) is True

    def test_video_audio_codecs_and_ffmpeg_args(self, isolated_registry: RegistryStore):
        cfg = load_app_config()
        assert get_video_audio_codec(cfg, "mp4") == "aac"
        assert get_video_audio_codec(cfg, "mkv") == "opus"

        set_video_audio_codec("flac", "mkv", cfg)
        assert get_video_audio_codec(cfg, "mkv") == "flac"

        # Invalid codec for webm should be ignored
        set_video_audio_codec("mp3", "webm", cfg)
        assert get_video_audio_codec(cfg, "webm") == "opus"

        assert get_ffmpeg_audio_args("copy") == ["-c:a", "copy"]
        assert get_ffmpeg_audio_args("mp3", "192") == ["-c:a", "libmp3lame", "-b:a", "192k"]
        assert get_ffmpeg_audio_args("opus") == ["-c:a", "libopus", "-b:a", "160k"]
        assert get_ffmpeg_audio_args("flac") == ["-c:a", "flac"]


class TestHistoryAndFullReset:
    def test_history_crud_and_exists_check(self, isolated_registry: RegistryStore, tmp_path):
        from core.history import add_history_entry, load_history, delete_history_entry, clear_history

        existing_file = tmp_path / "track.opus"
        existing_file.write_bytes(b"audio-bytes")
        missing_file = tmp_path / "deleted.mp4"

        e1 = add_history_entry(
            title="Track One",
            author="Daft Punk",
            url="https://music.youtube.com/watch?v=abc12345678",
            filepath=str(existing_file),
            platform="youtube_music",
            kind="audio",
            format_label="OPUS 160k",
            size_bytes=11,
            store=isolated_registry,
        )
        e2 = add_history_entry(
            title="Video Two",
            author="Channel",
            url="https://www.youtube.com/watch?v=xyz12345678",
            filepath=str(missing_file),
            platform="youtube",
            kind="video",
            format_label="1080p MP4",
            size_bytes=4096,
            store=isolated_registry,
        )

        items = load_history(check_exists=True, store=isolated_registry)
        assert len(items) == 2
        # Newest first
        assert items[0]["id"] == e2["id"]
        assert items[0]["exists"] is False
        assert items[0]["parent_exists"] is True
        assert items[0]["platform"] == "yt"

        assert items[1]["id"] == e1["id"]
        assert items[1]["exists"] is True
        assert items[1]["platform"] == "ytm"

        assert delete_history_entry(e2["id"], store=isolated_registry) is True
        assert len(load_history(check_exists=False, store=isolated_registry)) == 1

        clear_history(store=isolated_registry)
        assert load_history(check_exists=False, store=isolated_registry) == []

    def test_full_reset_and_cleanup_isolated(self, isolated_registry: RegistryStore, tmp_path):
        from core.history import add_history_entry, load_history
        from system.windows_integration import full_reset_and_cleanup

        isolated_registry.set_str("Settings", "DefaultVideoFormat", "mkv")
        add_history_entry(title="Test", filepath=str(tmp_path / "a.mp4"), store=isolated_registry)

        fake_appdata = tmp_path / "yt-dlp-wrapper"
        (fake_appdata / "tmp").mkdir(parents=True)
        (fake_appdata / "staging").mkdir(parents=True)
        (fake_appdata / "tmp" / "daemon.log").write_text("log", encoding="utf-8")
        (fake_appdata / "staging" / "partial.part").write_bytes(b"123")

        res = full_reset_and_cleanup(
            store=isolated_registry,
            remove_windows_integration=False,
            restore_browser_shortcuts=False,
            cleanup_appdata=True,
            appdata_dir=fake_appdata,
        )
        assert res["success"] is True
        assert res["appdata_removed"] >= 2
        assert not fake_appdata.exists()
        assert isolated_registry.has_value("Settings", "DefaultVideoFormat") is False
        assert load_history(check_exists=False, store=isolated_registry) == []
