# -*- coding: utf-8 -*-
"""Runtime constraint tests: daemon lightweight imports, embedded binaries, CLI flags, zero disk clutter."""

from __future__ import annotations

import os
import sys
import subprocess
from pathlib import Path
import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class TestRuntimeConstraints:
    def test_daemon_imports_zero_heavy_modules(self):
        """Importing daemon stack must NEVER pull in pywebview, pythonnet, yt_dlp, PIL, mutagen, tkinter, quickjs, or _ffmpeg."""
        code = r"""
import sys
import daemon.pipe_ipc
import daemon.singleton
import daemon.win32_tray
import daemon.clipboard_engine
import daemon.proxy_supervisor
import daemon.cookie_supervisor
import daemon.ytdlp_supervisor
import daemon.app_update_supervisor
import daemon.app_daemon
import network.proxy_probe
import network.sync_worker

forbidden = [
    "webview", "clr", "pythonnet", "yt_dlp", "PIL", "mutagen",
    "tkinter", "_tkinter", "quickjs", "_quickjs", "downloader._ffmpeg",
]
loaded = [m for m in forbidden if m in sys.modules]
print("LOADED_FORBIDDEN=" + ",".join(loaded))
assert not loaded, f"Daemon imported forbidden heavy modules: {loaded}"
"""
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
        assert "LOADED_FORBIDDEN=" in proc.stdout

    def test_embedded_binaries_work(self):
        """Verifies _ffmpeg.pyd, _libbox.pyd, and quickjs-ng load cleanly."""
        code = r"""
import sys
from core.paths import ensure_local_ytdlp_in_path
ensure_local_ytdlp_in_path()

from downloader import _ffmpeg
from network import _libbox
import quickjs
import yt_dlp

ctx = quickjs.Context()
assert ctx.eval("21 * 2") == 42
print("ALL_EMBEDDED_OK")
"""
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
        assert "ALL_EMBEDDED_OK" in proc.stdout

    def test_cli_help_and_status_integration(self):
        proc_help = subprocess.run(
            [sys.executable, str(PROJECT_ROOT / "main.py"), "--help"],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc_help.returncode == 0
        assert "--daemon" in proc_help.stdout
        assert "--install-all" in proc_help.stdout
        assert "--migrate" not in proc_help.stdout

        proc_status = subprocess.run(
            [sys.executable, str(PROJECT_ROOT / "main.py"), "--status-integration"],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc_status.returncode == 0
        assert "Автозагрузка:" in proc_status.stdout
        assert "Меню Пуск" in proc_status.stdout

    def test_start_menu_registration_isolated(self, tmp_path, monkeypatch):
        """Tests shell:programs .lnk creation/removal and HKCU Uninstall registration in isolated paths."""
        import winreg
        import uuid
        from system import windows_integration as wi

        test_reg_key = rf"Software\yt-dlp-wrapper-test-uninstall-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        monkeypatch.setattr(wi, "get_start_menu_programs_dir", lambda: tmp_path)
        monkeypatch.setattr(wi, "REG_UNINSTALL_KEY", test_reg_key)

        try:
            assert wi.is_start_menu_shortcut_enabled() is False
            assert wi.set_start_menu_shortcut(True) is True

            lnk = tmp_path / "yt-dlp-wrapper.lnk"
            assert lnk.is_file()
            assert wi.is_start_menu_shortcut_enabled() is True

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, test_reg_key, 0, winreg.KEY_READ) as k:
                name, _ = winreg.QueryValueEx(k, "DisplayName")
                assert name == "yt-dlp-wrapper"

            assert wi.set_start_menu_shortcut(False) is True
            assert not lnk.exists()
            assert wi.is_start_menu_shortcut_enabled() is False
        finally:
            wi._delete_reg_key_tree(winreg.HKEY_CURRENT_USER, test_reg_key)

    def test_ffmpeg_worker_isolated_roundtrip(self, tmp_path):
        """Runs real isolated --ffmpeg-worker subprocess including Cyrillic/Unicode paths."""
        import wave
        from downloader.ffmpeg_worker import run_ffmpeg_isolated, shutdown_persistent_worker
        try:
            rc, stdout, stderr = run_ffmpeg_isolated(["ffmpeg", "-version"], timeout=15.0)
            assert rc == 0, f"rc={rc}\nstdout={stdout}\nstderr={stderr}"
            assert "ffmpeg" in (stdout + stderr).lower()

            # Generate tiny WAV with Cyrillic + Unicode filename and encode to MP3 via persistent worker
            in_wav = tmp_path / "Тест • Музыка — вход.wav"
            out_mp3 = tmp_path / "Тест • Музыка — выход (1080p).mp3"
            with wave.open(str(in_wav), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(44100)
                wf.writeframes(b"\x00\x00" * 4410)

            rc2, stdout2, stderr2 = run_ffmpeg_isolated(
                ["-y", "-i", str(in_wav), "-c:a", "libmp3lame", "-b:a", "128k", str(out_mp3)],
                timeout=15.0,
            )
            assert rc2 == 0, f"Unicode FFmpeg failed: rc={rc2}\nstderr={stderr2}"
            assert out_mp3.is_file() and out_mp3.stat().st_size > 0
        finally:
            shutdown_persistent_worker()

    def test_ffmpeg_embedded_codecs_containers_subs_and_thumbs(self, tmp_path):
        """Verifies _ffmpeg.pyd natively handles all configured codecs, containers, subtitles, and thumbnails."""
        import wave
        from PIL import Image
        from downloader.ffmpeg_worker import run_ffmpeg_isolated, shutdown_persistent_worker

        in_wav = tmp_path / "src.wav"
        with wave.open(str(in_wav), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(48000)
            wf.writeframes(b"\x00\x00\x00\x00" * 4800)

        vtt = tmp_path / "sub.ru.vtt"
        vtt.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:00.100\nПривет\n", encoding="utf-8")

        webp = tmp_path / "thumb.webp"
        Image.new("RGB", (64, 36), color=(20, 80, 160)).save(webp, "WEBP")

        try:
            cases = [
                (["-y", "-i", str(in_wav), "-c:a", "libopus", "-b:a", "160k", str(tmp_path / "a.opus")], tmp_path / "a.opus"),
                (["-y", "-i", str(in_wav), "-c:a", "libvorbis", "-b:a", "192k", str(tmp_path / "a.ogg")], tmp_path / "a.ogg"),
                (["-y", "-i", str(in_wav), "-c:a", "alac", str(tmp_path / "a.mov")], tmp_path / "a.mov"),
                (["-y", "-i", str(in_wav), "-c:a", "ac3", "-b:a", "384k", str(tmp_path / "a_ac3.mp4")], tmp_path / "a_ac3.mp4"),
                (["-y", "-i", str(in_wav), "-c:a", "eac3", "-b:a", "448k", str(tmp_path / "a_eac3.mp4")], tmp_path / "a_eac3.mp4"),
                (["-y", "-i", str(in_wav), "-c:a", "libmp3lame", "-b:a", "192k", str(tmp_path / "a.avi")], tmp_path / "a.avi"),
                (["-y", "-i", str(tmp_path / "a_ac3.mp4"), "-i", str(vtt), "-map", "0", "-dn", "-ignore_unknown", "-c", "copy", "-c:s", "mov_text", "-map", "-0:s", "-map", "1:0", str(tmp_path / "with_sub.mp4")], tmp_path / "with_sub.mp4"),
                (["-y", "-f", "image2", "-pattern_type", "none", "-i", str(webp), "-update", "1", str(tmp_path / "thumb.png")], tmp_path / "thumb.png"),
            ]
            for args, out_file in cases:
                rc, _, stderr = run_ffmpeg_isolated(args, timeout=15.0)
                assert rc == 0, f"FFmpeg failed for {out_file.name}: rc={rc}\n{stderr}"
                assert out_file.is_file() and out_file.stat().st_size > 0
        finally:
            shutdown_persistent_worker()

    def test_zero_legacy_disk_files_in_project_root(self):
        forbidden_files = [
            "config.json",
            "coo.json",
            "proxy.json",
            "working_proxies.json",
            "proxy.txt",
            "shortcuts_backup.json",
            "pechenki",
        ]
        for name in forbidden_files:
            assert not (PROJECT_ROOT / name).exists(), f"Legacy file/dir found on disk: {name}"
