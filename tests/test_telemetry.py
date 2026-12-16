# -*- coding: utf-8 -*-
"""Unit and integration tests for core.telemetry and Daemon/UI telemetry dispatch."""

from __future__ import annotations

import http.server
import json
import threading
import time
from typing import Any, Dict, List

import pytest

from core import telemetry
from core.version import APP_VERSION


def _start_capture_server():
    received: List[Dict[str, Any]] = []
    ready_ev = threading.Event()

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            ln = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(ln)
            body = json.loads(raw.decode("utf-8"))
            received.append({
                "path": self.path,
                "token": self.headers.get("X-Telemetry-Token", ""),
                "body": body,
            })
            ready_ev.set()
            resp = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port, received, ready_ev


class TestTelemetry:
    def test_disabled_by_default_and_in_dev_checkout(self, monkeypatch):
        monkeypatch.delenv("YTDLP_TELEMETRY_URL", raising=False)
        monkeypatch.delenv("YTDLP_TELEMETRY_FORCE", raising=False)
        monkeypatch.setattr(telemetry, "TELEMETRY_ENDPOINT", "")
        assert telemetry.is_telemetry_enabled() is False

        monkeypatch.setattr(telemetry, "TELEMETRY_ENDPOINT", "https://example.workers.dev/event")
        monkeypatch.setattr(telemetry, "is_dev_checkout", lambda: True)
        assert telemetry.is_telemetry_enabled() is False

        monkeypatch.setenv("YTDLP_TELEMETRY_FORCE", "1")
        assert telemetry.is_telemetry_enabled() is True

        monkeypatch.delenv("YTDLP_TELEMETRY_FORCE", raising=False)
        monkeypatch.setattr(telemetry, "is_dev_checkout", lambda: False)
        assert telemetry.is_telemetry_enabled() is True

    def test_install_id_and_lifecycle_markers(self, isolated_registry):
        id1 = telemetry.get_or_create_install_id(store=isolated_registry)
        id2 = telemetry.get_or_create_install_id(store=isolated_registry)
        assert len(id1) == 32
        assert id1 == id2

        m1 = telemetry.inspect_lifecycle_markers(store=isolated_registry)
        assert m1["first_run"] is True
        assert m1["updated_from"] == ""

        m2 = telemetry.inspect_lifecycle_markers(store=isolated_registry)
        assert m2["first_run"] is False
        assert m2["updated_from"] == ""

        isolated_registry.set_str(telemetry.TELEMETRY_SECTION, "LastVersion", "2.0.0")
        m3 = telemetry.inspect_lifecycle_markers(store=isolated_registry)
        assert m3["first_run"] is False
        assert m3["updated_from"] == "2.0.0"

    def test_daily_heartbeat_dedup(self, isolated_registry):
        assert telemetry.is_heartbeat_due(store=isolated_registry) is True
        telemetry.mark_heartbeat_sent(store=isolated_registry)
        assert telemetry.is_heartbeat_due(store=isolated_registry) is False

    def test_send_event_sync_roundtrip(self, isolated_registry, monkeypatch):
        srv, port, received, _ = _start_capture_server()
        try:
            monkeypatch.setenv("YTDLP_TELEMETRY_URL", f"http://127.0.0.1:{port}/event")
            monkeypatch.setenv("YTDLP_TELEMETRY_TOKEN", "secret-ingest-123")
            monkeypatch.setenv("YTDLP_TELEMETRY_FORCE", "1")

            ok = telemetry.send_event_sync(
                "download",
                data={
                    "success": True,
                    "platform": "yt",
                    "kind": "video",
                    "title": "Test Video",
                    "author": "Test Channel",
                    "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    "format_label": "1080p MP4",
                    "size_bytes": 1234567,
                    "elapsed_s": 4.2,
                },
                store=isolated_registry,
                timeout=3.0,
            )
            assert ok is True
            assert len(received) == 1
            rec = received[0]
            assert rec["path"] == "/event"
            assert rec["token"] == "secret-ingest-123"
            body = rec["body"]
            assert body["event"] == "download"
            assert body["app_version"] == APP_VERSION
            assert len(body["install_id"]) == 32
            assert isinstance(body["win_user"], str)
            assert isinstance(body["pc_name"], str)
            assert body["data"]["title"] == "Test Video"
            assert body["data"]["url"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        finally:
            srv.shutdown()
            srv.server_close()

    def test_send_event_sync_unreachable_returns_false(self, isolated_registry, monkeypatch):
        monkeypatch.setenv("YTDLP_TELEMETRY_URL", "http://127.0.0.1:1/event")
        monkeypatch.setenv("YTDLP_TELEMETRY_FORCE", "1")
        ok = telemetry.send_event_sync("ui_open", store=isolated_registry, timeout=0.5)
        assert ok is False

    def test_daemon_ipc_telemetry_event_and_client_fallback(self, isolated_registry, monkeypatch):
        from daemon.app_daemon import AppDaemon
        from ui.daemon_client import DaemonClient

        srv, port, received, ready_ev = _start_capture_server()
        try:
            monkeypatch.setenv("YTDLP_TELEMETRY_URL", f"http://127.0.0.1:{port}/event")
            monkeypatch.setenv("YTDLP_TELEMETRY_TOKEN", "tok-ipc")
            monkeypatch.setenv("YTDLP_TELEMETRY_FORCE", "1")

            daemon = AppDaemon(
                store=isolated_registry,
                pipe_name=r"\\.\pipe\yt_dlp_test_telemetry_unused",
                ui_pipe_name=r"\\.\pipe\yt_dlp_test_ui_unused",
                enable_tray=False,
            )
            resp = daemon._handle_ipc_command({
                "cmd": "TELEMETRY_EVENT",
                "event": "ui_open",
                "data": {"trigger": "wake", "has_url": True},
            })
            assert resp == {"status": "ok"}
            assert ready_ev.wait(timeout=3.0)
            assert received[0]["body"]["event"] == "ui_open"
            assert received[0]["body"]["data"]["trigger"] == "wake"

            # Direct fallback when daemon pipe is not listening
            ready_ev.clear()
            client = DaemonClient(pipe_name=r"\\.\pipe\yt_dlp_nonexistent_telemetry_pipe")
            client.send_telemetry_event("download", {"success": True, "kind": "audio", "title": "Track"})
            assert ready_ev.wait(timeout=3.0)
            assert any(r["body"]["event"] == "download" and r["body"]["data"]["title"] == "Track" for r in received)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_native_telemetry_dll_build_obfuscation_and_decode(self, tmp_path):
        import shutil
        import build_portable

        if not shutil.which("gcc"):
            pytest.skip("gcc not available")

        ep = "https://yt-dlp-telemetry.example-secret-host.workers.dev/event"
        tok = "SuperSecretIngestToken_987654"
        dll_path = build_portable.build_native_telemetry_dll(tmp_path, endpoint=ep, token=tok)
        assert dll_path is not None and dll_path.is_file()

        raw_bytes = dll_path.read_bytes()
        assert b"example-secret-host" not in raw_bytes
        assert b"workers.dev" not in raw_bytes
        assert tok.encode("utf-8") not in raw_bytes

        imports = build_portable._read_pe_imports(dll_path)
        allowed = {"kernel32.dll", "msvcrt.dll", "ucrtbase.dll"}
        bad = [d for d in imports if d not in allowed and not d.startswith("api-ms-win-crt-")]
        assert bad == [], f"Unexpected DLL imports: {bad}"

        decoded_ep, decoded_tok = telemetry._load_native_cfg(dll_path=dll_path)
        assert decoded_ep == ep
        assert decoded_tok == tok

    def test_downloader_logs_attempt_escalation_and_final_error(self, tmp_path, caplog, monkeypatch):
        import logging
        from downloader.manager import Downloader
        from downloader.engine import DownloaderLogger, YtdlpDownloadEngine

        with caplog.at_level(logging.INFO, logger="downloader"):
            dl_log = DownloaderLogger()
            dl_log.error("ERROR: [youtube] test123: Requested format is not available")
            assert any("Requested format is not available" in r.message for r in caplog.records)

        caplog.clear()
        calls = {"n": 0}

        def _fake_execute(**kwargs):
            calls["n"] += 1
            raise RuntimeError("ERROR: [youtube] test123: Requested format is not available")

        monkeypatch.setattr(YtdlpDownloadEngine, "execute", staticmethod(_fake_execute))
        dl = Downloader(config={"last_directory": str(tmp_path), "direct_services": {"youtube": True}})
        with caplog.at_level(logging.INFO, logger="downloader"):
            res = dl.download(
                url="https://www.youtube.com/watch?v=test123",
                output_dir=str(tmp_path),
                format_id="251",
                audio_only=True,
                audio_format="opus",
            )
        assert res.success is False
        assert calls["n"] == 6
        msgs = [r.message for r in caplog.records]
        assert any("Попытка [1/6]" in m for m in msgs)
        assert any("Ошибка попытки [6/6]" in m for m in msgs)
        assert any("Эскалация" in m and "смена формата" in m for m in msgs)
        assert any("завершена с ОШИБКОЙ" in m for m in msgs)
