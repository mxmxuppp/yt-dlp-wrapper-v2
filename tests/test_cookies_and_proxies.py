# -*- coding: utf-8 -*-
"""Tests for Registry-backed CookieManager, CookHook YouTube-only filter, and compressed ProxyManager."""

from __future__ import annotations

import os
import json
import time
import winreg
import pytest

from core.registry_store import RegistryStore
from auth.cookie_manager import CookieManager, CookieStatus
from auth.cookhook import convert_to_netscape, ALLOWED_DOMAINS
from network.models import ProxyNode, ProxyStatus
from network.proxy_manager import ProxyManager, clean_custom_proxies_text
from network.singbox_config import (
    generate_singbox_config,
    is_valid_shared_port,
    DEFAULT_LISTEN_PORT,
    DEFAULT_SHARED_PORT,
    DEFAULT_CLASH_API_PORT,
    DEFAULT_WORKER_PORT_OFFSET,
)
from network.singbox_runner import is_port_in_use


def _make_sample_netscape(future_ts: int) -> str:
    return "\n".join([
        "# Netscape HTTP Cookie File",
        f".youtube.com\tTRUE\t/\tTRUE\t{future_ts}\tSAPISID\ttest_sapisid_value_123",
        f".youtube.com\tTRUE\t/\tTRUE\t{future_ts}\tSID\ttest_sid_value",
        f".youtube.com\tTRUE\t/\tTRUE\t{future_ts}\tLOGIN_INFO\ttest_login_info",
        f".youtube.com\tTRUE\t/\tTRUE\t{future_ts}\t__Secure-1PAPISID\ttest_1papisid",
        f".youtube.com\tTRUE\t/\tTRUE\t{future_ts}\tVISITOR_INFO1_LIVE\ttest_visitor",
    ]) + "\n"


class TestCookieManager:
    def test_empty_registry_is_none(self, isolated_registry: RegistryStore):
        cm = CookieManager(store=isolated_registry)
        assert cm.status == CookieStatus.NONE
        assert cm.is_ready is False
        assert cm.total_count == 0

    def test_save_reload_auth_headers_and_ephemeral_temp_file(self, isolated_registry: RegistryStore):
        future = int(time.time()) + 30 * 86400
        netscape = _make_sample_netscape(future)

        cm = CookieManager(store=isolated_registry)
        cm.save_netscape_cookies(netscape, browser="Chrome", browser_path=r"C:\Chrome\Default")

        assert cm.status == CookieStatus.FRESH
        assert cm.is_ready is True
        assert cm.total_count == 5

        # Reload from Registry in a fresh CookieManager instance
        cm2 = CookieManager(store=isolated_registry)
        assert cm2.status == CookieStatus.FRESH
        assert cm2.total_count == 5

        headers = cm2.get_youtube_auth_headers()
        assert headers is not None
        assert "SAPISIDHASH" in headers["Authorization"]
        assert "SAPISID=test_sapisid_value_123" in headers["Cookie"]

        # Ephemeral temp file must exist ONLY inside context manager and be deleted after
        captured_path = None
        with cm2.netscape_temp_file() as path:
            assert path is not None
            captured_path = path
            assert os.path.isfile(path)
            with open(path, "r", encoding="utf-8") as f:
                assert "SAPISID" in f.read()
        assert captured_path is not None
        assert not os.path.exists(captured_path)

    def test_cookhook_excludes_instagram_and_evil_domains_and_keeps_session_zero(self):
        assert not any("instagram" in d for d in ALLOWED_DOMAINS)
        future = int(time.time()) + 86400
        raw_cookies = [
            {"domain": ".youtube.com", "path": "/", "secure": True, "expires": future, "name": "SAPISID", "value": "ok"},
            {"domain": ".google.com", "path": "/", "secure": True, "expires": future, "name": "SID", "value": "ok2"},
            {"domain": ".google.com", "path": "/", "secure": True, "expires": -1, "name": "__Secure-1PSIDRTS", "value": "rts_tok"},
            {"domain": ".evilgoogle.com", "path": "/", "secure": True, "expires": future, "name": "SID", "value": "spoof"},
            {"domain": ".instagram.com", "path": "/", "secure": True, "expires": future, "name": "sessionid", "value": "nope"},
            {"domain": ".facebook.com", "path": "/", "secure": True, "expires": future, "name": "c_user", "value": "nope2"},
        ]
        netscape, count = convert_to_netscape(raw_cookies)
        assert count == 3
        assert ".youtube.com" in netscape
        assert ".google.com" in netscape
        assert "__Secure-1PSIDRTS" in netscape
        assert "\t0\t__Secure-1PSIDRTS\trts_tok" in netscape
        assert "evilgoogle.com" not in netscape.lower()
        assert "instagram" not in netscape.lower()
        assert "facebook" not in netscape.lower()

    def test_dpapi_encryption_legacy_migration_and_error_preserves_valid_cookies(self, isolated_registry: RegistryStore):
        from auth.cookie_manager import DPAPI_VALUE_NAME, LEGACY_VALUE_NAME, COOKIES_SECTION
        from auth.cookhook import record_cookie_error

        future = int(time.time()) + 30 * 86400
        netscape = _make_sample_netscape(future)

        # Simulate legacy plaintext zlib+b64 entry in registry
        isolated_registry.set_compressed_text(COOKIES_SECTION, LEGACY_VALUE_NAME, netscape)
        isolated_registry.set_str(COOKIES_SECTION, "Status", "ready")

        cm = CookieManager(store=isolated_registry)
        assert cm.is_ready is True
        assert cm.total_count == 5
        # Must have transparently migrated to DPAPI and removed plaintext legacy key
        assert isolated_registry.get_str(COOKIES_SECTION, DPAPI_VALUE_NAME, "").startswith("dpapi:")
        assert isolated_registry.get_str(COOKIES_SECTION, LEGACY_VALUE_NAME, "") == ""

        # Transient refresh error MUST NOT wipe or invalidate existing working cookies
        record_cookie_error("Браузер открыт", store=isolated_registry)
        cm2 = CookieManager(store=isolated_registry)
        assert cm2.is_ready is True
        assert cm2.total_count == 5
        assert cm2.metadata.get("last_error") == "Браузер открыт"

    def test_safe_temp_copy_copies_only_cookies_without_junctions_and_honest_verify(self, tmp_path):
        from auth.cookhook import _copy_chromium_cookies_to_temp, _is_reparse_point, verify_youtube_account

        ud = tmp_path / "User Data"
        prof = ud / "Default"
        net = prof / "Network"
        net.mkdir(parents=True)
        (ud / "Local State").write_text('{"os_crypt":{}}', encoding="utf-8")
        (net / "Cookies").write_bytes(b"SQLite format 3\x00test")
        (prof / "HugeCache.bin").write_bytes(b"X" * 1024)

        tmp_ud, prof_dir, err = _copy_chromium_cookies_to_temp(prof, "Default")
        try:
            assert err is None and tmp_ud is not None and prof_dir == "Default"
            assert _is_reparse_point(tmp_ud / "Default") is False
            assert (tmp_ud / "Local State").is_file()
            assert (tmp_ud / "Default" / "Network" / "Cookies").read_bytes() == b"SQLite format 3\x00test"
            assert not (tmp_ud / "Default" / "HugeCache.bin").exists()
        finally:
            if tmp_ud and tmp_ud.exists():
                import shutil
                shutil.rmtree(tmp_ud, ignore_errors=True)

        # verify_youtube_account must NOT lie authenticated=True when network/proxy fails
        future = int(time.time()) + 3600
        acct = verify_youtube_account(_make_sample_netscape(future), timeout=0.5, proxy_url="http://127.0.0.1:1")
        assert acct is not None
        assert acct.authenticated is False
        assert acct.extra_info.get("reason") == "network_error"

    def test_legacy_reverse_cdp_junction_safe_revert_on_ntfs(self, isolated_registry: RegistryStore, tmp_path):
        import _winapi
        from auth.cookhook import revert_reverse_cdp_junction, _is_reparse_point, _strip_cdp_flags, _parse_cdp_flags

        browser_root = tmp_path / "Helium"
        fake_exe = browser_root / "Application" / "chrome.exe"
        fake_exe.parent.mkdir(parents=True)
        fake_exe.write_bytes(b"")

        user_data = browser_root / "User Data"
        real_dir = browser_root / "User Data Real"
        marker = real_dir / "Default" / "Cookies"
        marker.parent.mkdir(parents=True)
        marker.write_text("my-real-cookies-data", encoding="utf-8")
        _winapi.CreateJunction(str(real_dir), str(user_data))
        assert _is_reparse_point(user_data) is True

        rev_ok, rev_err = revert_reverse_cdp_junction(
            exe_path=fake_exe,
            user_data_override=user_data,
            store=isolated_registry,
            check_running=False,
        )
        assert rev_ok is True, f"revert failed: {rev_err}"
        assert not real_dir.exists()
        assert user_data.is_dir()
        assert _is_reparse_point(user_data) is False
        assert (user_data / "Default" / "Cookies").read_text(encoding="utf-8") == "my-real-cookies-data"

        # Strip legacy CDP flags cleanly while keeping unrelated user flags
        legacy = '--remote-debugging-port=9222 --remote-allow-origins=* --user-data-dir="C:\\Chrome\\User Data Real" --single-argument %1'
        assert _parse_cdp_flags(legacy) == (True, 9222, True)
        assert _strip_cdp_flags(legacy) == "--single-argument %1"


