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
    "requests", "urllib3", "charset_normalizer", "sqlite3", "websocket", "network._libbox",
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

    def test_ui_bridge_lazy_imports(self):
        """Importing WebBridge must NOT eagerly pull in yt_dlp, requests, PIL, mutagen, quickjs, or _libbox."""
        code = r"""
import sys
from ui.bridge import WebBridge

forbidden = [
    "yt_dlp", "requests", "urllib3", "charset_normalizer",
    "PIL", "mutagen", "quickjs", "_quickjs", "network._libbox",
]
loaded = [m for m in forbidden if m in sys.modules]
print("UI_LOADED_FORBIDDEN=" + ",".join(loaded))
assert not loaded, f"WebBridge eagerly imported heavy modules: {loaded}"
"""
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
        assert "UI_LOADED_FORBIDDEN=" in proc.stdout

    def test_clash_api_stdlib_client_roundtrip(self):
        """Verifies pure-stdlib ClashApiClient keep-alive HTTP requests without requests/urllib3."""
        import http.server
        import json
        import threading
        from network.clash_client import ClashApiClient

        selected = {}

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                pass

            def _send_json(self, code, obj):
                body = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/version":
                    self._send_json(200, {"version": "1.0"})
                elif self.path == "/proxies":
                    self._send_json(200, {"proxies": {"GLOBAL": {"now": selected.get("GLOBAL", "NL-1")}}})
                elif "/delay?" in self.path:
                    self._send_json(200, {"delay": 42})
                else:
                    self._send_json(404, {})

            def do_PUT(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                data = json.loads(raw.decode("utf-8"))
                sel = self.path.rsplit("/", 1)[-1]
                selected[sel] = data.get("name")
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        client = ClashApiClient(api_port=port)
        try:
            assert client.is_alive() is True
            assert client.get_current_proxy("GLOBAL") == "NL-1"
            assert client.select_proxy("DE-2", selector="GLOBAL") is True
            assert client.get_current_proxy("GLOBAL") == "DE-2"
            assert client.ping_youtube("DE-2", timeout_ms=1000) == 42
        finally:
            client.close()
            srv.shutdown()
            srv.server_close()

    def test_probe_session_stdlib_roundtrip_without_requests(self):
        """Verifies StdlibProbeSession handles GET/POST/JSON/gzip/403/streaming without importing requests."""
        code = r"""
import gzip, http.server, json, sys, threading
from network.proxy_probe import create_probe_session

class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass
    def do_GET(self):
        if self.path == "/gz":
            raw = gzip.compress(json.dumps({"ok": True, "n": 7}).encode("utf-8"))
            self.send_response(200)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        elif self.path == "/denied":
            body = b"forbidden"
            self.send_response(403)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/stream":
            body = b"A" * 40000
            self.send_response(206)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()
    def do_POST(self):
        ln = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(ln).decode("utf-8"))
        out = json.dumps({"echo": payload}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
sess = create_probe_session(proxy_url=None)
try:
    r1 = sess.get(f"http://127.0.0.1:{port}/gz", timeout=3.0)
    assert r1.status_code == 200 and r1.json() == {"ok": True, "n": 7}

    r2 = sess.get(f"http://127.0.0.1:{port}/denied", timeout=3.0)
    assert r2.status_code == 403 and r2.text == "forbidden"

    r3 = sess.post(f"http://127.0.0.1:{port}/echo", json={"hello": "world"}, timeout=3.0)
    assert r3.status_code == 200 and r3.json() == {"echo": {"hello": "world"}}

    r4 = sess.get(f"http://127.0.0.1:{port}/stream", stream=True, timeout=(2.0, 2.0))
    got = b"".join(r4.iter_content(chunk_size=8192))
    assert r4.status_code == 206 and len(got) == 40000

    assert "requests" not in sys.modules
    assert "urllib3" not in sys.modules
    assert "charset_normalizer" not in sys.modules
    print("STDLIB_PROBE_OK")
finally:
    sess.close()
    srv.shutdown()
    srv.server_close()
"""
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
        assert "STDLIB_PROBE_OK" in proc.stdout

    def test_clipboard_cache_ttl_and_clear(self):
        import time
        from daemon.clipboard_engine import ClipboardEngine
        from scraper.models import MediaMetadata, StreamFormat

        meta = MediaMetadata(
            id="dQw4w9WgXcQ",
            title="Test",
            webpage_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            formats=[StreamFormat(format_id="140", ext="m4a", has_video=False, has_audio=True, url="https://example.com/a")],
        )
        eng = ClipboardEngine(
            scraper_fn=lambda url: meta,
            max_cache_size=4,
            cache_ttl_seconds=0.15,
        )
        eng._scrape_worker("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ", "youtube")
        assert eng.get_metadata("dQw4w9WgXcQ") is meta
        time.sleep(0.22)
        assert eng.get_metadata("dQw4w9WgXcQ") is None

        eng._scrape_worker("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ", "youtube")
        assert eng.get_metadata("dQw4w9WgXcQ") is meta
        eng.clear()
        assert eng.get_metadata("dQw4w9WgXcQ") is None

    def test_ffmpeg_worker_pool_idle_reaper(self):
        import time
        from downloader.ffmpeg_worker import _FFmpegWorkerPool

        pool = _FFmpegWorkerPool(max_workers=1, idle_timeout=0.25)
        try:
            res = pool.run(["ffmpeg", "-version"], timeout=15.0)
            assert res is not None and res[0] == 0
            assert len(pool._all_workers) == 1
            deadline = time.monotonic() + 2.5
            while len(pool._all_workers) > 0 and time.monotonic() < deadline:
                time.sleep(0.05)
            assert len(pool._all_workers) == 0
        finally:
            pool.shutdown()

    def test_ui_bridge_idle_exit_timer_arm_and_cancel(self, isolated_registry):
        import time
        from ui.bridge import WebBridge
        from ui.daemon_client import DaemonClient

        bridge = WebBridge(
            window=object(),
            daemon_client=DaemonClient(pipe_name=r"\\.\pipe\yt_dlp_nonexistent_test"),
            config={},
        )
        quit_called = []
        bridge._idle_exit_seconds = 0.2
        bridge.force_quit = lambda: quit_called.append(True)
        try:
            # Arm then cancel via show_and_activate -> must NOT exit
            bridge._arm_idle_exit_timer()
            bridge._cancel_idle_exit_timer()
            time.sleep(0.3)
            assert quit_called == []

            # Arm and let expire while hidden & idle -> MUST trigger force_quit
            bridge._arm_idle_exit_timer()
            deadline = time.monotonic() + 1.5
            while not quit_called and time.monotonic() < deadline:
                time.sleep(0.03)
            assert quit_called == [True]
        finally:
            bridge._cancel_idle_exit_timer()
            bridge._pipeline.close()
            bridge._downloader.shutdown()

    def test_native_webview_has_zero_dotnet_or_pywebview_imports(self):
        """UI window stack must use native _wv2host.dll with zero pywebview, pythonnet, clr, or bottle."""
        code = r"""
import sys
import ui.native_webview
import ui.window
from ui.bridge import WebBridge

forbidden = [
    "webview", "clr", "pythonnet", "clr_loader", "bottle",
    "scraper.pipeline", "downloader", "yt_dlp", "PIL", "mutagen",
]
loaded = [m for m in forbidden if m in sys.modules]
print("NATIVE_UI_FORBIDDEN=" + ",".join(loaded))
assert not loaded, f"Native UI imported forbidden modules: {loaded}"

if sys.platform == "win32":
    dll = ui.native_webview.get_wv2_dll()
    assert dll is not None

bridge = WebBridge(window=None, config={})
assert bridge._pipeline_inst is None
assert bridge._downloader_inst is None
print("NATIVE_UI_OK")
"""
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
        assert "NATIVE_UI_OK" in proc.stdout
