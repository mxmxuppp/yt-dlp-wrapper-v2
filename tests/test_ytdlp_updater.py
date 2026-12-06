# -*- coding: utf-8 -*-
"""Tests for zero-patch yt-dlp runtime hooks, PyPI wheel slimmer, overlay updater, and idle supervisor."""

from __future__ import annotations

import json
import time
import uuid
import zipfile
from pathlib import Path

from core.registry_store import RegistryStore
from core import ytdlp_updater as upd
from daemon.ytdlp_supervisor import YtdlpSupervisor, YTDLP_CHECK_INTERVAL


def _make_isolated_store(name: str) -> RegistryStore:
    root = rf"Software\yt-dlp-wrapper-test-{name}-{uuid.uuid4().hex[:8]}"
    return RegistryStore(root_subkey=root)


class TestYtdlpUpdater:
    def test_version_tuple_and_comparison(self):
        assert upd.parse_version_tuple("2026.08.19") == (2026, 8, 19)
        assert upd.parse_version_tuple("2026.12.6") == (2026, 12, 6)
        assert upd.is_newer_version("2026.12.6", "2026.08.19") is True
        assert upd.is_newer_version("2026.12.6", "2026.12.6") is False
        assert upd.is_newer_version("2026.08.19", "2026.12.6") is False
        assert upd.is_newer_version("0.9.0", "0.8.0") is True

    def test_extract_slim_wheel_drops_unused_extractors_and_generates_exports(self, tmp_path):
        whl = tmp_path / "yt_dlp-2026.12.6-py3-none-any.whl"
        with zipfile.ZipFile(whl, "w") as zf:
            zf.writestr("yt_dlp/__init__.py", "from .version import __version__\n")
            zf.writestr("yt_dlp/version.py", "__version__ = '2026.12.6'\n")
            zf.writestr("yt_dlp/YoutubeDL.py", "class YoutubeDL: pass\n")
            zf.writestr("yt_dlp/extractor/__init__.py", "")
            zf.writestr("yt_dlp/extractor/common.py", "")
            zf.writestr("yt_dlp/extractor/commonprotocols.py", "class RtmpIE: pass\n")
            zf.writestr("yt_dlp/extractor/generic.py", "class GenericIE: pass\n")
            zf.writestr("yt_dlp/extractor/extractors.py", "")
            zf.writestr("yt_dlp/extractor/lazy_extractors.py", "# huge bloated file\n")
            zf.writestr("yt_dlp/extractor/instagram.py", "class InstagramIE: pass\n")
            zf.writestr("yt_dlp/extractor/tiktok.py", "class TikTokIE: pass\n")
            zf.writestr("yt_dlp/extractor/helper_dep.py", "HELPER = 1\n")
            zf.writestr(
                "yt_dlp/extractor/youtube/__init__.py",
                "from ._video import YoutubeIE, YoutubePlaylistIE\n",
            )
            zf.writestr(
                "yt_dlp/extractor/youtube/_video.py",
                "from ..helper_dep import HELPER\nclass YoutubeIE: pass\nclass YoutubePlaylistIE: pass\n",
            )

        out_dir = tmp_path / "slim_out"
        count = upd.extract_slim_ytdlp_wheel(whl, out_dir)
        assert count > 0
        assert (out_dir / "yt_dlp" / "YoutubeDL.py").is_file()
        assert (out_dir / "yt_dlp" / "extractor" / "youtube" / "_video.py").is_file()
        # Referenced sibling helper kept automatically
        assert (out_dir / "yt_dlp" / "extractor" / "helper_dep.py").is_file()
        # Unused extractors & lazy_extractors dropped
        assert not (out_dir / "yt_dlp" / "extractor" / "instagram.py").exists()
        assert not (out_dir / "yt_dlp" / "extractor" / "tiktok.py").exists()
        assert not (out_dir / "yt_dlp" / "extractor" / "lazy_extractors.py").exists()

        gen_ext = (out_dir / "yt_dlp" / "extractor" / "_extractors.py").read_text(encoding="utf-8")
        assert "YoutubeIE" in gen_ext
        assert "YoutubePlaylistIE" in gen_ext
        assert "GenericIE" in gen_ext
        assert "InstagramIE" not in gen_ext

    def test_idle_supervisor_gating_and_toggle(self):
        store = _make_isolated_store("ytdlp_sup")
        try:
            idle_flag = {"idle": False}
            dl_count = {"n": 0}
            sup = YtdlpSupervisor(
                store=store,
                active_downloads_fn=lambda: dl_count["n"],
                user_idle_fn=lambda: idle_flag["idle"],
            )

            # Active user -> must not auto-update
            assert sup.can_auto_update() is False

            # Idle user + 0 downloads + never checked -> allowed
            idle_flag["idle"] = True
            assert sup.can_auto_update() is True

            # Active download blocks auto-update even while idle
            dl_count["n"] = 1
            assert sup.can_auto_update() is False
            dl_count["n"] = 0

            # Recently checked (< 24h) -> wait
            store.set_int("Settings", "YtdlpLastCheckTs", int(time.time()) - 60)
            assert sup.can_auto_update() is False

            # Stale check (> 24h) -> allowed again
            store.set_int("Settings", "YtdlpLastCheckTs", int(time.time()) - YTDLP_CHECK_INTERVAL - 10)
            assert sup.can_auto_update() is True

            # Disabled by user -> never auto-update
            st = sup.toggle_auto_update()
            assert st["auto_update"] is False
            assert sup.can_auto_update() is False
        finally:
            store.delete_root_tree(force=True)

    def test_overlay_state_and_rollback(self, tmp_path, monkeypatch):
        store = _make_isolated_store("ytdlp_ov")
        overlay_root = tmp_path / "ytdlp_overlay"
        overlay_root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr("core.paths.get_local_appdata_dir", lambda: tmp_path)

        try:
            # Initially no overlay -> bundled version active
            st0 = upd.get_ytdlp_state(store=store)
            assert st0["is_overlay"] is False
            assert st0["active_version"] == st0["bundled_version"]

            # Create synthetic overlay
            vdir = overlay_root / "v_2099.1.1"
            (vdir / "yt_dlp").mkdir(parents=True)
            (vdir / "yt_dlp" / "YoutubeDL.py").write_text("", encoding="utf-8")
            (vdir / "yt_dlp" / "version.py").write_text("__version__ = '2099.1.1'\n", encoding="utf-8")
            (overlay_root / "active.json").write_text(
                json.dumps({"version": "2099.1.1", "ejs_version": "0.9.0", "dir": "v_2099.1.1"}),
                encoding="utf-8",
            )

            st1 = upd.get_ytdlp_state(store=store)
            assert st1["is_overlay"] is True
            assert st1["active_version"] == "2099.1.1"

            # Rollback removes overlay and reverts to bundled
            rb = upd.rollback_to_bundled(store=store)
            assert rb["success"] is True
            assert rb["state"]["is_overlay"] is False
            assert not (overlay_root / "active.json").exists()
            assert not vdir.exists()
        finally:
            store.delete_root_tree(force=True)

    def test_zero_patch_runtime_hooks_register_quickjs_and_ffmpeg(self):
        from core.paths import ensure_local_ytdlp_in_path
        ensure_local_ytdlp_in_path()
        from downloader.ytdlp_hooks import install_ytdlp_runtime_hooks

        assert install_ytdlp_runtime_hooks() is True

        from yt_dlp.globals import supported_js_runtimes
        from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor
        from yt_dlp.utils._quickjs_embedded import is_available as qjs_ok

        assert set(supported_js_runtimes.value.keys()) == {"quickjs"}
        assert qjs_ok() is True
        assert FFmpegPostProcessor().available is True