class TestProxyManagerCompressionAndBehavior:
    def test_empty_registry_is_honest_no_nodes(self, isolated_registry: RegistryStore):
        pm = ProxyManager(store=isolated_registry, auto_start=False)
        assert pm.nodes == []
        assert pm.status == ProxyStatus.NO_NODES
        assert pm.current_country == "NO NODES"
        assert pm.get_current_node() is None
        # Must NEVER invent fake 127.0.0.1:1080 nodes
        assert len(pm.nodes) == 0

    def test_saves_only_working_unique_nodes_maximally_compressed(self, isolated_registry: RegistryStore):
        pm = ProxyManager(store=isolated_registry, auto_start=False)

        working_nodes = [
            ProxyNode(
                tag=f"DE-Fast-{i}",
                type="vless",
                server=f"185.20.10.{i + 1}",
                server_port=443,
                country="DE",
                actual_country="DE",
                latency_yt=90 + i * 5,
                latency_ytm=105 + i * 5,
                available_services=["youtube", "youtube_music"],
                is_alive=True,
                extra={"uuid": f"00000000-0000-0000-0000-{i:012d}", "tls": True, "sni": "example.de", "flow": ""},
            )
            for i in range(15)
        ]
        dead_node = ProxyNode(
            tag="Dead-US",
            type="vless",
            server="198.51.100.1",
            server_port=443,
            country="US",
            is_alive=False,
            available_services=[],
        )
        no_service_node = ProxyNode(
            tag="NoSvc-NL",
            type="vless",
            server="198.51.100.2",
            server_port=443,
            country="NL",
            is_alive=True,
            available_services=[],
        )
        cf_ip_node = ProxyNode(
            tag="CF-Allowed",
            type="vless",
            server="104.21.10.5",
            server_port=443,
            country="NL",
            actual_country="NL",
            is_alive=True,
            available_services=["youtube", "youtube_music"],
            latency_yt=50,
            latency_ytm=60,
        )
        duplicate_node = ProxyNode(
            tag="DE-Dup",
            type="vless",
            server="185.20.10.1",
            server_port=443,
            country="DE",
            actual_country="DE",
            latency_yt=200,
            available_services=["youtube"],
            is_alive=True,
            extra={"uuid": "00000000-0000-0000-0000-000000000000", "tls": True},
        )

        pm.nodes = working_nodes + [dead_node, no_service_node, cf_ip_node, duplicate_node]
        pm.save()

        # Verify raw REG_BINARY zlib compression size vs full uncompressed dicts
        found, raw_blob, reg_type = isolated_registry._get_raw("Proxy", "NodesCache")
        assert found is True
        assert reg_type == winreg.REG_BINARY
        full_uncompressed = json.dumps([n.to_dict() for n in pm.nodes]).encode("utf-8")
        assert len(raw_blob) < len(full_uncompressed) * 0.25

        # Reload in fresh manager: 15 working nodes + CF-IP node survive; dead/no-svc/dup dropped
        pm2 = ProxyManager(store=isolated_registry, auto_start=False)
        assert len(pm2.nodes) == 16
        tags = {n.tag for n in pm2.nodes}
        assert "Dead-US" not in tags
        assert "NoSvc-NL" not in tags
        assert "CF-Allowed" in tags
        assert "DE-Dup" not in tags
        assert pm2.nodes[0].effective_country == "DE"
        assert pm2.nodes[0].latency_yt == 90
        assert pm2.nodes[0].available_services == ["youtube", "youtube_music"]

    def test_custom_proxies_cleaned_and_compressed(self, isolated_registry: RegistryStore):
        raw = "\n\n# comment line\nvless://abc@1.2.3.4:443#Node1\n\nvless://abc@1.2.3.4:443#Node1\ntrojan://xyz@5.6.7.8:443#Node2\n"
        cleaned = clean_custom_proxies_text(raw)
        assert cleaned == "vless://abc@1.2.3.4:443#Node1\ntrojan://xyz@5.6.7.8:443#Node2"

        pm = ProxyManager(store=isolated_registry, auto_start=False)
        pm.set_custom_proxies_text(raw)
        assert pm.get_custom_proxies_text() == cleaned

        found, _, reg_type = isolated_registry._get_raw("Proxy", "CustomProxies")
        assert found is True
        assert reg_type == winreg.REG_BINARY

    def test_singbox_config_idle_1_port_vs_sync_8_ports(self):
        node = ProxyNode(
            tag="DE-1",
            type="vless",
            server="185.20.10.5",
            server_port=443,
            country="DE",
            extra={"uuid": "11111111-1111-1111-1111-111111111111", "tls": True, "sni": "example.de"},
        )
        # Idle config: 1 mixed port only
        idle_cfg = generate_singbox_config([node], listen_port=DEFAULT_LISTEN_PORT, worker_count=0)
        assert len(idle_cfg["inbounds"]) == 1
        assert idle_cfg["inbounds"][0]["listen_port"] == DEFAULT_LISTEN_PORT

        # Sync config: 1 mixed port + 8 worker ports (DEFAULT_LISTEN_PORT + DEFAULT_WORKER_PORT_OFFSET + i)
        sync_cfg = generate_singbox_config([node], listen_port=DEFAULT_LISTEN_PORT, worker_count=8)
        assert len(sync_cfg["inbounds"]) == 9
        worker_ports = [ib["listen_port"] for ib in sync_cfg["inbounds"][1:]]
        assert worker_ports == [DEFAULT_LISTEN_PORT + DEFAULT_WORKER_PORT_OFFSET + i for i in range(8)]

    def test_shared_port_config_and_validation(self):
        assert is_valid_shared_port(DEFAULT_SHARED_PORT) is True
        assert is_valid_shared_port(12215) is True
        assert is_valid_shared_port(80) is False
        assert is_valid_shared_port(70000) is False
        assert is_valid_shared_port(DEFAULT_LISTEN_PORT) is False
        assert is_valid_shared_port(DEFAULT_CLASH_API_PORT) is False
        assert is_valid_shared_port(DEFAULT_LISTEN_PORT + DEFAULT_WORKER_PORT_OFFSET) is False

        node = ProxyNode(
            tag="DE-1",
            type="vless",
            server="185.20.10.5",
            server_port=443,
            country="DE",
            extra={"uuid": "11111111-1111-1111-1111-111111111111", "tls": True, "sni": "example.de"},
        )
        cfg = generate_singbox_config([node], listen_port=DEFAULT_LISTEN_PORT, worker_count=0, shared_port=10808)
        inbounds = {ib["tag"]: ib for ib in cfg["inbounds"]}
        assert set(inbounds.keys()) == {"mixed-in", "shared-in"}
        assert inbounds["shared-in"]["type"] == "mixed"
        assert inbounds["shared-in"]["listen"] == "127.0.0.1"
        assert inbounds["shared-in"]["listen_port"] == 10808
        global_rule = [r for r in cfg["route"]["rules"] if r.get("outbound") == "GLOBAL"][0]
        shared_rule = [r for r in cfg["route"]["rules"] if r.get("outbound") == "SHARED"][0]
        assert global_rule["inbound"] == ["mixed-in"]
        assert shared_rule["inbound"] == ["shared-in"]
        outbounds_by_tag = {o["tag"]: o for o in cfg["outbounds"]}
        assert "GLOBAL" in outbounds_by_tag
        assert "SHARED" in outbounds_by_tag
        assert outbounds_by_tag["SHARED"]["type"] == "selector"

    def test_shared_port_persistence_and_live_libbox_socket(self, isolated_registry: RegistryStore):
        import socket

        def _pick_free_ports(count: int) -> list[int]:
            socks = []
            ports = []
            try:
                for _ in range(count):
                    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    s.bind(("127.0.0.1", 0))
                    ports.append(s.getsockname()[1])
                    socks.append(s)
            finally:
                for s in socks:
                    s.close()
            return ports

        listen_p, api_p, shared_p = _pick_free_ports(3)
        pm = ProxyManager(store=isolated_registry, listen_port=listen_p, api_port=api_p, auto_start=False)
        pm.nodes = [
            ProxyNode(
                tag="DE-Live-1",
                type="socks5",
                server="185.20.10.5",
                server_port=1080,
                country="DE",
                actual_country="DE",
                latency_yt=80,
                latency_ytm=90,
                available_services=["youtube", "youtube_music"],
                is_alive=True,
            )
        ]
        pm.current_node_tag = "DE-Live-1"
        pm.save()

        ok, err = pm.set_shared_port(shared_p)
        assert ok is True, err
        # Persistence check in fresh manager
        pm_reloaded = ProxyManager(store=isolated_registry, listen_port=listen_p, api_port=api_p, auto_start=False)
        assert pm_reloaded.shared_port == shared_p
        assert pm_reloaded.shared_port_enabled is False

        try:
            # Start without shared port -> only internal port listens
            assert pm.start(worker_count=0) is True
            assert is_port_in_use(listen_p) is True
            assert is_port_in_use(shared_p) is False

            # Enable shared port -> external mixed port opens immediately
            ok, err = pm.set_shared_port_enabled(True)
            assert ok is True, err
            assert is_port_in_use(shared_p) is True
            assert pm.get_state_dict()["shared_port_active"] is True

            # Disable shared port -> external port closes, internal port stays open
            ok, err = pm.set_shared_port_enabled(False)
            assert ok is True, err
            assert is_port_in_use(shared_p) is False
            assert is_port_in_use(listen_p) is True
            assert pm.get_state_dict()["shared_port_active"] is False
        finally:
            pm.stop()

    def test_egress_parsers_google_and_aws(self, monkeypatch):
        from network import proxy_probe as probe_mod
        from network.proxy_manager import (
            parse_google_sw_data,
            parse_plain_ip,
            check_outbound_country,
        )

        # 1. Google /sw.js_data parser (including VisitorData protobuf true GeoIP override when inner[1] falls back to US)
        sample_sw = ')]}\'\n\n[["yt.sw.adr",null,[[["zh-TW","TW",null,"103.246.219.152",null,"Generic"]]]]]'
        assert parse_google_sw_data(sample_sw) == ("TW", "103.246.219.152")
        sample_sw_uz = (
            ')]}\'\n\n[["yt.sw.adr",null,[[["en","US",null,"213.230.78.170",'
            'null,null,null,null,null,null,null,"","","CgszdVRNOHFUMGY5dyjv09nYBjIKCgJVWhIEGgAgNUgB"]]]]]'
        )
        assert parse_google_sw_data(sample_sw_uz) == ("UZ", "213.230.78.170")
        assert parse_google_sw_data("garbage") == (None, None)

        # 2. AWS plain IP parser
        assert parse_plain_ip("213.230.78.170\n") == "213.230.78.170"
        assert parse_plain_ip("2001:4860:4860::8888\n") == "2001:4860:4860::8888"
        assert parse_plain_ip("not-an-ip") is None

        # 3. Fallback chain via pooled requests.Session: Google primary -> AWS fallback for IP
        class _FakeResp:
            def __init__(self, body: bytes, status_code: int = 200):
                self.content = body
                self.text = body.decode("utf-8", errors="ignore")
                self.status_code = status_code

        class _FakeSession:
            def __init__(self, mode: str):
                self.mode = mode

            def get(self, url, headers=None, timeout=3.5, **kw):
                if self.mode == "google" and "sw.js_data" in url:
                    return _FakeResp(sample_sw.encode("utf-8"))
                if self.mode == "aws_fallback" and "amazonaws.com" in url:
                    return _FakeResp(b"213.230.78.170\n")
                raise OSError("blocked")

            def close(self):
                pass

        monkeypatch.setattr(probe_mod, "create_probe_session", lambda *a, **kw: _FakeSession("google"))
        assert check_outbound_country(proxy_url=None) == ("TW", "103.246.219.152")

        monkeypatch.setattr(probe_mod, "create_probe_session", lambda *a, **kw: _FakeSession("aws_fallback"))
        assert check_outbound_country(proxy_url=None) == (None, "213.230.78.170")

    def test_strict_latency_cap_filters_slow_nodes_on_ping_save_and_load(self, isolated_registry: RegistryStore, monkeypatch):
        from network.proxy_manager import MAX_NODE_LATENCY_MS, HEALTH_PROBE_MAX_LATENCY_MS

        pm = ProxyManager(store=isolated_registry, auto_start=False)
        fast = ProxyNode(
            tag="NL-Fast",
            type="vless",
            server="185.20.10.1",
            server_port=443,
            country="NL",
            actual_country="NL",
            latency_yt=210,
            latency_ytm=240,
            available_services=["youtube", "youtube_music"],
            is_alive=True,
        )
        slow = ProxyNode(
            tag="JP-Slow",
            type="shadowsocks",
            server="8.216.9.151",
            server_port=443,
            country="JP",
            actual_country="JP",
            latency_yt=900,
            latency_ytm=950,
            available_services=["youtube", "youtube_music"],
            is_alive=True,
        )
        pm.nodes = [fast, slow]

        # ping_node_services strictly rejects delays > MAX_NODE_LATENCY_MS during sync admission
        monkeypatch.setattr(
            pm.runner.clash_client,
            "ping_services",
            lambda tag, timeout_ms=MAX_NODE_LATENCY_MS: {"youtube": 220, "youtube_music": 230}
            if tag == "NL-Fast"
            else {"youtube": MAX_NODE_LATENCY_MS + 120, "youtube_music": 250},
        )
        pm.ping_node_services("NL-Fast")
        pm.ping_node_services("JP-Slow")
        assert fast.is_alive is True
        assert slow.is_alive is False

        # load() drops legacy entries above HEALTH_PROBE_MAX_LATENCY_MS while keeping hysteresis-band nodes
        isolated_registry.set_compressed_json(
            "Proxy",
            "NodesCache",
            [
                {"t": "NL-Fast", "y": "vless", "s": "185.20.10.1", "p": 443, "c": "NL", "ly": 210, "lm": 240},
                {"t": "DE-Jitter", "y": "vless", "s": "185.20.10.2", "p": 443, "c": "DE", "ly": 650, "lm": 620},
                {
                    "t": "JP-Slow",
                    "y": "shadowsocks",
                    "s": "8.216.9.151",
                    "p": 443,
                    "c": "JP",
                    "ly": HEALTH_PROBE_MAX_LATENCY_MS + 200,
                    "lm": HEALTH_PROBE_MAX_LATENCY_MS + 250,
                },
            ],
        )
        pm_reloaded = ProxyManager(store=isolated_registry, auto_start=False)
        assert [n.tag for n in pm_reloaded.nodes] == ["NL-Fast", "DE-Jitter"]

    def test_background_health_probe_switches_evicts_and_protects_offline(self, isolated_registry: RegistryStore, monkeypatch):
        from network.proxy_manager import (
            MAX_NODE_LATENCY_MS,
            HEALTH_PROBE_MAX_LATENCY_MS,
            HEALTH_EVICT_FAIL_STREAK,
            HEALTH_OFFLINE_STREAK,
        )
        from daemon.proxy_supervisor import ProxySupervisor

        pm = ProxyManager(store=isolated_registry, auto_start=False)
        n1 = ProxyNode(
            tag="CH-Degraded", type="shadowsocks", server="208.69.78.1", server_port=443,
            country="CH", actual_country="CH", latency_yt=260, latency_ytm=270,
            available_services=["youtube", "youtube_music"], is_alive=True,
        )
        n2 = ProxyNode(
            tag="NL-Good", type="vless", server="109.201.152.181", server_port=443,
            country="NL", actual_country="NL", latency_yt=200, latency_ytm=220,
            available_services=["youtube", "youtube_music"], is_alive=True,
        )
        n3 = ProxyNode(
            tag="DE-Good", type="vless", server="152.53.182.222", server_port=8443,
            country="DE", actual_country="DE", latency_yt=230, latency_ytm=240,
            available_services=["youtube", "youtube_music"], is_alive=True,
        )
        pm.nodes = [n1, n2, n3]
        pm.current_node_tag = "CH-Degraded"
        pm.save()

        # Mock sing-box running + Clash API selector/pings without spawning real _libbox
        monkeypatch.setattr(type(pm.runner), "is_running", property(lambda self: True))
        monkeypatch.setattr(pm.runner.clash_client, "select_proxy", lambda tag, selector="GLOBAL": True)

        ping_map = {
            "CH-Degraded": {"youtube": HEALTH_PROBE_MAX_LATENCY_MS + 300, "youtube_music": HEALTH_PROBE_MAX_LATENCY_MS + 350},
            "NL-Good": {"youtube": 195, "youtube_music": 205},
            "DE-Good": {"youtube": 215, "youtube_music": 225},
        }
        monkeypatch.setattr(
            pm.runner.clash_client,
            "ping_services",
            lambda tag, timeout_ms=HEALTH_PROBE_MAX_LATENCY_MS: ping_map[tag],
        )

        # 1st probe on active degraded node -> quarantined + immediately switches to NL-Good, NOT wiped from Registry
        r1 = pm.probe_node_health("CH-Degraded")
        assert r1["checked"] is True and r1["healthy"] is False
        assert r1["evicted"] is False
        assert r1["switched_to"] == "NL-Good"
        assert pm.current_node_tag == "NL-Good"
        assert n1.pool_status == "quarantine"
        pm.flush_health_changes(force=True)
        reloaded_mid = ProxyManager(store=isolated_registry, auto_start=False)
        assert "CH-Degraded" in [n.tag for n in reloaded_mid.nodes]

        # Intermediate consecutive failures do not evict prematurely
        for _ in range(HEALTH_EVICT_FAIL_STREAK - 2):
            rm = pm.probe_node_health("CH-Degraded")
            assert rm["evicted"] is False

        # Final consecutive fail -> evicted from pool & persisted to Registry
        r_evict = pm.probe_node_health("CH-Degraded")
        assert r_evict["evicted"] is True
        assert [n.tag for n in pm.nodes] == ["NL-Good", "DE-Good"]
        reloaded = ProxyManager(store=isolated_registry, auto_start=False)
        assert [n.tag for n in reloaded.nodes] == ["NL-Good", "DE-Good"]

        # Hysteresis: active node spiking into (MAX_NODE_LATENCY_MS, HEALTH_PROBE_MAX_LATENCY_MS]
        # smoothly switches to a faster node without quarantining or evicting it
        ping_map["NL-Good"] = {"youtube": MAX_NODE_LATENCY_MS + 180, "youtube_music": MAX_NODE_LATENCY_MS + 150}
        r_hyst = pm.probe_node_health("NL-Good")
        assert r_hyst["healthy"] is True
        assert r_hyst["evicted"] is False
        assert r_hyst["switched_to"] == "DE-Good"
        assert n2.pool_status == "available"
        assert len(pm.nodes) == 2

        # Restore NL-Good fast latency and verify ProxySupervisor anti-double-hit & healthy probing
        ping_map["NL-Good"] = {"youtube": 195, "youtube_music": 205}
        sup = ProxySupervisor(proxy_manager=pm, probe_interval=1.5)
        sup_res = sup.probe_once()
        assert sup_res is not None and sup_res["healthy"] is True
        assert sup_res["tag"] == "DE-Good"  # first probe prioritizes active node
        sup_res2 = sup.probe_once()
        assert sup_res2 is not None and sup_res2["tag"] != sup_res["tag"]  # never double-hits same node back-to-back

        # Offline outage protection: repeated total timeouts across distinct nodes must NOT wipe pool
        for idx in range(4):
            extra_node = ProxyNode(
                tag=f"FR-Extra-{idx}", type="vless", server=f"185.20.20.{idx + 1}", server_port=443,
                country="FR", actual_country="FR", latency_yt=200 + idx, latency_ytm=210 + idx,
                available_services=["youtube", "youtube_music"], is_alive=True,
            )
            pm.nodes.append(extra_node)
            ping_map[extra_node.tag] = {"youtube": None, "youtube_music": None}
        ping_map["NL-Good"] = {"youtube": None, "youtube_music": None}
        ping_map["DE-Good"] = {"youtube": None, "youtube_music": None}

        offline_hits = 0
        for _ in range(HEALTH_OFFLINE_STREAK + 3):
            res_off = sup.probe_once()
            if res_off and res_off.get("offline_suspected"):
                offline_hits += 1
        assert offline_hits >= 1
        assert len(pm.nodes) == 6
        assert pm._consecutive_global_fails >= HEALTH_OFFLINE_STREAK

        # Last-node preservation: single remaining node is never evicted even on repeated failures
        pm.nodes = [n2]
        pm.current_node_tag = n2.tag
        pm._consecutive_global_fails = 0
        pm._node_fail_streaks.clear()
        ping_map["NL-Good"] = {"youtube": 250, "youtube_music": None}
        for _ in range(HEALTH_EVICT_FAIL_STREAK + 2):
            rl = pm.probe_node_health("NL-Good")
            assert rl["evicted"] is False
        assert len(pm.nodes) == 1

    def test_sync_keeps_cloudflare_egress_node_and_drops_host_country(self, isolated_registry: RegistryStore, monkeypatch):
        from network import proxy_manager as pm_mod

        pm = ProxyManager(store=isolated_registry, auto_start=False)
        raw_nodes = [
            ProxyNode(tag="WARP-NL", type="vless", server="104.21.10.5", server_port=443, country="NL"),
            ProxyNode(tag="Host-RU", type="socks5", server="185.20.10.9", server_port=1080, country="RU"),
        ]
        monkeypatch.setattr(pm_mod, "parse_nodes_universal", lambda *a, **kw: list(raw_nodes))
        monkeypatch.setattr(pm, "restart", lambda worker_count=0: True)
        monkeypatch.setattr(pm, "stop", lambda: None)
        monkeypatch.setattr(pm, "get_host_country", lambda force_refresh=False: "RU")
        monkeypatch.setattr(pm.runner.clash_client, "ping_services", lambda tag, timeout_ms=1500: {"youtube": 140, "youtube_music": 150})

        selected_by_worker = {}

        def fake_select(tag, selector="GLOBAL"):
            selected_by_worker[selector] = tag
            return True

        monkeypatch.setattr(pm.runner.clash_client, "select_proxy", fake_select)
        monkeypatch.setattr(
            pm_mod,
            "check_outbound_country",
            lambda proxy_url=None, timeout=4.0: ("NL", "104.28.1.5")
            if selected_by_worker.get(f"WORKER_{int(proxy_url.rsplit(':', 1)[1]) - (pm.listen_port + DEFAULT_WORKER_PORT_OFFSET)}") == "WARP-NL"
            else ("RU", "185.20.10.9"),
        )

        res = pm.sync_nodes(source_type="custom", custom_text="vless://x@104.21.10.5:443")
        assert res["success"] is True
        assert [n.tag for n in pm.nodes] == ["WARP-NL"]
        assert pm.nodes[0].actual_country == "NL"

    def test_nested_hiddify_profile_base64_mixed_formats_and_cycles(self, monkeypatch):
        import io
        import base64
        import urllib.request
        from network.subscription import fetch_subscription_text, parse_nodes_universal

        b64_sub1 = base64.b64encode(
            "\n".join([
                "ss://YWVzLTI1Ni1nY206cGFzc3dvcmQx%3D@185.20.10.1:443#DE-SS",
                "vless://11111111-1111-1111-1111-111111111111@185.20.10.2:443?security=tls&sni=example.com#NL-VLESS",
            ]).encode("utf-8")
        ).decode("ascii")
        b64_sub1_with_headers = f"#profile-title: Sub1\n#profile-update-interval: 12\n\n{b64_sub1}\n"

        clash_sub2 = "\n".join([
            "proxies:",
            "  - {name: FR-Clash, type: trojan, server: 185.20.10.3, port: 443, password: secret, sni: fr.example.com}",
        ])

        vmess_payload = base64.b64encode(
            json.dumps({
                "v": "2",
                "ps": "%F0%9F%87%A6%F0%9F%87%B9AT-VMess",
                "add": "185.20.10.4",
                "port": "443",
                "id": "22222222-2222-2222-2222-222222222222",
                "aid": "0",
                "net": "tcp",
                "tls": "tls",
            }).encode("utf-8")
        ).decode("ascii")

        root_meta = "\n".join([
            "#profile-title: Mahsa",
            "#support-url: https://example.test/should-not-be-fetched",
            "",
            "https://example.test/sub1.txt",
            "https://example.test/sub2.yaml",
            "https://example.test/dead.txt",
            "https://example.test/root#CycleBack",
            f"vmess://{vmess_payload}",
        ])

        pages = {
            "https://example.test/root": root_meta.encode("utf-8"),
            "https://example.test/sub1.txt": b64_sub1_with_headers.encode("utf-8"),
            "https://example.test/sub2.yaml": clash_sub2.encode("utf-8"),
        }
        fetched_urls = []

        class _Resp:
            def __init__(self, body: bytes):
                self._bio = io.BytesIO(body)
            def read(self) -> bytes:
                return self._bio.read()
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=12.0):
            u = req.full_url if hasattr(req, "full_url") else str(req)
            fetched_urls.append(u)
            if u not in pages:
                raise OSError(f"404 {u}")
            return _Resp(pages[u])

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        combined = fetch_subscription_text("https://example.test/root#Mahsa")
        nodes = parse_nodes_universal(combined, lookup_geoip=False)

        assert "https://example.test/should-not-be-fetched" not in fetched_urls
        assert fetched_urls.count("https://example.test/root") == 1
        by_server = {n.server: n for n in nodes}
        assert set(by_server.keys()) == {"185.20.10.1", "185.20.10.2", "185.20.10.3", "185.20.10.4"}
        assert by_server["185.20.10.1"].type == "shadowsocks"
        assert by_server["185.20.10.2"].type == "vless"
        assert by_server["185.20.10.3"].type == "trojan"
        assert by_server["185.20.10.4"].type == "vmess"
        assert by_server["185.20.10.4"].country == "AT"

    def test_singbox_outbound_skips_unsupported_ss_method_and_normalizes_vmess_security(self):
        from network.singbox_config import build_node_outbound

        bad_ss = ProxyNode(
            tag="SS-Bad",
            type="shadowsocks",
            server="185.20.10.1",
            server_port=443,
            password="pw",
            extra={"method": "chacha20-poly1305"},
        )
        assert build_node_outbound(bad_ss) is None

        good_ss = ProxyNode(
            tag="SS-Good",
            type="shadowsocks",
            server="185.20.10.2",
            server_port=443,
            password="pw",
            extra={"method": "ChaCha20-IETF-Poly1305"},
        )
        ob_ss = build_node_outbound(good_ss)
        assert ob_ss is not None and ob_ss["method"] == "chacha20-ietf-poly1305"

        vmess_cap_none = ProxyNode(
            tag="VMess-CapNone",
            type="vmess",
            server="185.20.10.3",
            server_port=443,
            extra={"uuid": "11111111-1111-1111-1111-111111111111", "security": "None"},
        )
        ob_vm = build_node_outbound(vmess_cap_none)
        assert ob_vm is not None and ob_vm["security"] == "none"

    def test_node_filters_persistence_validation_and_deep_probes(self, isolated_registry: RegistryStore, monkeypatch):
        import io
        import urllib.error
        import urllib.request
        from network import proxy_manager as pm_mod

        pm = ProxyManager(store=isolated_registry, auto_start=False)
        assert pm.get_node_filters()["check_yt_ping"] is True
        assert pm.get_node_filters()["check_ytm_next"] is False
        assert pm.get_node_filters()["check_ytm_song"] is False
        assert pm.get_node_filters()["max_latency_ms"] == 1500

        # Cannot disable both base ping checks at once
        ok, err, cur = pm.update_node_filters({"check_yt_ping": False, "check_ytm_ping": False})
        assert ok is False
        assert err
        assert cur["check_yt_ping"] is True

        # Enable YTM 403 filters & custom latency and verify Registry persistence
        ok, err, updated = pm.update_node_filters({
            "check_ytm_next": True,
            "check_ytm_song": True,
            "check_ytm_videoplayback": True,
            "check_ytm_region": True,
            "check_ytm_browse": True,
            "max_latency_ms": 2000,
        })
        assert ok is True, err
        assert updated["check_ytm_next"] is True
        assert updated["check_ytm_song"] is True
        assert updated["max_latency_ms"] == 2000

        pm_reloaded = ProxyManager(store=isolated_registry, auto_start=False)
        assert pm_reloaded.get_node_filters() == updated

        # Mock HTTP responses to verify all 5 deep probes (OK vs 403 / geo-block / bot-check)
        from network import proxy_probe as probe_mod

        class _FakeResp:
            def __init__(self, body: bytes, status: int = 200, url: str = ""):
                self.content = body
                self.text = body.decode("utf-8", errors="ignore")
                self.status_code = status
                self.url = url

            def json(self):
                return json.loads(self.text)

            def iter_content(self, chunk_size: int = 16384):
                yield self.content

            def close(self):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        mode = {"value": "ok"}

        class _FakeSession:
            def _handle(self, url: str):
                m = mode["value"]
                if "youtubei/v1/next" in url:
                    if m == "403":
                        return _FakeResp(b"", status=403, url=url)
                    return _FakeResp(json.dumps({"contents": {"singleColumnMusicWatchNextResultsRenderer": {}}}).encode("utf-8"), url=url)
                if "genius.com/api/search/song" in url:
                    if m == "403":
                        return _FakeResp(b"", status=403, url=url)
                    if m == "waf":
                        return _FakeResp(b"<html><body>Just a moment...</body></html>", url=url)
                    return _FakeResp(json.dumps({"meta": {"status": 200}, "response": {"sections": []}}).encode("utf-8"), url=url)
                if "youtubei/v1/browse" in url:
                    if m == "403":
                        return _FakeResp(b"", status=403, url=url)
                    return _FakeResp(json.dumps({"contents": {"singleColumnBrowseResultsRenderer": {}}}).encode("utf-8"), url=url)
                if "music.youtube.com/" in url and "youtubei" not in url:
                    if m == "geo":
                        return _FakeResp(b"<html><body>YouTube Music is not available in your area</body></html>", url=url)
                    return _FakeResp(("<html><script>ytcfg.set({});</script>" + ("x" * 5000) + "</html>").encode("utf-8"), url=url)
                if "youtubei/v1/visitor_id" in url:
                    return _FakeResp(json.dumps({"responseContext": {"visitorData": "Cgt0ZXN0"}}).encode("utf-8"), url=url)
                if "youtubei/v1/player" in url:
                    if m == "bot":
                        return _FakeResp(json.dumps({"playabilityStatus": {"status": "LOGIN_REQUIRED"}}).encode("utf-8"), url=url)
                    return _FakeResp(json.dumps({
                        "playabilityStatus": {"status": "OK"},
                        "streamingData": {
                            "adaptiveFormats": [
                                {"mimeType": "audio/webm; codecs=opus", "url": "https://rr1---sn.googlevideo.com/videoplayback?itag=251"}
                            ]
                        },
                    }).encode("utf-8"), url=url)
                if "googlevideo.com/videoplayback" in url:
                    if m == "403":
                        return _FakeResp(b"", status=403, url=url)
                    return _FakeResp(b"\x1a\x45\xdf\xa3" * 256, status=206, url=url)
                raise OSError(f"unexpected url: {url}")

            def get(self, url, **kw):
                return self._handle(url)

            def post(self, url, **kw):
                return self._handle(url)

            def close(self):
                pass

        monkeypatch.setattr(probe_mod, "create_probe_session", lambda *a, **kw: _FakeSession())

        # All OK
        mode["value"] = "ok"
        all_ok, details = pm_mod.run_node_deep_filters("http://127.0.0.1:12221", updated, stop_on_fail=False)
        assert all_ok is True
        assert all(details[k]["ok"] for k in pm_mod.DEEP_FILTER_KEYS)

        # 403 on next, song, browse, videoplayback
        mode["value"] = "403"
        r_next = pm_mod.probe_ytm_next("http://127.0.0.1:12221")
        assert r_next["ok"] is False and r_next["status"] == 403
        r_song = pm_mod.probe_ytm_song("http://127.0.0.1:12221")
        assert r_song["ok"] is False and r_song["status"] == 403
        r_pb = pm_mod.probe_ytm_videoplayback("http://127.0.0.1:12221")
        assert r_pb["ok"] is False and r_pb["status"] == 403
        r_br = pm_mod.probe_ytm_browse("http://127.0.0.1:12221")
        assert r_br["ok"] is False and r_br["status"] == 403

        # Cloudflare WAF HTML on Genius song
        mode["value"] = "waf"
        assert pm_mod.probe_ytm_song("http://127.0.0.1:12221")["ok"] is False

        # Geo-unavailable stub on music.youtube.com
        mode["value"] = "geo"
        assert pm_mod.probe_ytm_region("http://127.0.0.1:12221")["ok"] is False

        # Bot-check LOGIN_REQUIRED on player
        mode["value"] = "bot"
        r_bot = pm_mod.probe_ytm_videoplayback("http://127.0.0.1:12221")
        assert r_bot["ok"] is False and "LOGIN_REQUIRED" in r_bot["reason"]

    def test_sync_drops_nodes_failing_ytm_403_filters(self, isolated_registry: RegistryStore, monkeypatch):
        from network import proxy_manager as pm_mod

        pm = ProxyManager(store=isolated_registry, auto_start=False)
        ok, err, _ = pm.update_node_filters({
            "check_ytm_next": True,
            "check_ytm_song": True,
            "check_ytm_videoplayback": True,
        })
        assert ok is True, err

        raw_nodes = [
            ProxyNode(tag="NL-Clean", type="vless", server="185.20.10.1", server_port=443, country="NL"),
            ProxyNode(tag="DE-403", type="vless", server="185.20.10.2", server_port=443, country="DE"),
        ]
        monkeypatch.setattr(pm_mod, "parse_nodes_universal", lambda *a, **kw: list(raw_nodes))
        monkeypatch.setattr(pm, "restart", lambda worker_count=0: True)
        monkeypatch.setattr(pm, "stop", lambda: None)
        monkeypatch.setattr(pm, "get_host_country", lambda force_refresh=False: "RU")
        monkeypatch.setattr(pm.runner.clash_client, "ping_services", lambda tag, timeout_ms=1500: {"youtube": 120, "youtube_music": 130})

        selected_by_worker = {}

        def fake_select(tag, selector="GLOBAL"):
            selected_by_worker[selector] = tag
            return True

        monkeypatch.setattr(pm.runner.clash_client, "select_proxy", fake_select)

        def _worker_tag(proxy_url: str) -> str:
            port = int(proxy_url.rsplit(":", 1)[1])
            wid = port - (pm.listen_port + DEFAULT_WORKER_PORT_OFFSET)
            return selected_by_worker.get(f"WORKER_{wid}", "")

        monkeypatch.setattr(
            pm_mod,
            "check_outbound_country",
            lambda proxy_url=None, timeout=4.0: ("NL", "185.20.10.1") if _worker_tag(proxy_url) == "NL-Clean" else ("DE", "185.20.10.2"),
        )
        monkeypatch.setattr(
            pm_mod,
            "run_node_deep_filters",
            lambda proxy_url, filters, stop_on_fail=True, timeout=5.0: (
                (True, {}) if _worker_tag(proxy_url) == "NL-Clean" else (False, {"check_ytm_next": {"ok": False, "status": 403}})
            ),
        )

        res = pm.sync_nodes(source_type="custom", custom_text="vless://x@185.20.10.1:443")
        assert res["success"] is True
        assert res["working"] == 1
        assert res["filtered_out"] == 1
        assert [n.tag for n in pm.nodes] == ["NL-Clean"]


