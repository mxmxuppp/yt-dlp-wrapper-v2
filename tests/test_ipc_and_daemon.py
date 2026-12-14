# -*- coding: utf-8 -*-
"""Tests for Win32 Named Pipe IPC, AppDaemon RPCs, ClipboardEngine, and Remote Adapters."""

from __future__ import annotations

import os
import time
import uuid
import pytest

from core.registry_store import RegistryStore
from daemon.pipe_ipc import PipeServer, send_pipe_request
from daemon.singleton import AppSingleton
from daemon.app_daemon import AppDaemon
from daemon.clipboard_engine import (
    ClipboardEngine,
    copy_files_to_clipboard_win32,
    get_clipboard_files_win32,
    get_clipboard_text_win32,
    DROPEFFECT_COPY,
)
from ui.daemon_client import DaemonClient, RemoteProxyAdapter, RemoteCookieAdapter
from network.models import ProxyNode
from scraper.models import MediaMetadata


def _unique_pipe(prefix: str = "test") -> str:
    return rf"\\.\pipe\yt_dlp_wrapper_{prefix}_{os.getpid()}_{uuid.uuid4().hex[:8]}"


class TestNamedPipeIPC:
    def test_request_response_and_large_payload(self):
        pipe_name = _unique_pipe("ipc")

        def handler(msg):
            cmd = msg.get("cmd")
            if cmd == "ECHO":
                return {"status": "ok", "echo": msg.get("payload")}
            return {"status": "unknown"}

        server = PipeServer(pipe_name=pipe_name, handler=handler, thread_name="TestPipe")
        server.start()
        try:
            small = send_pipe_request(pipe_name, {"cmd": "ECHO", "payload": "привет"})
            assert small == {"status": "ok", "echo": "привет"}

            # Large UTF-8 payload (> 150 KB)
            big_text = "Ютуб-" * 30000
            big = send_pipe_request(pipe_name, {"cmd": "ECHO", "payload": big_text})
            assert big is not None
            assert big["status"] == "ok"
            assert big["echo"] == big_text
        finally:
            server.stop()

        assert send_pipe_request(pipe_name, {"cmd": "ECHO"}, timeout_ms=100) is None

    def test_send_pipe_request_read_timeout_does_not_hang(self):
        pipe_name = _unique_pipe("ipc_timeout")

        def handler(msg):
            cmd = msg.get("cmd")
            if cmd == "HANG":
                time.sleep(2.0)
                return {"status": "ok"}
            return {"status": "ok", "echo": msg.get("payload")}

        server = PipeServer(pipe_name=pipe_name, handler=handler, thread_name="TestPipeTimeout")
        server.start()
        try:
            t0 = time.monotonic()
            res = send_pipe_request(pipe_name, {"cmd": "HANG"}, timeout_ms=250)
            elapsed = time.monotonic() - t0
            assert res is None
            assert elapsed < 0.8

            # Subsequent healthy call on the same server still succeeds
            ok = send_pipe_request(pipe_name, {"cmd": "ECHO", "payload": "alive"}, timeout_ms=1500)
            assert ok == {"status": "ok", "echo": "alive"}
        finally:
            server.stop()


