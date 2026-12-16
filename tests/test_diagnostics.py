# -*- coding: utf-8 -*-
"""
tests/test_diagnostics.py
Unit and integration tests for advanced logging, system/PATH diagnostics,
maximally compressed log bundling, and UI Updates-tab Copy Logs wiring.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import zipfile
from pathlib import Path

from core.diagnostics import (
    build_diagnostics_bundle,
    collect_path_programs,
    collect_system_diagnostics,
    format_diagnostics_report,
    install_exception_hooks,
)


PROJECT_ROOT = Path(__file__).resolve().parent.parent


class TestDiagnosticsAndLogging:
    def test_collect_path_programs_enumerates_executables_and_preserves_names(self, tmp_path: Path, monkeypatch):
        bin_dir = tmp_path / "МойToolBin"
        bin_dir.mkdir()
        (bin_dir / "alpha_tool.exe").write_bytes(b"MZ")
        (bin_dir / "helper.cmd").write_text("@echo off\n", encoding="utf-8")
        (bin_dir / "readme.txt").write_text("ignore", encoding="utf-8")
        missing_dir = tmp_path / "DoesNotExist"

        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{missing_dir}{os.pathsep}{bin_dir}")
        info = collect_path_programs()

        assert info["path_entries_count"] == 3
        assert info["unique_executable_names_count"] == 2
        d0, d1, d2 = info["directories"]
        assert d0["path"] == str(bin_dir)
        assert d0["exists"] is True
        assert d0["non_ascii"] is True
        assert d0["programs"] == ["alpha_tool.exe", "helper.cmd"]
        assert d1["exists"] is False
        assert d2["duplicate"] is True

    def test_collect_system_diagnostics_keeps_real_username_and_strips_secrets(self):
        diag = collect_system_diagnostics(
            current_dir=str(PROJECT_ROOT),
            proxy_state={
                "enabled": True,
                "country": "NL",
                "working_nodes": 10,
                "secret_key": "must_not_appear",
                "profiles": [
                    {
                        "id": "default",
                        "name": "Основной",
                        "working_nodes": 10,
                        "raw_vless_uri": "vless://secret@1.2.3.4:443",
                    }
                ],
            },
            cookie_state={
                "is_ready": True,
                "status": "ok",
                "total_count": 42,
                "netscape": "SAPISID=SUPER_SECRET_COOKIE_VALUE",
            },
            daemon_alive=True,
        )

        # Real Windows username and paths MUST be preserved (never redacted)
        expected_user = os.environ.get("USERNAME", "")
        assert diag["system"]["identity_and_paths"]["USERNAME"] == expected_user
        assert diag["app"]["project_root"] == str(PROJECT_ROOT.resolve())

        # Cookie values and unknown secret keys MUST NOT leak into diagnostics
        report = format_diagnostics_report(diag)
        assert "SUPER_SECRET_COOKIE_VALUE" not in report
        assert "must_not_appear" not in report
        assert "vless://secret@1.2.3.4:443" not in report
        if expected_user:
            assert expected_user in report
        assert "[5. KEY CLI TOOLS IN PATH]" in report
        assert "[6. PATH ENTRIES" in report

    def test_build_diagnostics_bundle_lzma_packs_logs_and_cleans_old_zips(self, tmp_path: Path, monkeypatch):
        fake_tmp = tmp_path / "tmp"
        fake_tmp.mkdir()
        (fake_tmp / "daemon.log").write_text("2026-12-17 00:00:01 [INFO][1] daemon: hello\n" * 200, encoding="utf-8")
        (fake_tmp / "ui.log").write_text("2026-12-17 00:00:02 [ERROR][2] ui: boom\n" * 50, encoding="utf-8")
        old_zip = fake_tmp / "yt-dlp-wrapper-logs-v2.4.0-20260101-000000.zip"
        old_zip.write_bytes(b"old")

        import core.diagnostics as diag_mod
        monkeypatch.setattr(diag_mod, "get_app_tmp_dir", lambda: fake_tmp)

        res = build_diagnostics_bundle(output_dir=fake_tmp, current_dir=str(tmp_path), daemon_alive=False)
        assert res["success"] is True
        zip_path = Path(res["filepath"])
        assert zip_path.is_file()
        assert not old_zip.exists()
        assert res["compression"] in ("LZMA", "DEFLATE-9")
        assert res["size_bytes"] < res["raw_bytes"]

        with zipfile.ZipFile(zip_path, "r") as zf:
            names = set(zf.namelist())
            assert "system_info.txt" in names
            assert "system_info.json" in names
            assert "logs/daemon.log" in names
            assert "logs/ui.log" in names
            parsed = json.loads(zf.read("system_info.json").decode("utf-8"))
            assert "path_programs" in parsed
            assert "system" in parsed

    def test_thread_excepthook_logs_background_crash(self, caplog, monkeypatch):
        import core.diagnostics as diag_mod

        orig_hook = threading.excepthook
        monkeypatch.setattr(diag_mod, "_HOOKS_INSTALLED", False)
        monkeypatch.setattr(threading, "excepthook", lambda args: None)
        try:
            install_exception_hooks("test_diag_hooks")
            with caplog.at_level(logging.ERROR):
                def _boom():
                    raise RuntimeError("diag-bg-thread-crash")

                t = threading.Thread(target=_boom, name="DiagCrashTestThread")
                t.start()
                t.join(timeout=2.0)
        finally:
            threading.excepthook = orig_hook

        assert any("DiagCrashTestThread" in rec.message and "diag-bg-thread-crash" in rec.message for rec in caplog.records)

    def test_bridge_copy_diagnostic_logs_and_client_error_and_updates_ui_wiring(self, tmp_path: Path, monkeypatch, caplog):
        from ui.bridge import WebBridge
        import ui.bridge as bridge_mod

        fake_zip = tmp_path / "yt-dlp-wrapper-logs-v2.4.1-test.zip"
        fake_zip.write_bytes(b"PK\x03\x04fakezip")
        copied_paths = []

        monkeypatch.setattr(
            bridge_mod,
            "copy_files_to_clipboard_win32",
            lambda p: copied_paths.append(p) or True,
        )
        import core.diagnostics as diag_mod
        monkeypatch.setattr(
            diag_mod,
            "build_diagnostics_bundle",
            lambda **kw: {
                "success": True,
                "filepath": str(fake_zip),
                "filename": fake_zip.name,
                "size_bytes": fake_zip.stat().st_size,
                "raw_bytes": 1000,
                "compression": "LZMA",
                "file_count": 3,
            },
        )

        bridge = WebBridge(window=None, config={})
        with caplog.at_level(logging.ERROR, logger="ui.bridge"):
            err_res = bridge.log_client_error("js_error", "TypeError: boom", "app.js", 42, 7, "stack...")
        assert err_res["success"] is True
        assert any("TypeError: boom" in r.message and "app.js:42:7" in r.message for r in caplog.records)

        res = bridge.copy_diagnostic_logs()
        assert res["success"] is True
        assert res["copied"] is True
        assert copied_paths == [str(fake_zip)]

        # Verify Updates screen contains the Copy Logs button and app.js wires it + error forwarding
        html = (PROJECT_ROOT / "ui" / "assets" / "index.html").read_text(encoding="utf-8")
        js = (PROJECT_ROOT / "ui" / "assets" / "app.js").read_text(encoding="utf-8")
        updates_sec = html.split('id="screen-settings-updates"', 1)[1].split("</section>", 1)[0]
        assert 'id="row-diag-copy-logs"' in updates_sec
        assert 'Скопировать логи' in updates_sec
        assert "copy_diagnostic_logs" in js
        assert "log_client_error" in js
