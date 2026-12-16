# -*- coding: utf-8 -*-
"""Tests for full portable app self-updater (GitHub Releases) and AppUpdateSupervisor."""

from __future__ import annotations

import hashlib
import io
import json
import time
import urllib.error
import uuid
import zipfile
from pathlib import Path

import pytest

from core import app_updater as upd
from core.registry_store import RegistryStore
from core.version import APP_VERSION, PORTABLE_ASSET_NAME
from daemon.app_update_supervisor import APP_CHECK_INTERVAL, AppUpdateSupervisor


def _make_isolated_store(name: str) -> RegistryStore:
    root = rf"Software\yt-dlp-wrapper-test-{name}-{uuid.uuid4().hex[:8]}"
    return RegistryStore(root_subkey=root)


def _build_fake_portable_zip(zip_path: Path, version: str = "2.1.0", include_runtime: bool = True) -> str:
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("yt-dlp-wrapper-v2/main.py", "print('ok')\n")
        zf.writestr("yt-dlp-wrapper-v2/core/version.py", f'APP_VERSION = "{version}"\n')
        if include_runtime:
            zf.writestr("yt-dlp-wrapper-v2/runtime/pythonw.exe", b"MZ-fake")
    return hashlib.sha256(zip_path.read_bytes()).hexdigest().lower()