class TestAppDaemonAndRemoteAdapters:
    def test_daemon_rpc_and_adapters_roundtrip(self, isolated_registry: RegistryStore, tmp_path):
        daemon_pipe = _unique_pipe("daemon")
        ui_pipe = _unique_pipe("ui")
        mutex_name = f"Global\\YtDlpWrapperTestMutex_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        singleton = AppSingleton(mutex_name=mutex_name, fallback_mutex=mutex_name.replace("Global\\", "Local\\"))

        daemon = AppDaemon(
            store=isolated_registry,
            pipe_name=daemon_pipe,
            ui_pipe_name=ui_pipe,
            enable_tray=False,
            singleton=singleton,
        )
        # Seed a single working node in Registry (without spawning sing-box)
        daemon.proxy_manager.nodes = [
            ProxyNode(
                tag="NL-Test-1",
                type="vless",
                server="185.20.10.10",
                server_port=443,
                country="NL",
                actual_country="NL",
                latency_yt=85,
                latency_ytm=95,
                available_services=["youtube", "youtube_music"],
                is_alive=True,
                extra={"uuid": "22222222-2222-2222-2222-222222222222", "tls": True},
            )
        ]
        daemon.proxy_manager.current_node_tag = "NL-Test-1"
        daemon.proxy_manager.save()

        # Start only IPC server & daemon state (avoid starting background sync threads)
        daemon._is_running = True
        daemon.pipe_server.start()
        try:
            client = DaemonClient(pipe_name=daemon_pipe)
            assert client.ping() is True

            state = client.get_state()
            assert state is not None
            assert state["proxy"]["working_nodes"] == 1
            assert state["proxy"]["node_tag"] == "NL-Test-1"
            assert state["cookies"]["yt"] == "none"
            assert set(state["proxy"]["direct"].keys()) == {"youtube", "youtube_music"}
            assert "instagram" not in state["proxy"]["direct"]

            # Test RemoteProxyAdapter over Named Pipe
            proxy_adapter = RemoteProxyAdapter(client)
            assert proxy_adapter.enabled is True
            assert proxy_adapter.is_direct_allowed("youtube") is False

            # Toggle direct_services for youtube ONLY via RPC
            res = client.call("PROXY_TOGGLE_DIRECT", service="youtube")
            assert res and res["status"] == "ok"
            assert proxy_adapter.is_direct_allowed("youtube") is True
            assert proxy_adapter.is_direct_allowed("youtube_music") is False

            # Save & load custom proxies over RPC
            save_res = client.call("PROXY_SET_CUSTOM", text="\n# test\nvless://x@1.2.3.4:443#A\n")
            assert save_res and save_res["status"] == "ok"
            load_res = client.call("PROXY_GET_CUSTOM")
            assert load_res and load_res["text"] == "vless://x@1.2.3.4:443#A"

            # Proxy node selection filters RPCs (get, set, validation, reset)
            flt_get = client.call("PROXY_GET_FILTERS")
            assert flt_get and flt_get["status"] == "ok"
            assert flt_get["filters"]["check_yt_ping"] is True
            assert flt_get["filters"]["check_ytm_next"] is False

            flt_bad = client.call("PROXY_SET_FILTERS", filters={"check_yt_ping": False, "check_ytm_ping": False})
            assert flt_bad and flt_bad["ok"] is False

            flt_set = client.call(
                "PROXY_SET_FILTERS",
                filters={"check_ytm_next": True, "check_ytm_song": True, "check_ytm_videoplayback": True, "max_latency_ms": 1000},
            )
            assert flt_set and flt_set["ok"] is True
            assert flt_set["filters"]["check_ytm_next"] is True
            assert flt_set["filters"]["check_ytm_song"] is True
            assert flt_set["filters"]["check_ytm_videoplayback"] is True
            assert flt_set["filters"]["max_latency_ms"] == 1000
            assert flt_set["data"]["filters"]["check_ytm_next"] is True

            flt_reset = client.call("PROXY_RESET_FILTERS")
            assert flt_reset and flt_reset["ok"] is True
            assert flt_reset["filters"]["check_ytm_next"] is False
            assert flt_reset["filters"]["max_latency_ms"] == 1500

            # Systemwide shared port RPCs (validation + persistence without starting sing-box)
            bad_port = client.call("PROXY_SET_SHARED_PORT", port=80)
            assert bad_port and bad_port["ok"] is False
            good_port = client.call("PROXY_SET_SHARED_PORT", port=14567)
            assert good_port and good_port["ok"] is True
            assert good_port["data"]["shared_port"] == 14567
            # Disable proxy first so toggling shared port persists cleanly without spawning _libbox in this unit test
            daemon.proxy_manager.enabled = False
            tog_res = client.call("PROXY_TOGGLE_SHARED_PORT")
            assert tog_res and tog_res["ok"] is True
            assert tog_res["data"]["shared_port_enabled"] is True
            daemon.proxy_manager.enabled = True

            # Track active downloads + last downloaded file via RPC
            sample_video = tmp_path / "Последняя загрузка.mp4"
            sample_video.write_bytes(b"fake-mp4-data")
            client.notify_download_start("dl-1")
            assert daemon.get_active_downloads_count() == 1
            client.notify_download_end("dl-1", filepath=str(sample_video))
            assert daemon.get_active_downloads_count() == 0
            assert daemon.get_last_download_path() == str(sample_video)
            assert isolated_registry.get_str("Settings", "LastDownloadedFile") == str(sample_video)

            copy_resp = client.call("COPY_LAST_DOWNLOAD")
            assert copy_resp and copy_resp["status"] == "ok" and copy_resp["ok"] is True
            assert get_clipboard_files_win32() == [os.path.normpath(str(sample_video.resolve()))]

            # Test RemoteCookieAdapter over Named Pipe after saving cookies on daemon
            future = int(time.time()) + 10 * 86400
            netscape = (
                "# Netscape HTTP Cookie File\n"
                f".youtube.com\tTRUE\t/\tTRUE\t{future}\tSAPISID\tremote_sapi\n"
                f".youtube.com\tTRUE\t/\tTRUE\t{future}\tSID\tremote_sid\n"
                f".youtube.com\tTRUE\t/\tTRUE\t{future}\tLOGIN_INFO\tremote_login\n"
            )
            daemon.cookie_manager.save_netscape_cookies(netscape, browser="Edge", browser_path=r"C:\Edge\Default")

            cookie_adapter = RemoteCookieAdapter(client)
            assert cookie_adapter.is_ready is True
            headers = cookie_adapter.get_youtube_auth_headers()
            assert headers is not None
            assert "SAPISIDHASH" in headers["Authorization"]

            tmp_cookie_path = None
            with cookie_adapter.netscape_temp_file() as p:
                assert p is not None
                tmp_cookie_path = p
                assert os.path.isfile(p)
            assert tmp_cookie_path and not os.path.exists(tmp_cookie_path)

            # Passive status commands must NOT bump proxy_supervisor.last_user_activity
            old_ts = time.time() - 999.0
            daemon.proxy_supervisor.last_user_activity = old_ts
            assert client.ping() is True
            assert client.call("PROXY_GET_STATE")["status"] == "ok"
            assert daemon.proxy_supervisor.last_user_activity == old_ts

            # Multi-Profile & Dual-Lane IPC roundtrip
            cr = client.call("PROXY_CREATE_PROFILE", name="YTM Profile", source_type="url", subscription_url="https://example.com/s", preset="ytm403")
            assert cr and cr["ok"] is True and cr["profile_id"]
            pid2 = cr["profile_id"]

            lp = client.call("PROXY_LIST_PROFILES")
            assert lp and len(lp["profiles"]) == 2

            upd = client.call("PROXY_UPDATE_PROFILE", profile_id=pid2, name="YTM Renamed", refresh_interval_min=60)
            assert upd and upd["ok"] is True
            assert any(p["id"] == pid2 and p["name"] == "YTM Renamed" and p["refresh_interval_min"] == 60 for p in upd["data"]["profiles"])

            sh_pin = client.call("PROXY_SET_SHARED_PROFILE", profile_id=pid2)
            assert sh_pin and sh_pin["ok"] is True
            assert sh_pin["data"]["shared_profile_id"] == pid2

            preset_r = client.call("PROXY_APPLY_FILTER_PRESET", preset="ytm403")
            assert preset_r and preset_r["ok"] is True
            assert preset_r["filters"]["check_ytm_next"] is True
            assert preset_r["filters"]["check_ytm_song"] is False

            fb_r = client.call("PROXY_DOWNLOAD_FEEDBACK", node_tag="NL-Test-1", speed_kbps=14500, ok=True)
            assert fb_r and fb_r["status"] == "ok"
            assert daemon.proxy_manager.get_node("NL-Test-1").speed_kbps == 14500

            del_r = client.call("PROXY_DELETE_PROFILE", profile_id=pid2)
            assert del_r and del_r["ok"] is True
            assert del_r["data"]["shared_profile_id"] == ""
        finally:
            daemon.pipe_server.stop()
            daemon._is_running = False
            singleton.release()