class TestProxySystemV3Upgrades:
    def test_clash_yaml_inline_nested_dicts_and_protocols(self):
        from network.subscription import parse_nodes_universal, deduplicate_nodes
        from network.singbox_config import build_node_outbound

        yaml_text = """
proxies:
  - {name: "NL-Reality", type: vless, server: 185.10.20.1, port: 443, uuid: "11111111-1111-1111-1111-111111111111", tls: true, servername: "www.google.com", reality-opts: {public-key: "PUBKEY123", short-id: "abcd"}, alpn: [h2, http/1.1]}
  - {name: "DE-WS", type: vmess, server: 185.10.20.2, port: 443, uuid: "22222222-2222-2222-2222-222222222222", tls: true, network: ws, ws-opts: {path: "/stream", headers: {Host: "cdn.example.de"}}, skip-cert-verify: true}
  - {name: "FR-gRPC", type: trojan, server: 185.10.20.3, port: 443, password: "secret", network: grpc, grpc-opts: {grpc-service-name: "gun"}}
"""
        nodes = parse_nodes_universal(yaml_text, lookup_geoip=False)
        assert len(nodes) == 3

        nl = next(n for n in nodes if n.tag == "NL-Reality")
        assert nl.extra.get("public_key") == "PUBKEY123"
        assert nl.extra.get("short_id") == "abcd"
        assert nl.extra.get("alpn") == ["h2", "http/1.1"]

        de = next(n for n in nodes if n.tag == "DE-WS")
        assert de.extra.get("type") == "ws"
        assert de.extra.get("path") == "/stream"
        assert de.extra.get("host") == "cdn.example.de"
        assert de.extra.get("insecure") is True
        de_ob = build_node_outbound(de)
        assert de_ob is not None
        assert de_ob["transport"]["headers"]["Host"] == "cdn.example.de"
        assert de_ob["tls"]["insecure"] is True

        fr = next(n for n in nodes if n.tag == "FR-gRPC")
        assert fr.extra.get("type") == "grpc"
        assert fr.extra.get("service_name") == "gun"
        fr_ob = build_node_outbound(fr)
        assert fr_ob is not None and fr_ob["transport"]["type"] == "grpc"

        # TUIC URI & VLESS allowInsecure/alpn + deduplication
        uris = (
            "vless://11111111-1111-1111-1111-111111111111@185.10.20.1:443?security=tls&allowInsecure=1&alpn=h2,http/1.1#NL-Copy\n"
            "tuic://33333333-3333-3333-3333-333333333333:pass123@185.10.20.4:443?sni=tuic.ex&congestion_control=bbr&alpn=h3#TUIC-1\n"
        )
        uri_nodes = parse_nodes_universal(uris, lookup_geoip=False)
        assert len(uri_nodes) == 2
        vless_u = next(n for n in uri_nodes if n.type == "vless")
        assert vless_u.extra.get("insecure") is True
        vless_u_ob = build_node_outbound(vless_u)
        assert vless_u_ob is not None and vless_u_ob["tls"]["alpn"] == ["h2", "http/1.1"]

        tuic_u = next(n for n in uri_nodes if n.type == "tuic")
        tuic_ob = build_node_outbound(tuic_u)
        assert tuic_ob is not None and tuic_ob["type"] == "tuic" and tuic_ob["congestion_control"] == "bbr"

        # Unknown protocol returns None (never fake socks)
        bad = ProxyNode(tag="Bad", type="unknown_proto", server="1.2.3.4", server_port=443)
        assert build_node_outbound(bad) is None

        # Hardened outbound validation against real-world malformed public-subscription fields
        # 1. fp=unsafe -> normalized to chrome (never crashes _libbox with unknown uTLS fingerprint)
        vless_unsafe_fp = ProxyNode(
            tag="VL-UnsafeFP",
            type="vless",
            server="185.10.20.9",
            server_port=443,
            extra={"uuid": "11111111-1111-1111-1111-111111111111", "security": "tls", "fp": "unsafe"},
        )
        ob_fp = build_node_outbound(vless_unsafe_fp)
        assert ob_fp is not None and ob_fp["tls"]["utls"]["fingerprint"] == "chrome"

        # 2. flow=xtls-rprx-vision-udp443 -> normalized to xtls-rprx-vision; legacy xtls-rprx-direct -> dropped
        vless_udp443 = ProxyNode(
            tag="VL-VisionUDP",
            type="vless",
            server="185.10.20.10",
            server_port=443,
            extra={"uuid": "11111111-1111-1111-1111-111111111111", "security": "tls", "flow": "xtls-rprx-vision-udp443"},
        )
        ob_vis = build_node_outbound(vless_udp443)
        assert ob_vis is not None and ob_vis["flow"] == "xtls-rprx-vision"

        vless_legacy_flow = ProxyNode(
            tag="VL-DirectFlow",
            type="vless",
            server="185.10.20.11",
            server_port=443,
            extra={"uuid": "11111111-1111-1111-1111-111111111111", "security": "tls", "flow": "xtls-rprx-direct"},
        )
        assert build_node_outbound(vless_legacy_flow) is None

        # 3. Invalid Reality public_key, invalid SS-2022 key length, invalid TUIC UUID -> dropped cleanly
        vless_bad_pbk = ProxyNode(
            tag="VL-BadPBK",
            type="vless",
            server="185.10.20.12",
            server_port=443,
            extra={"uuid": "11111111-1111-1111-1111-111111111111", "security": "reality", "public_key": "short_invalid"},
        )
        assert build_node_outbound(vless_bad_pbk) is None

        ss_bad_2022 = ProxyNode(
            tag="SS-Bad2022",
            type="shadowsocks",
            server="185.10.20.13",
            server_port=443,
            password="not-a-valid-base64-key",
            extra={"method": "2022-blake3-aes-256-gcm"},
        )
        assert build_node_outbound(ss_bad_2022) is None

        tuic_bad_uuid = ProxyNode(
            tag="TUIC-BadUUID",
            type="tuic",
            server="185.10.20.14",
            server_port=443,
            username="not-a-uuid",
            password="pw",
        )
        assert build_node_outbound(tuic_bad_uuid) is None

        # 4. SingboxRunner._prune_failed_outbound removes a single bad outbound & repairs selector default
        from network.singbox_runner import SingboxRunner

        sample_cfg = {
            "outbounds": [
                {"type": "selector", "tag": "GLOBAL", "outbounds": ["BadNode", "GoodNode"], "default": "BadNode"},
                {"type": "vless", "tag": "BadNode"},
                {"type": "vless", "tag": "GoodNode"},
                {"type": "direct", "tag": "direct"},
            ]
        }
        pruned = SingboxRunner._prune_failed_outbound(sample_cfg, "initialize outbound[1]: unsupported flow: xyz")
        assert pruned == "BadNode"
        assert [o["tag"] for o in sample_cfg["outbounds"]] == ["GLOBAL", "GoodNode", "direct"]
        assert sample_cfg["outbounds"][0]["outbounds"] == ["GoodNode"]
        assert sample_cfg["outbounds"][0]["default"] == "GoodNode"

        # Deduplication collapses NL-Reality + NL-Copy (same type/host/port/uuid)
        deduped = deduplicate_nodes(nodes + uri_nodes)
        assert len(deduped) == 4

    def test_multi_profile_crud_persistence_and_roles(self, isolated_registry: RegistryStore):
        pm = ProxyManager(store=isolated_registry, auto_start=False)
        assert len(pm.list_profiles()) == 1
        assert pm.active_profile_id == "default"
        assert pm.shared_profile_id is None

        ok, err, p_ytm = pm.create_profile(
            name="YTM Clean",
            source_type="url",
            subscription_url="https://example.com/ytm-sub",
            preset="ytm403",
            auto_refresh=True,
            refresh_interval_min=30,
        )
        assert ok is True and p_ytm is not None, err
        assert p_ytm.filters["check_ytm_next"] is True
        assert p_ytm.filters["check_ytm_song"] is False
        assert p_ytm.filters["check_ytm_videoplayback"] is True
        assert p_ytm.filters["check_ytm_region"] is True

        # Seed distinct nodes in each profile
        pm.get_profile("default").nodes = [
            ProxyNode(tag="DE-Speed", type="socks5", server="185.20.1.1", server_port=1080, country="DE", actual_country="DE", latency_yt=80, latency_ytm=90, speed_kbps=18000, available_services=["youtube", "youtube_music"], is_alive=True)
        ]
        pm.get_profile(p_ytm.id).nodes = [
            ProxyNode(tag="NL-YTM", type="socks5", server="185.20.2.1", server_port=1080, country="NL", actual_country="NL", latency_yt=110, latency_ytm=95, ytm_verified=True, available_services=["youtube", "youtube_music"], is_alive=True)
        ]
        pm.save()

        # Bind dedicated profile to port 10808
        ok_sh, err_sh = pm.set_shared_profile(p_ytm.id)
        assert ok_sh is True, err_sh
        assert pm.shared_profile_id == p_ytm.id
        assert pm.get_shared_profile().id == p_ytm.id
        assert pm.get_active_profile().id == "default"

        # Duplicate profile preserves nodes & filters
        ok_dup, err_dup, p_copy = pm.duplicate_profile(p_ytm.id, new_name="YTM Backup")
        assert ok_dup is True and p_copy is not None, err_dup
        assert len(p_copy.nodes) == 1 and p_copy.nodes[0].tag == "NL-YTM"

        # Reload from Registry in fresh ProxyManager
        pm2 = ProxyManager(store=isolated_registry, auto_start=False)
        assert len(pm2.profiles) == 3
        assert pm2.active_profile_id == "default"
        assert pm2.shared_profile_id == p_ytm.id
        assert pm2.get_profile(p_ytm.id).refresh_interval_min == 30
        assert pm2.get_profile(p_ytm.id).nodes[0].ytm_verified is True
        assert pm2.get_profile("default").nodes[0].speed_kbps == 18000

        # Deleting shared profile resets shared_profile_id cleanly to None (follows active)
        ok_del, err_del = pm2.delete_profile(p_ytm.id)
        assert ok_del is True, err_del
        assert pm2.shared_profile_id is None
        assert pm2.delete_profile(p_copy.id)[0] is True
        # Cannot delete last remaining profile
        ok_last, _ = pm2.delete_profile("default")
        assert ok_last is False

    def test_dual_lane_independent_selectors_live_libbox(self, isolated_registry: RegistryStore):
        from network.singbox_runner import alloc_free_ports

        listen_p, api_p, shared_p = alloc_free_ports(3)
        pm = ProxyManager(store=isolated_registry, listen_port=listen_p, api_port=api_p, auto_start=False)

        # Create second profile dedicated to port 10808
        ok, err, ytm_prof = pm.create_profile(name="YTM 10808", preset="ytm403")
        assert ok is True and ytm_prof is not None, err

        pm.get_profile("default").nodes = [
            ProxyNode(tag="DL-Node-1", type="socks5", server="185.20.10.1", server_port=1080, country="DE", actual_country="DE", latency_yt=60, latency_ytm=70, speed_kbps=25000, available_services=["youtube", "youtube_music"], is_alive=True),
            ProxyNode(tag="DL-Node-2", type="socks5", server="185.20.10.2", server_port=1080, country="NL", actual_country="NL", latency_yt=90, latency_ytm=95, speed_kbps=15000, available_services=["youtube", "youtube_music"], is_alive=True),
        ]
        pm.get_profile("default").current_node_tag = "DL-Node-1"

        pm.get_profile(ytm_prof.id).nodes = [
            ProxyNode(tag="SH-Node-1", type="socks5", server="185.20.20.1", server_port=1080, country="FI", actual_country="FI", latency_yt=80, latency_ytm=75, ytm_verified=True, available_services=["youtube", "youtube_music"], is_alive=True),
            ProxyNode(tag="SH-Node-2", type="socks5", server="185.20.20.2", server_port=1080, country="SE", actual_country="SE", latency_yt=85, latency_ytm=80, ytm_verified=True, available_services=["youtube", "youtube_music"], is_alive=True),
        ]
        pm.get_profile(ytm_prof.id).shared_node_tag = "SH-Node-1"
        pm.shared_port = shared_p
        pm.shared_port_enabled = True
        pm.shared_profile_id = ytm_prof.id
        pm.save()

        try:
            assert pm.start(worker_count=0) is True
            assert is_port_in_use(listen_p) is True
            assert is_port_in_use(shared_p) is True

            clash = pm.runner.clash_client
            gl_before = clash.get_current_proxy("GLOBAL")
            sh_before = clash.get_current_proxy("SHARED")
            assert gl_before and "DL-Node-1" in gl_before
            assert sh_before and "SH-Node-1" in sh_before

            # Rotating DOWNLOAD lane MUST NOT affect SHARED (10808) selector!
            new_dl_c = pm.rotate_next(lane="download")
            assert new_dl_c == "NL"
            assert "DL-Node-2" in (clash.get_current_proxy("GLOBAL") or "")
            assert clash.get_current_proxy("SHARED") == sh_before

            # Rotating SHARED (10808) lane MUST NOT affect GLOBAL (download) selector!
            new_sh_c = pm.rotate_next(lane="shared")
            assert new_sh_c == "SE"
            assert "SH-Node-2" in (clash.get_current_proxy("SHARED") or "")
            assert "DL-Node-2" in (clash.get_current_proxy("GLOBAL") or "")
        finally:
            pm.stop()

    def test_rotate_lane_never_loops_speed_scoring_and_feedback(self, isolated_registry: RegistryStore):
        pm = ProxyManager(store=isolated_registry, auto_start=False)
        pm.enabled = False
        n_fast_cdn = ProxyNode(tag="DE-FastCDN", type="vless", server="1.1.1.1", server_port=443, country="DE", actual_country="DE", latency_yt=180, latency_ytm=190, speed_kbps=22000, available_services=["youtube", "youtube_music"], is_alive=True)
        n_low_ping_slow = ProxyNode(tag="NL-LowPingSlow", type="vless", server="1.1.1.2", server_port=443, country="NL", actual_country="NL", latency_yt=45, latency_ytm=50, speed_kbps=350, ytm_verified=True, available_services=["youtube", "youtube_music"], is_alive=True)
        n_mid = ProxyNode(tag="FI-Mid", type="vless", server="1.1.1.3", server_port=443, country="FI", actual_country="FI", latency_yt=110, latency_ytm=120, speed_kbps=8000, available_services=["youtube", "youtube_music"], is_alive=True)

        assert n_fast_cdn.download_score() > n_low_ping_slow.download_score()
        assert n_low_ping_slow.ytm_score() > n_fast_cdn.ytm_score()

        pm.nodes = [n_low_ping_slow, n_fast_cdn, n_mid]
        pm.current_node_tag = "DE-FastCDN"

        # Rotation with exclude_tags visits every other node without looping back prematurely
        visited = {"DE-FastCDN"}
        tag1, c1 = pm.rotate_same_location_or_next(exclude_tags=visited)
        assert tag1 == "FI-Mid" and c1 == "FI"
        visited.add(tag1)
        tag2, c2 = pm.rotate_same_location_or_next(exclude_tags=visited)
        assert tag2 == "NL-LowPingSlow" and c2 == "NL"

        # Passive download telemetry EMA + quarantine on repeated 403
        pm.record_download_feedback("FI-Mid", speed_kbps=30000, ok=True)
        assert n_mid.speed_kbps > 18000
        pm.record_download_feedback("FI-Mid", ok=False, error_kind="403")
        assert n_mid.fail_count == 1
        pm.record_download_feedback("FI-Mid", ok=False, error_kind="403")
        assert n_mid.pool_status == "quarantine"

    def test_probe_cdn_speed_and_ytm_region_checks(self):
        from network import proxy_probe as probe_mod

        class _SpeedResp:
            def __init__(self, status: int = 206, data: bytes = b"x" * 262144, url: str = ""):
                self.status_code = status
                self.content = data
                self.text = data.decode("utf-8", errors="ignore")
                self.url = url

            def iter_content(self, chunk_size: int = 32768):
                for i in range(0, len(self.content), chunk_size):
                    yield self.content[i:i + chunk_size]

            def close(self):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        class _SpeedSess:
            def __init__(self, mode: str = "ok"):
                self.mode = mode
                self.last_headers = {}

            def get(self, url, headers=None, **kw):
                self.last_headers = dict(headers or {})
                if "googlevideo.com" in url:
                    if self.mode == "403":
                        return _SpeedResp(status=403, data=b"", url=url)
                    return _SpeedResp(status=206, data=b"\x00" * 131072, url=url)
                if "music.youtube.com" in url:
                    if self.mode == "coming_soon":
                        return _SpeedResp(status=200, data=b"<html>ok</html>", url="https://music.youtube.com/coming-soon/")
                    if self.mode == "sorry":
                        return _SpeedResp(status=200, data=b"<html>captcha</html>", url="https://www.google.com/sorry/index")
                    return _SpeedResp(status=200, data=("<html>ytcfg.set" + "a" * 5000 + "</html>").encode(), url=url)
                return _SpeedResp(status=200, data=b"{}", url=url)

            def close(self):
                pass

        sess_ok = _SpeedSess("ok")
        r_spd = probe_mod.probe_cdn_speed("http://127.0.0.1:12211", stream_url="https://rr1.googlevideo.com/videoplayback?itag=251", sample_bytes=131072, session=sess_ok)
        assert r_spd["ok"] is True and (r_spd["speed_kbps"] or 0) > 0

        r_spd_403 = probe_mod.probe_cdn_speed("http://127.0.0.1:12211", stream_url="https://rr1.googlevideo.com/videoplayback?itag=251", session=_SpeedSess("403"))
        assert r_spd_403["ok"] is False and r_spd_403["status"] == 403

        r_cs = probe_mod.probe_ytm_region("http://127.0.0.1:12211", session=_SpeedSess("coming_soon"))
        assert r_cs["ok"] is False and "недоступен" in r_cs["reason"].lower()

        r_sorry = probe_mod.probe_ytm_region("http://127.0.0.1:12211", session=_SpeedSess("sorry"))
        assert r_sorry["ok"] is False and ("captcha" in r_sorry["reason"].lower() or "sorry" in r_sorry["reason"].lower())

        r_reg_ok = probe_mod.probe_ytm_region("http://127.0.0.1:12211", session=sess_ok)
        assert r_reg_ok["ok"] is True
        assert "SOCS=" in sess_ok.last_headers.get("Cookie", "")

    def test_isolated_sync_worker_subprocess_and_zero_downtime_cancel(self, isolated_registry: RegistryStore):
        from network.sync_worker import IsolatedSyncProcess
        from network.singbox_runner import alloc_free_ports

        # Start a live _libbox on ephemeral ports to prove isolated worker never disturbs it
        listen_p, api_p, shared_p = alloc_free_ports(3)
        pm = ProxyManager(store=isolated_registry, listen_port=listen_p, api_port=api_p, auto_start=False)
        pm.nodes = [
            ProxyNode(tag="Live-Keep", type="socks5", server="185.20.10.99", server_port=1080, country="NL", actual_country="NL", latency_yt=80, latency_ytm=90, available_services=["youtube", "youtube_music"], is_alive=True)
        ]
        pm.shared_port = shared_p
        pm.shared_port_enabled = True
        pm.save()

        try:
            assert pm.start(worker_count=0) is True
            assert is_port_in_use(shared_p) is True

            # Run isolated --proxy-sync-worker on unreachable loopback port -> fast TCP reject, 0 live downtime
            stages = []
            proc = IsolatedSyncProcess()
            res = proc.run(
                nodes=[
                    ProxyNode(tag="Unreach-1", type="vless", server="127.0.0.1", server_port=1, country="XX", extra={"uuid": "11111111-1111-1111-1111-111111111111"}),
                ],
                filters={"check_yt_ping": True, "check_ytm_ping": True, "max_latency_ms": 800, "measure_speed": False},
                mode="manual",
                resolve_egress=False,
                progress_cb=lambda st, c, t, w: stages.append(st),
            )
            assert res["success"] is True
            assert res["nodes"] == []
            assert "tcp" in stages
            # Live _libbox and shared port MUST remain untouched!
            assert pm.is_running is True
            assert is_port_in_use(shared_p) is True
        finally:
            pm.stop()

    def test_supervisor_3tier_watchdog_wake_and_background_refresh(self, isolated_registry: RegistryStore, monkeypatch):
        from daemon.proxy_supervisor import ProxySupervisor

        pm = ProxyManager(store=isolated_registry, auto_start=False)
        pm.enabled = True
        pm.shared_port_enabled = True
        pm.nodes = [
            ProxyNode(tag="NL-1", type="vless", server="185.20.10.1", server_port=443, country="NL", actual_country="NL", latency_yt=80, latency_ytm=90, available_services=["youtube", "youtube_music"], is_alive=True)
        ]
        pm.current_node_tag = "NL-1"
        pm.shared_node_tag = "NL-1"
        pm.get_active_profile().last_synced_ts = int(time.time()) - 3600  # 60 min old (> 45 min interval)
        pm.get_active_profile().refresh_interval_min = 45

        probed_calls = []
        bg_sync_calls = []

        monkeypatch.setattr(pm, "ensure_running", lambda: True)
        monkeypatch.setattr(type(pm), "is_running", property(lambda self: True))
        monkeypatch.setattr(type(pm.runner), "active_shared_port", property(lambda self: 10808))
        monkeypatch.setattr(
            pm,
            "probe_node_health",
            lambda tag, max_latency_ms=2500, profile_id=None, check_deep_ytm=False: (
                probed_calls.append((tag, profile_id, check_deep_ytm))
                or {"tag": tag, "checked": True, "healthy": True, "switched_to": None, "shared_switched_to": None, "evicted": False}
            ),
        )
        monkeypatch.setattr(
            pm,
            "sync_nodes",
            lambda **kw: bg_sync_calls.append(kw) or {"success": True, "working": 1, "skipped": False},
        )

        # Even while downloads are active, Tier 1 watchdog MUST still protect 10808 and Tier 3 triggers deferred bg refresh!
        sup = ProxySupervisor(proxy_manager=pm, active_downloads_fn=lambda: 1)
        sup._last_shared_check_mono = 0.0
        sup._last_shared_deep_mono = 0.0
        sup._last_sync_check_time = 0.0
        sup._step()
        if sup._bg_sync_thread:
            sup._bg_sync_thread.join(timeout=2.0)

        assert any(tag == "NL-1" and deep is True for tag, _, deep in probed_calls)
        assert len(bg_sync_calls) == 1
        assert bg_sync_calls[0]["mode"] == "background"
        assert bg_sync_calls[0]["defer_live_reload"] is True

        # Sleep/Wake wall-clock jump invalidates host cache & forces immediate recheck
        sup._last_wall_minus_mono -= 120.0
        sup._last_shared_check_mono = time.monotonic()
        pm._host_checked_mono = time.monotonic()
        sup._step()
        assert pm._host_checked_mono == 0.0

    def test_ipv4_only_outbound_strategy_and_diverse_batching(self):
        from network.singbox_config import build_node_outbound
        from network.sync_worker import _select_diverse_candidates

        samples = [
            ProxyNode(tag="v1", type="vless", server="185.10.20.1", server_port=443, extra={"uuid": "11111111-1111-1111-1111-111111111111"}),
            ProxyNode(tag="t1", type="trojan", server="185.10.20.2", server_port=443, password="secret"),
            ProxyNode(tag="s1", type="shadowsocks", server="185.10.20.3", server_port=443, password="pw", extra={"method": "aes-128-gcm"}),
            ProxyNode(tag="h1", type="hysteria2", server="185.10.20.4", server_port=443, password="pw"),
            ProxyNode(tag="k1", type="socks5", server="185.10.20.5", server_port=1080),
        ]
        for node in samples:
            ob = build_node_outbound(node)
            assert ob is not None
            assert ob.get("domain_strategy") == "ipv4_only"

        # Diverse candidate selector must interleave countries/subnets instead of taking 10 from the same /16
        pool = [
            ProxyNode(tag=f"DE-{i}", type="vless", server=f"10.1.0.{i}", server_port=443, country="DE")
            for i in range(10)
        ] + [
            ProxyNode(tag=f"NL-{i}", type="vless", server=f"10.2.0.{i}", server_port=443, country="NL")
            for i in range(5)
        ] + [
            ProxyNode(tag=f"US-{i}", type="vless", server=f"10.3.0.{i}", server_port=443, country="US")
            for i in range(5)
        ]
        picked = _select_diverse_candidates(pool, limit=6)
        assert len(picked) == 6
        assert len({n.country for n in picked}) == 3

    def test_multilist_profile_migration_summary_and_duplicate(self, isolated_registry: RegistryStore):
        pm = ProxyManager(store=isolated_registry, auto_start=False)
        # Legacy default profile starts as source_type="url" with subscription_url; editor reads it seamlessly
        initial_text = pm.get_custom_proxies_text("default")
        assert initial_text.startswith("http")

        multi_raw = (
            "https://example.com/sub1.txt\n"
            "https://example.com/sub2.yaml\n"
            "vless://11111111-1111-1111-1111-111111111111@1.2.3.4:443#DirectNode\n"
        )
        pm.set_custom_proxies_text(multi_raw, profile_id="default")
        assert pm.get_profile("default").source_type == "custom"
        assert pm.get_custom_proxies_text("default").splitlines() == [
            "https://example.com/sub1.txt",
            "https://example.com/sub2.yaml",
            "vless://11111111-1111-1111-1111-111111111111@1.2.3.4:443#DirectNode",
        ]

        profs = pm.list_profiles()
        assert profs[0]["sources_count"] == 3
        assert "(+2)" in profs[0]["sources_preview"]

        ok, err, dup = pm.duplicate_profile("default", new_name="Backup Multi")
        assert ok and not err and dup is not None
        assert pm.get_custom_proxies_text(dup.id) == pm.get_custom_proxies_text("default")

    def test_supervisor_skips_inactive_profiles_and_applies_failure_backoff(self, isolated_registry: RegistryStore, monkeypatch):
        from daemon.proxy_supervisor import ProxySupervisor, SYNC_FAIL_BASE_COOLDOWN

        pm = ProxyManager(store=isolated_registry, auto_start=False)
        pm.enabled = True
        pm.get_profile("default").last_synced_ts = int(time.time())  # fresh active profile
        pm.get_profile("default").nodes = [
            ProxyNode(tag=f"D-{i}", type="vless", server=f"185.20.1.{i+1}", server_port=443, country="NL", latency_yt=80, latency_ytm=90, available_services=["youtube", "youtube_music"], is_alive=True)
            for i in range(6)
        ]

        ok, err, idle_prof = pm.create_profile(
            name="Idle Backup",
            source_type="custom",
            custom_text="https://example.com/list.txt",
            auto_refresh=True,
            refresh_interval_min=30,
        )
        assert ok and idle_prof is not None, err
        idle_prof.last_synced_ts = int(time.time()) - 7200  # stale by 2 hours

        sup = ProxySupervisor(proxy_manager=pm)
        # Inactive profile not bound to download or shared lane MUST NOT trigger background sync
        assert sup._find_profile_due_for_refresh() is None

        # Binding it to shared lane immediately makes it eligible
        pm.set_shared_profile(idle_prof.id)
        due = sup._find_profile_due_for_refresh()
        assert due is not None and due[0] == idle_prof.id

        # Failed scheduled sync applies backoff so supervisor does not hammer every 30s
        pm.set_shared_profile(None)
        pm.get_profile("default").last_synced_ts = int(time.time()) - 7200
        calls = []

        def fake_sync(**kw):
            calls.append(kw)
            return {"success": False, "error": "empty response", "working": 0}

        monkeypatch.setattr(pm, "sync_nodes", fake_sync)
        due_def = sup._find_profile_due_for_refresh()
        assert due_def == ("default", "плановое фоновое")
        sup._spawn_background_refresh("default", "плановое фоновое")
        assert sup._bg_sync_thread is not None
        sup._bg_sync_thread.join(timeout=2.0)

        assert len(calls) == 1
        assert sup._sync_fail_streak_by_profile["default"] == 1
        assert sup._next_sync_retry_by_profile["default"] >= time.time() + SYNC_FAIL_BASE_COOLDOWN - 5
        assert sup._find_profile_due_for_refresh() is None

        # Second failure doubles backoff; success resets streak and backoff
        sup._record_sync_outcome("default", success=False)
        assert sup._sync_fail_streak_by_profile["default"] == 2
        assert sup._next_sync_retry_by_profile["default"] >= time.time() + (SYNC_FAIL_BASE_COOLDOWN * 2) - 5
        sup._record_sync_outcome("default", success=True)
        assert "default" not in sup._sync_fail_streak_by_profile
        assert "default" not in sup._next_sync_retry_by_profile

    def test_custom_profile_background_sync_skips_unchanged_content_via_hash(self, isolated_registry: RegistryStore, monkeypatch):
        from network import proxy_manager as pm_mod

        pm = ProxyManager(store=isolated_registry, auto_start=False)
        pm.set_custom_proxies_text("https://example.com/sub.txt", profile_id="default")
        prof = pm.get_profile("default")
        prof.nodes = [
            ProxyNode(tag=f"NL-{i}", type="vless", server=f"185.20.2.{i+1}", server_port=443, country="NL", actual_country="NL", latency_yt=80, latency_ytm=90, available_services=["youtube", "youtube_music"], is_alive=True)
            for i in range(6)
        ]

        expanded_payload = {"text": "vless://11111111-1111-1111-1111-111111111111@185.20.2.1:443#NL-0"}
        worker_runs = []

        monkeypatch.setattr(pm_mod, "resolve_nested_subscriptions", lambda txt, proxy_url=None: expanded_payload["text"])
        monkeypatch.setattr(pm, "_should_use_isolated_worker", lambda isolated=None: True)

        class _FakeWorker:
            def run(self, **kw):
                worker_runs.append(kw)
                return {
                    "success": True,
                    "checked": 1,
                    "working": 6,
                    "filtered_out": 0,
                    "nodes": [n.to_compact_dict() for n in prof.nodes],
                }

            def cancel(self):
                pass

        monkeypatch.setattr(pm_mod, "IsolatedSyncProcess", _FakeWorker)

        # First background sync runs worker and stores sha256 digest in prof.etag
        r1 = pm.sync_nodes(profile_id="default", mode="background", resolve_egress=False)
        assert r1["success"] is True and not r1.get("skipped")
        assert len(worker_runs) == 1
        assert prof.etag.startswith("sha256:")

        # Second background sync with identical expanded payload short-circuits without spawning worker
        r2 = pm.sync_nodes(profile_id="default", mode="background", resolve_egress=False)
        assert r2["success"] is True and r2.get("skipped") is True and r2.get("not_modified") is True
        assert len(worker_runs) == 1

        # Changing upstream content invalidates the digest and runs the worker again
        expanded_payload["text"] = "vless://22222222-2222-2222-2222-222222222222@185.20.2.9:443#DE-New"
        r3 = pm.sync_nodes(profile_id="default", mode="background", resolve_egress=False)
        assert r3["success"] is True and not r3.get("skipped")
        assert len(worker_runs) == 2

    def test_clash_ping_pool_reuse_ssl_context_cache_and_worker_env(self, monkeypatch):
        import io
        import http.server
        import subprocess
        import threading
        from network.clash_client import ClashApiClient
        from network.proxy_probe import create_probe_session
        from network.sync_worker import IsolatedSyncProcess

        # 1. Shared SSLContext cached across StdlibProbeSession instances
        s1 = create_probe_session(proxy_url=None)
        s2 = create_probe_session(proxy_url="http://127.0.0.1:12211")
        assert s1._ssl_ctx is s2._ssl_ctx

        # 2. ClashApiClient.ping_services(parallel=True) reuses one persistent ThreadPoolExecutor
        class _DelayHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                body = b'{"delay": 55}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _DelayHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        client = ClashApiClient(api_port=port)
        try:
            d1 = client.ping_services("NL-1", timeout_ms=1000, parallel=True)
            pool_ref = client._ping_pool
            d2 = client.ping_services("NL-2", timeout_ms=1000, parallel=True)
            assert d1 == {"youtube": 55, "youtube_music": 55}
            assert d2 == {"youtube": 55, "youtube_music": 55}
            assert pool_ref is not None and client._ping_pool is pool_ref
        finally:
            client.close()
            assert client._ping_pool is None
            srv.shutdown()
            srv.server_close()

        # 3. IsolatedSyncProcess overrides daemon GOGC/GOMEMLIMIT and caps GOMAXPROCS
        captured = {}

        class _FakeProc:
            def __init__(self):
                self.stdin = io.StringIO()
                self.stdout = io.StringIO('{"event":"done","success":true,"checked":0,"working":0,"filtered_out":0,"nodes":[]}\n')

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

            def kill(self):
                pass

        def fake_popen(cmd, **kw):
            captured["env"] = kw.get("env") or {}
            return _FakeProc()

        monkeypatch.setenv("GOGC", "20")
        monkeypatch.setenv("GOMEMLIMIT", "24MiB")
        monkeypatch.setattr(subprocess, "Popen", fake_popen)

        res = IsolatedSyncProcess().run(
            nodes=[ProxyNode(tag="N1", type="vless", server="1.1.1.1", server_port=443)],
            filters={},
            mode="background",
        )
        assert res["success"] is True
        assert captured["env"]["GOGC"] == "100"
        assert captured["env"]["GOMEMLIMIT"] == "128MiB"
        assert captured["env"]["GOMAXPROCS"] == "2"