class TestAppUpdater:
    def test_version_parsing_and_comparison(self):
        assert upd.normalize_app_version("v2.1.0") == "2.1.0"
        assert upd.parse_app_version("v2.0.10") == (2, 0, 10)
        assert upd.is_newer_app_version("v2.0.1", "2.0.0") is True
        assert upd.is_newer_app_version("2.1.0", "2.0.9") is True
        assert upd.is_newer_app_version("2.0.0", "2.0.0") is False
        assert upd.is_newer_app_version("1.9.9", "2.0.0") is False

    def test_parse_github_release_extracts_portable_zip_and_digest(self):
        fake_sha = "a" * 64
        payload = {
            "tag_name": "v2.1.0",
            "html_url": "https://github.com/mxmxuppp/yt-dlp-wrapper-v2/releases/tag/v2.1.0",
            "published_at": "2026-12-07T10:00:00Z",
            "body": "Changelog",
            "assets": [
                {
                    "name": PORTABLE_ASSET_NAME,
                    "browser_download_url": "https://example.com/portable.zip",
                    "size": 123456,
                    "digest": f"sha256:{fake_sha}",
                },
                {
                    "name": f"{PORTABLE_ASSET_NAME}.sha256",
                    "browser_download_url": "https://example.com/portable.zip.sha256",
                    "size": 90,
                },
            ],
        }
        rel = upd.parse_github_release(payload)
        assert rel is not None
        assert rel.version == "2.1.0"
        assert rel.sha256 == fake_sha
        assert rel.checksum_url == "https://example.com/portable.zip.sha256"

        # Without a portable zip asset, returns None
        assert upd.parse_github_release({"tag_name": "v2.1.0", "assets": []}) is None

    def test_extract_and_validate_portable_zip_and_zip_slip_guard(self, tmp_path):
        good_zip = tmp_path / "good.zip"
        _build_fake_portable_zip(good_zip, version="2.1.0", include_runtime=True)
        payload_root = upd.extract_and_validate_portable_zip(good_zip, tmp_path / "ext_good")
        assert (payload_root / "main.py").is_file()
        assert (payload_root / "runtime" / "pythonw.exe").is_file()

        # Missing runtime -> RuntimeError
        bad_zip = tmp_path / "no_runtime.zip"
        _build_fake_portable_zip(bad_zip, version="2.1.0", include_runtime=False)
        with pytest.raises(RuntimeError):
            upd.extract_and_validate_portable_zip(bad_zip, tmp_path / "ext_bad")

        # Zip-slip path traversal -> ValueError
        evil_zip = tmp_path / "evil.zip"
        with zipfile.ZipFile(evil_zip, "w") as zf:
            zf.writestr("../../outside.txt", "pwned")
        with pytest.raises(ValueError):
            upd.extract_and_validate_portable_zip(evil_zip, tmp_path / "ext_evil")

    def test_check_for_app_update_handles_404_no_releases(self, monkeypatch):
        store = _make_isolated_store("appupd_404")

        def _fake_get(*args, **kwargs):
            raise urllib.error.HTTPError("https://api.github.com/...", 404, "Not Found", {}, None)

        monkeypatch.setattr(upd, "_http_get_bytes", _fake_get)
        try:
            res = upd.check_for_app_update(store=store, api_url="https://api.github.com/test")
            assert res["update_available"] is False
            assert res["no_releases"] is True
            assert res["release"] is None
            assert res["state"]["last_check_ts"] > 0
        finally:
            store.delete_root_tree(force=True)

    def test_check_for_app_update_via_web_redirect(self, monkeypatch):
        store = _make_isolated_store("appupd_web")
        fake_sha = "b" * 64

        class _FakeHeadResp:
            def geturl(self):
                return "https://github.com/mxmxuppp/yt-dlp-wrapper-v2/releases/tag/v9.8.7"
            def __enter__(self): return self
            def __exit__(self, *a): pass

        class _FakeOpener:
            def open(self, req, timeout=20.0):
                return _FakeHeadResp()

        monkeypatch.setattr(upd, "_build_opener", lambda px=None: _FakeOpener())
        monkeypatch.setattr(upd, "_http_get_bytes", lambda *a, **k: f"{fake_sha}  {PORTABLE_ASSET_NAME}\n".encode("utf-8"))
        try:
            res = upd.check_for_app_update(store=store)
            assert res["update_available"] is True
            assert res["no_releases"] is False
            assert res["release"].version == "9.8.7"
            assert res["release"].sha256 == fake_sha
            assert res["release"].download_url.endswith(f"/releases/download/v9.8.7/{PORTABLE_ASSET_NAME}")
        finally:
            store.delete_root_tree(force=True)

    def test_web_redirect_reads_302_location_without_following_and_skips_checksum(self, monkeypatch):
        import http.server
        import threading

        store = _make_isolated_store("appupd_302")
        requested_paths = []

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_HEAD(self):
                requested_paths.append(("HEAD", self.path))
                if self.path == "/releases/latest":
                    self.send_response(302)
                    self.send_header("Location", "/mxmxuppp/yt-dlp-wrapper-v2/releases/tag/v9.9.1")
                    self.end_headers()
                else:
                    self.send_response(500)
                    self.end_headers()

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        checksum_calls = []
        monkeypatch.setattr(upd, "get_latest_release_web_url", lambda owner=None, repo=None: f"http://127.0.0.1:{port}/releases/latest")
        monkeypatch.setattr(upd, "_has_system_proxy", lambda: False)
        monkeypatch.setattr(upd, "_http_get_bytes", lambda *a, **k: checksum_calls.append(a) or b"")
        try:
            res = upd.check_for_app_update(store=store, fetch_checksum=False)
            assert res["update_available"] is True
            assert res["release"].version == "9.9.1"
            assert res["release"].sha256 == ""
            assert requested_paths == [("HEAD", "/releases/latest")]
            assert checksum_calls == []
        finally:
            srv.shutdown()
            srv.server_close()
            store.delete_root_tree(force=True)

    def test_transport_race_recovers_from_10054_and_ignores_hung_route(self, monkeypatch):
        monkeypatch.setattr(upd, "_has_system_proxy", lambda: True)
        candidates = upd._resolve_transport_candidates(proxy_url="http://127.0.0.1:12211")
        assert candidates == [None, upd._SYSTEM_PROXY, "http://127.0.0.1:12211"]

        def _worker(px):
            if px is None:
                raise ConnectionResetError(10054, "Connection reset by peer")
            if px == "http://127.0.0.1:12211":
                time.sleep(2.0)
                return "slow-daemon-proxy"
            return "fast-system-proxy"

        t0 = time.monotonic()
        winner = upd._race_transports(candidates, _worker)
        elapsed = time.monotonic() - t0
        assert winner == "fast-system-proxy"
        assert elapsed < 0.5

    def test_download_release_asset_lazily_fetches_checksum(self, tmp_path, monkeypatch):
        zip_bytes = b"portable-zip-payload"
        good_sha = hashlib.sha256(zip_bytes).hexdigest().lower()

        class _FakeResp(io.BytesIO):
            headers = {"Content-Length": str(len(zip_bytes))}
            def __enter__(self): return self
            def __exit__(self, *a): self.close()

        class _FakeOpener:
            def open(self, req, timeout=120.0):
                return _FakeResp(zip_bytes)

        fetched_urls = []
        monkeypatch.setattr(upd, "_has_system_proxy", lambda: False)
        monkeypatch.setattr(upd, "_build_opener", lambda px=None: _FakeOpener())
        monkeypatch.setattr(
            upd,
            "_http_get_bytes",
            lambda url, **kw: fetched_urls.append(url) or f"{good_sha}  {PORTABLE_ASSET_NAME}\n".encode("utf-8"),
        )
        rel = upd.AppRelease(
            version="2.5.0",
            tag_name="v2.5.0",
            asset_name=PORTABLE_ASSET_NAME,
            download_url="https://example.com/portable.zip",
            size=len(zip_bytes),
            sha256="",
            checksum_url="https://example.com/portable.zip.sha256",
        )
        dest = tmp_path / PORTABLE_ASSET_NAME
        digest = upd.download_release_asset(rel, dest)
        assert digest == good_sha
        assert rel.sha256 == good_sha
        assert fetched_urls == ["https://example.com/portable.zip.sha256"]
        assert dest.read_bytes() == zip_bytes

    def test_download_sha256_mismatch_fails_loudly(self, tmp_path, monkeypatch):
        zip_bytes = b"not-matching-content"

        class _FakeResp(io.BytesIO):
            headers = {"Content-Length": str(len(zip_bytes))}
            def __enter__(self): return self
            def __exit__(self, *a): self.close()

        class _FakeOpener:
            def open(self, req, timeout=120.0):
                return _FakeResp(zip_bytes)

        monkeypatch.setattr(upd, "_build_opener", lambda px=None: _FakeOpener())
        rel = upd.AppRelease(
            version="2.1.0",
            tag_name="v2.1.0",
            asset_name=PORTABLE_ASSET_NAME,
            download_url="https://example.com/portable.zip",
            size=len(zip_bytes),
            sha256="0" * 64,
        )
        dest = tmp_path / PORTABLE_ASSET_NAME
        with pytest.raises(ValueError, match="SHA-256"):
            upd.download_release_asset(rel, dest)
        assert not dest.exists()

    def test_prepare_app_update_blocks_dev_checkout_and_stages_portable(self, tmp_path, monkeypatch):
        store = _make_isolated_store("appupd_prep")
        fake_root = tmp_path / "install_dir"
        fake_root.mkdir()
        (fake_root / ".git").mkdir()

        zip_src = tmp_path / "release.zip"
        sha = _build_fake_portable_zip(zip_src, version="9.9.9", include_runtime=True)
        zip_bytes = zip_src.read_bytes()

        rel_json = json.dumps({
            "tag_name": "v9.9.9",
            "html_url": "https://github.com/mxmxuppp/yt-dlp-wrapper-v2/releases/tag/v9.9.9",
            "assets": [{
                "name": PORTABLE_ASSET_NAME,
                "browser_download_url": "https://example.com/portable.zip",
                "size": len(zip_bytes),
                "digest": f"sha256:{sha}",
            }],
        }).encode("utf-8")

        class _FakeResp(io.BytesIO):
            headers = {"Content-Length": str(len(zip_bytes))}
            def __enter__(self): return self
            def __exit__(self, *a): self.close()

        class _FakeOpener:
            def open(self, req, timeout=120.0):
                return _FakeResp(zip_bytes)

        monkeypatch.setattr(upd, "_http_get_bytes", lambda *a, **k: rel_json)
        monkeypatch.setattr(upd, "_build_opener", lambda px=None: _FakeOpener())
        monkeypatch.setattr(upd, "get_project_root", lambda: fake_root)
        monkeypatch.setattr(upd, "get_app_update_dir", lambda: tmp_path / "app_update")

        try:
            # 1. Refuses overwrite when .git is present
            res_dev = upd.prepare_app_update(store=store, api_url="https://api.github.com/test")
            assert res_dev["success"] is False
            assert ".git" in res_dev["error"]

            # 2. Removing .git allows staging full portable update
            (fake_root / ".git").rmdir()
            res_ok = upd.prepare_app_update(store=store, api_url="https://api.github.com/test")
            assert res_ok["success"] is True
            assert res_ok["ready_to_apply"] is True
            assert res_ok["version"] == "9.9.9"
            assert Path(res_ok["payload_dir"], "runtime", "pythonw.exe").is_file()
        finally:
            store.delete_root_tree(force=True)

    def test_build_apply_script_content(self, tmp_path):
        script = upd.build_apply_script_content(
            payload_dir=tmp_path / "payload",
            target_dir=tmp_path / "target",
            backup_dir=tmp_path / "backup",
            staging_dir=tmp_path / "staging",
            log_path=tmp_path / "app_update.log",
            wait_pid=12345,
            relaunch_ui=True,
        )
        assert "robocopy" in script
        assert "/MIR" in script
        assert "$WaitPid    = 12345" in script
        assert "$RelaunchUi = $true" in script
        assert "--refresh-integrations" in script
        assert "--daemon" in script

    def test_powershell_spawn_flags_actually_execute_script(self, tmp_path):
        import subprocess
        import sys

        if sys.platform != "win32":
            pytest.skip("Windows-only PowerShell spawn regression test")

        marker = tmp_path / "ran.txt"
        ps = tmp_path / "probe.ps1"
        ps.write_text(f"Set-Content -LiteralPath '{marker}' -Value 'OK'\n", encoding="utf-8-sig")

        proc = subprocess.Popen(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-WindowStyle",
                "Hidden",
                "-File",
                str(ps),
            ],
            cwd=str(tmp_path),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=0x08000000 | 0x00000200,
            close_fds=True,
        )
        assert proc.wait(timeout=15) == 0
        assert marker.is_file() and marker.read_text(encoding="utf-8").strip() == "OK"

    def test_get_target_silent_executable_prefers_embedded_runtime(self, tmp_path, monkeypatch):
        from system import windows_integration as wi

        fake_root = tmp_path / "portable_app"
        (fake_root / "runtime").mkdir(parents=True)
        emb = fake_root / "runtime" / "pythonw.exe"
        emb.write_bytes(b"MZ-fake")

        monkeypatch.setattr(wi, "get_project_root", lambda: fake_root)
        assert wi.get_target_silent_executable() == emb.resolve()

    def test_supervisor_gating_and_toggle(self, monkeypatch):
        store = _make_isolated_store("appupd_sup")
        dl_count = {"n": 0}
        dev_flag = {"dev": True}
        monkeypatch.setattr("daemon.app_update_supervisor.is_dev_checkout", lambda: dev_flag["dev"])

        try:
            sup = AppUpdateSupervisor(
                store=store,
                active_downloads_fn=lambda: dl_count["n"],
            )
            # Blocked in .git dev checkout
            assert sup.can_auto_update() is False

            # Allowed in portable install with 0 active downloads
            dev_flag["dev"] = False
            assert sup.can_auto_update() is True

            # Blocked while download is active
            dl_count["n"] = 1
            assert sup.can_auto_update() is False
            dl_count["n"] = 0

            # Recently checked -> wait
            store.set_int("Settings", "AppLastCheckTs", int(time.time()) - 60)
            assert sup.can_auto_update() is False

            # Stale check -> allowed
            store.set_int("Settings", "AppLastCheckTs", int(time.time()) - APP_CHECK_INTERVAL - 10)
            assert sup.can_auto_update() is True

            # Auto-update is always enabled and cannot be disabled
            store.set_bool("Settings", "AppAutoUpdate", False)
            st = sup.toggle_auto_update()
            assert st["auto_update"] is True
            assert sup.can_auto_update() is True
            assert st["current_version"] == APP_VERSION
            assert APP_CHECK_INTERVAL == 3600
        finally:
            store.delete_root_tree(force=True)

    def test_install_to_local_appdata_isolated(self, tmp_path):
        from system import windows_integration as wi

        src = tmp_path / "portable_src"
        (src / "core").mkdir(parents=True)
        (src / "runtime").mkdir(parents=True)
        (src / ".git").mkdir(parents=True)
        (src / "tests").mkdir(parents=True)
        (src / "dist").mkdir(parents=True)
        (src / "main.py").write_text("print('hi')\n", encoding="utf-8")
        (src / "yt-dlp-wrapper.exe").write_bytes(b"MZ-launcher")
        (src / "yt-dlp-wrapper.vbs").write_text("legacy", encoding="utf-8")
        (src / "core" / "version.py").write_text('APP_VERSION = "2.0.0"\n', encoding="utf-8")
        (src / "runtime" / "pythonw.exe").write_bytes(b"MZ-fake")
        (src / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (src / "tests" / "dummy.py").write_text("", encoding="utf-8")

        appdata = tmp_path / "localappdata"
        dst = appdata / "app"

        res = wi.install_to_local_appdata(source_dir=src, install_dir=dst, update_integrations=False)
        assert res["success"] is True
        assert res["already_installed"] is False
        assert res["has_runtime"] is True
        assert (dst / "main.py").is_file()
        assert (dst / "yt-dlp-wrapper.exe").is_file()
        assert not (dst / "yt-dlp-wrapper.vbs").exists()
        assert (dst / "runtime" / "pythonw.exe").is_file()
        for cfg_name in ("pythonw.exe.config", "python.exe.config"):
            cfg = dst / "runtime" / cfg_name
            assert cfg.is_file()
            assert "loadFromRemoteSources" in cfg.read_text(encoding="utf-8")
        assert not (dst / ".git").exists()
        assert not (dst / "tests").exists()
        assert not (dst / "dist").exists()

        # Same-dir guard
        res_same = wi.install_to_local_appdata(source_dir=dst, install_dir=dst, update_integrations=False)
        assert res_same["already_installed"] is True

        # cleanup_local_appdata preserves installed app/ by default while cleaning tmp/
        (appdata / "tmp").mkdir(parents=True, exist_ok=True)
        (appdata / "tmp" / "old.log").write_text("log", encoding="utf-8")
        stats = wi.cleanup_local_appdata(appdata_dir=appdata, preserve_installed_app=True)
        assert (dst / "main.py").is_file()
        assert not (appdata / "tmp").exists()
        assert stats["removed"] >= 1

    def test_unblock_motw_files_strips_zone_identifier(self, tmp_path):
        import os
        import sys

        if sys.platform != "win32":
            pytest.skip("Windows-only NTFS Zone.Identifier test")

        from core import paths as core_paths

        root = tmp_path / "portable_motw"
        dll_dir = root / "runtime" / "Lib" / "site-packages" / "webview" / "lib"
        dll_dir.mkdir(parents=True)
        main_py = root / "main.py"
        dll_file = dll_dir / "Microsoft.Web.WebView2.Core.dll"
        main_py.write_text("pass\n", encoding="utf-8")
        dll_file.write_bytes(b"MZ-dll")

        for f in (main_py, dll_file):
            with open(f"{f}:Zone.Identifier", "w", encoding="utf-8") as ads:
                ads.write("[ZoneTransfer]\r\nZoneId=3\r\n")

        assert os.path.exists(f"{dll_file}:Zone.Identifier")
        removed = core_paths.unblock_motw_files(root)
        assert removed >= 2
        assert not os.path.exists(f"{main_py}:Zone.Identifier")
        assert not os.path.exists(f"{dll_file}:Zone.Identifier")
        # Subsequent call fast-exits with 0
        assert core_paths.unblock_motw_files(root) == 0

    def test_report_fatal_error_writes_traceback_to_log(self, tmp_path, monkeypatch):
        from core import paths as core_paths

        monkeypatch.setattr(core_paths, "get_app_tmp_dir", lambda: tmp_path)
        try:
            raise RuntimeError("synthetic startup failure")
        except RuntimeError as exc:
            log_path = core_paths.report_fatal_error(exc, ["--settings"], show_dialog=False)

        assert log_path == tmp_path / "daemon.log"
        content = log_path.read_text(encoding="utf-8")
        assert "Unhandled fatal error" in content
        assert "RuntimeError: synthetic startup failure" in content