class TestClipboardEngineEventDriven:
    def test_caches_youtube_and_ignores_instagram(self, monkeypatch):
        scraped_urls = []

        class FakeYTScraper:
            def __init__(self, cookie_manager=None):
                pass

            def scrape(self, url, proxy_url=None, timeout=4.5, client_profile="VISIONOS"):
                scraped_urls.append(url)
                from scraper.models import StreamFormat
                return MediaMetadata(
                    id="dQw4w9WgXcQ",
                    title="Rick Astley",
                    webpage_url=url,
                    author="Rick",
                    duration=212,
                    formats=[StreamFormat(format_id="251", url="https://example.com/251", has_video=False, has_audio=True)],
                )

        import scraper.youtube as yt_mod
        monkeypatch.setattr(yt_mod, "YouTubeScraper", FakeYTScraper)

        engine = ClipboardEngine(direct_allowed_fn=lambda svc: True)

        # Instagram URL must be completely ignored
        engine.on_clipboard_event("https://www.instagram.com/reel/CxYz12345/")
        time.sleep(0.1)
        assert scraped_urls == []

        # YouTube URL must be pre-scraped and cached
        yt_url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        engine.on_clipboard_event(yt_url)

        deadline = time.time() + 2.0
        cached = None
        while time.time() < deadline:
            cached = engine.get_metadata(yt_url)
            if cached is not None:
                break
            time.sleep(0.03)

        assert cached is not None
        assert cached.title == "Rick Astley"
        assert scraped_urls == [yt_url]

    def test_prefers_direct_when_allowed_and_skips_360p_sabr_stub(self, monkeypatch):
        from scraper.models import StreamFormat

        calls = []

        class StubScraper:
            def __init__(self, cookie_manager=None):
                pass

            def scrape(self, url, proxy_url=None, timeout=4.5, client_profile="VISIONOS"):
                calls.append((url, proxy_url, client_profile))
                if "stub360" in url:
                    # Single progressive 360p SABR stub — must NOT be cached
                    return MediaMetadata(
                        id="stub360aaaa",
                        title="Stub 360p",
                        webpage_url=url,
                        formats=[StreamFormat(format_id="18", url="https://example.com/18", height=360, has_video=True, has_audio=True)],
                    )
                # Direct returns full adaptive streams; proxy returns degraded 360p
                if proxy_url is None:
                    return MediaMetadata(
                        id="full2k12345",
                        title="Full 2K",
                        webpage_url=url,
                        formats=[
                            StreamFormat(format_id="308", url="https://example.com/308", height=1440, has_video=True, has_audio=False),
                            StreamFormat(format_id="251", url="https://example.com/251", has_video=False, has_audio=True),
                        ],
                    )
                return MediaMetadata(
                    id="full2k12345",
                    title="Degraded 360p",
                    webpage_url=url,
                    formats=[StreamFormat(format_id="18", url="https://example.com/18", height=360, has_video=True, has_audio=True)],
                )

        import scraper.youtube as yt_mod
        monkeypatch.setattr(yt_mod, "YouTubeScraper", StubScraper)

        engine = ClipboardEngine(
            proxy_fn=lambda: "http://127.0.0.1:12211",
            direct_allowed_fn=lambda svc: True,
        )

        # 1. When direct is allowed, must try direct FIRST even if proxy is available
        full_url = "https://www.youtube.com/watch?v=full2k12345"
        engine.on_clipboard_event(full_url)
        deadline = time.time() + 2.0
        cached = None
        while time.time() < deadline:
            cached = engine.get_metadata(full_url)
            if cached is not None:
                break
            time.sleep(0.02)

        assert cached is not None
        assert cached.title == "Full 2K"
        assert cached.used_proxy is False
        assert calls[0] == (full_url, None, "VISIONOS")

        # 2. Single 360p progressive stub must NEVER be stored in clipboard cache
        stub_url = "https://www.youtube.com/watch?v=stub360aaaa"
        engine.on_clipboard_event(stub_url)
        deadline = time.time() + 2.0
        while time.time() < deadline:
            with engine._lock:
                if stub_url not in engine._active_scrapes and any(c[0] == stub_url for c in calls):
                    break
            time.sleep(0.02)
        assert engine.get_metadata(stub_url) is None


class TestWin32FileClipboard:
    def test_copy_files_sets_hdrop_dropeffect_filenamew_without_text(self, tmp_path):
        import ctypes
        import struct
        from ctypes import wintypes

        # Non-existent file must return False
        assert copy_files_to_clipboard_win32(tmp_path / "missing.mp4") is False

        clip_file = tmp_path / "Клип для CapCut и Telegram.mp4"
        clip_file.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        expected = os.path.normpath(str(clip_file.resolve()))

        assert copy_files_to_clipboard_win32(clip_file) is True
        assert get_clipboard_files_win32() == [expected]
        # Must NOT set CF_UNICODETEXT so Telegram/CapCut paste the file instead of text
        assert get_clipboard_text_win32() is None

        # Verify Preferred DropEffect == DROPEFFECT_COPY and FileNameW == expected
        from daemon.clipboard_engine import _open_clipboard_win32

        with _open_clipboard_win32() as ctx:
            assert ctx is not None
            user32, kernel32 = ctx
            fmt_effect = user32.RegisterClipboardFormatW("Preferred DropEffect")
            fmt_fnw = user32.RegisterClipboardFormatW("FileNameW")

            h_eff = user32.GetClipboardData(fmt_effect)
            assert h_eff
            ptr_eff = kernel32.GlobalLock(h_eff)
            try:
                (effect_val,) = struct.unpack("<I", ctypes.string_at(ptr_eff, 4))
            finally:
                kernel32.GlobalUnlock(h_eff)
            assert effect_val == DROPEFFECT_COPY

            h_fnw = user32.GetClipboardData(fmt_fnw)
            assert h_fnw
            ptr_fnw = kernel32.GlobalLock(h_fnw)
            try:
                fnw_val = ctypes.wstring_at(ptr_fnw)
            finally:
                kernel32.GlobalUnlock(h_fnw)
            assert fnw_val == expected


class TestWin32DaemonTrayRecovery:
    def test_taskbar_created_readds_tray_icon(self, monkeypatch):
        import daemon.win32_tray as tray_mod

        calls = []

        def fake_notify(msg_flag, nid_ptr):
            calls.append(msg_flag)
            return True

        monkeypatch.setattr(tray_mod.shell32, "Shell_NotifyIconW", fake_notify)
        monkeypatch.setattr(tray_mod.user32, "AddClipboardFormatListener", lambda hwnd: True)
        monkeypatch.setattr(tray_mod.user32, "SetTimer", lambda *a: 1)
        monkeypatch.setattr(tray_mod.user32, "FindWindowW", lambda cls, title: 9001)

        tray = tray_mod.Win32DaemonTray()
        tray._wm_taskbar_created = 0xC123
        tray._hicon = 1234
        tray._hwnd = 5678
        tray._clipboard_registered = False

        rc = tray._wndproc(5678, 0xC123, 0, 0)
        assert rc == 0
        assert calls == [tray_mod.NIM_DELETE, tray_mod.NIM_ADD]
        assert tray._icon_added is True
        assert tray._clipboard_registered is True
        assert tray._retry_attempts_left > 0

    def test_watchdog_recovers_on_shell_tray_hwnd_change_and_silent_icon_drop(self, monkeypatch):
        import daemon.win32_tray as tray_mod

        calls = []
        state = {"shell_hwnd": 1000, "modify_ok": True}

        def fake_notify(msg_flag, nid_ptr):
            calls.append(msg_flag)
            if msg_flag == tray_mod.NIM_MODIFY:
                return state["modify_ok"]
            return True

        monkeypatch.setattr(tray_mod.shell32, "Shell_NotifyIconW", fake_notify)
        monkeypatch.setattr(tray_mod.user32, "FindWindowW", lambda cls, title: state["shell_hwnd"])
        monkeypatch.setattr(tray_mod.user32, "AddClipboardFormatListener", lambda hwnd: True)

        tray = tray_mod.Win32DaemonTray()
        tray._hwnd = 5678
        tray._hicon = 1234
        tray._running = True
        tray._icon_added = True
        tray._last_shell_tray_hwnd = 1000

        # 1) Explorer / Windhawk recreated Shell_TrayWnd (new HWND 2000) without TaskbarCreated
        state["shell_hwnd"] = 2000
        assert tray._wndproc(5678, tray_mod.WM_TIMER, tray_mod._ID_TIMER_WATCHDOG, 0) == 0
        assert calls == [tray_mod.NIM_DELETE, tray_mod.NIM_ADD]
        assert tray._last_shell_tray_hwnd == 2000

        # 2) Same Shell_TrayWnd, but Windhawk mod dropped our icon (NIM_MODIFY returns False)
        calls.clear()
        state["modify_ok"] = False
        assert tray._wndproc(5678, tray_mod.WM_TIMER, tray_mod._ID_TIMER_WATCHDOG, 0) == 0
        assert calls == [tray_mod.NIM_MODIFY, tray_mod.NIM_DELETE, tray_mod.NIM_ADD]
        assert tray._icon_added is True

    def test_update_status_readds_icon_when_modify_fails(self, monkeypatch):
        import daemon.win32_tray as tray_mod

        calls = []

        def fake_notify(msg_flag, nid_ptr):
            calls.append(msg_flag)
            if msg_flag == tray_mod.NIM_MODIFY:
                return False  # Simulate icon wiped by Explorer restart
            return True

        monkeypatch.setattr(tray_mod.shell32, "Shell_NotifyIconW", fake_notify)

        tray = tray_mod.Win32DaemonTray()
        tray._hwnd = 5678
        tray._hicon = 1234
        tray._running = True

        tray.update_status(proxy_status="Прокси: ON (NL)")
        assert calls == [tray_mod.NIM_MODIFY, tray_mod.NIM_ADD]
        assert tray._icon_added is True

    def test_add_tray_icon_with_retries_succeeds_after_transient_failures(self, monkeypatch):
        import daemon.win32_tray as tray_mod

        attempts = {"n": 0}

        def fake_notify(msg_flag, nid_ptr):
            attempts["n"] += 1
            return attempts["n"] >= 3

        monkeypatch.setattr(tray_mod.shell32, "Shell_NotifyIconW", fake_notify)
        monkeypatch.setattr(tray_mod, "_NIM_ADD_RETRY_DELAY", 0.001)

        tray = tray_mod.Win32DaemonTray()
        tray._hicon = 1234
        tray._running = True

        assert tray._add_tray_icon_with_retries(5678) is True
        assert attempts["n"] == 3
        assert tray._icon_added is True
