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
from network.models import ProxyNode, ProxyStatus, is_cloudflare_or_anycast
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

    def test_cookhook_excludes_instagram_strictly(self):
        assert not any("instagram" in d for d in ALLOWED_DOMAINS)
        future = int(time.time()) + 86400
        raw_cookies = [
            {"domain": ".youtube.com", "path": "/", "secure": True, "expires": future, "name": "SAPISID", "value": "ok"},
            {"domain": ".google.com", "path": "/", "secure": True, "expires": future, "name": "SID", "value": "ok2"},
            {"domain": ".instagram.com", "path": "/", "secure": True, "expires": future, "name": "sessionid", "value": "nope"},
            {"domain": ".facebook.com", "path": "/", "secure": True, "expires": future, "name": "c_user", "value": "nope2"},
        ]
        netscape, count = convert_to_netscape(raw_cookies)
        assert count == 2
        assert ".youtube.com" in netscape
        assert ".google.com" in netscape
        assert "instagram" not in netscape.lower()
        assert "facebook" not in netscape.lower()

    def test_cdp_arg_builder_places_flags_before_single_argument_and_strips_cleanly(self):
        from pathlib import Path
        from auth.cookhook import _build_patched_args, _strip_cdp_flags, _parse_cdp_flags, _split_reg_command

        exe, orig_args = _split_reg_command(
            r'"C:\Users\User\AppData\Local\imput\Helium\Application\chrome.exe" --single-argument %1'
        )
        assert exe.endswith("chrome.exe")
        assert orig_args == "--single-argument %1"

        ud = Path(r"C:\Users\User\AppData\Local\imput\Helium\User Data Real")
        patched = _build_patched_args(orig_args, port=9222, user_data_dir=ud)
        assert patched.startswith('--remote-debugging-port=9222 --remote-allow-origins=* --user-data-dir="')
        assert patched.endswith("--single-argument %1")
        assert patched.index("--user-data-dir=") < patched.index("--single-argument")

        is_p, port, has_ud = _parse_cdp_flags(patched)
        assert is_p is True
        assert port == 9222
        assert has_ud is True

        restored = _strip_cdp_flags(patched)
        assert restored == "--single-argument %1"

        # Must preserve unrelated custom --user-data-dir flags
        custom_args = '--user-data-dir="D:\\MyCustomProfile" --single-argument %1'
        assert _strip_cdp_flags(custom_args) == custom_args

    def test_reverse_cdp_junction_roundtrip_on_ntfs(self, isolated_registry: RegistryStore, tmp_path):
        from auth.cookhook import (
            ensure_reverse_cdp_junction,
            revert_reverse_cdp_junction,
            _is_reparse_point,
        )

        browser_root = tmp_path / "Helium"
        fake_exe = browser_root / "Application" / "chrome.exe"
        fake_exe.parent.mkdir(parents=True)
        fake_exe.write_bytes(b"")

        user_data = browser_root / "User Data"
        marker = user_data / "Default" / "Cookies"
        marker.parent.mkdir(parents=True)
        marker.write_text("my-real-cookies-data", encoding="utf-8")

        ok, real_dir, err, code = ensure_reverse_cdp_junction(
            fake_exe,
            store=isolated_registry,
            user_data_override=user_data,
            check_running=False,
        )
        assert ok is True, f"ensure failed: {err} ({code})"
        assert real_dir == browser_root / "User Data Real"
        assert real_dir.is_dir()
        assert _is_reparse_point(user_data) is True
        assert (real_dir / "Default" / "Cookies").read_text(encoding="utf-8") == "my-real-cookies-data"
        assert (user_data / "Default" / "Cookies").read_text(encoding="utf-8") == "my-real-cookies-data"

        # Idempotent second call
        ok2, real_dir2, _, _ = ensure_reverse_cdp_junction(
            fake_exe,
            store=isolated_registry,
            user_data_override=user_data,
            check_running=False,
        )
        assert ok2 is True
        assert real_dir2 == real_dir

        # Revert safely restores normal User Data directory with data intact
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


class TestProxyManagerCompressionAndBehavior:
    def test_empty_registry_is_honest_no_nodes(self, isolated_registry: RegistryStore):
        pm = ProxyManager(store=isolated_registry, auto_start=False)
        assert pm.nodes == []
        assert pm.status == ProxyStatus.NO_NODES
        assert pm.current_country == "NO NODES"
        assert pm.get_current_node() is None
        # Must NEVER invent fake 127.0.0.1:1080 nodes
        assert len(pm.nodes) == 0

    def test_saves_only_working_non_cf_unique_nodes_maximally_compressed(self, isolated_registry: RegistryStore):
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
        cf_node = ProxyNode(
            tag="CF-Trap",
            type="vless",
            server="104.21.10.5",
            server_port=443,
            country="US",
            is_alive=True,
            available_services=["youtube"],
            latency_yt=50,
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

        pm.nodes = working_nodes + [dead_node, no_service_node, cf_node, duplicate_node]
        pm.save()

        # Verify raw REG_BINARY zlib compression size vs full uncompressed dicts
        found, raw_blob, reg_type = isolated_registry._get_raw("Proxy", "NodesCache")
        assert found is True
        assert reg_type == winreg.REG_BINARY
        full_uncompressed = json.dumps([n.to_dict() for n in pm.nodes]).encode("utf-8")
        assert len(raw_blob) < len(full_uncompressed) * 0.25

        # Reload in fresh manager: only the 15 unique working non-CF nodes survive
        pm2 = ProxyManager(store=isolated_registry, auto_start=False)
        assert len(pm2.nodes) == 15
        tags = {n.tag for n in pm2.nodes}
        assert "Dead-US" not in tags
        assert "NoSvc-NL" not in tags
        assert "CF-Trap" not in tags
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

    def test_cloudflare_filter(self):
        cf = ProxyNode(tag="n1", type="vless", server="104.18.1.2", server_port=443)
        assert is_cloudflare_or_anycast(cf) is True
        cf_sni = ProxyNode(tag="n2", type="vless", server="1.2.3.4", server_port=443, extra={"sni": "my.workers.dev"})
        assert is_cloudflare_or_anycast(cf_sni) is True
        clean = ProxyNode(tag="n3", type="vless", server="185.20.10.5", server_port=443, extra={"sni": "normal.example.org"})
        assert is_cloudflare_or_anycast(clean) is False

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
        assert "mixed-in" in global_rule["inbound"]
        assert "shared-in" in global_rule["inbound"]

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

    def test_egress_parsers_google_cloudflare_aws(self, monkeypatch):
        import io
        import urllib.request
        from network.proxy_manager import (
            parse_google_sw_data,
            parse_plain_ip,
            parse_cloudflare_trace,
            check_outbound_country,
        )

        # 1. Google /sw.js_data parser
        sample_sw = ')]}\'\n\n[["yt.sw.adr",null,[[["zh-TW","TW",null,"103.246.219.152",null,"Generic"]]]]]'
        assert parse_google_sw_data(sample_sw) == ("TW", "103.246.219.152")
        assert parse_google_sw_data("garbage") == (None, None)

        # 2. AWS plain IP parser
        assert parse_plain_ip("213.230.78.170\n") == "213.230.78.170"
        assert parse_plain_ip("2001:4860:4860::8888\n") == "2001:4860:4860::8888"
        assert parse_plain_ip("not-an-ip") is None

        # 3. Cloudflare trace parser
        assert parse_cloudflare_trace("fl=1\nip=185.20.10.5\nloc=NL\n") == ("NL", "185.20.10.5")

        # 4. Fallback chain: Google fails -> Cloudflare fails -> AWS succeeds for IP
        class _FakeResp:
            def __init__(self, body: bytes):
                self._bio = io.BytesIO(body)
            def read(self, n: int = -1) -> bytes:
                return self._bio.read(n)
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        class _FakeOpener:
            def __init__(self, mode: str):
                self.mode = mode
            def open(self, req, timeout=3.5):
                url = req.full_url if hasattr(req, "full_url") else str(req)
                if self.mode == "google" and "sw.js_data" in url:
                    return _FakeResp(sample_sw.encode("utf-8"))
                if self.mode == "cf_fallback" and "cdn-cgi/trace" in url:
                    return _FakeResp(b"ip=185.20.10.5\nloc=DE\n")
                if self.mode == "aws_fallback" and "amazonaws.com" in url:
                    return _FakeResp(b"213.230.78.170\n")
                raise OSError("blocked")

        monkeypatch.setattr(urllib.request, "build_opener", lambda *a: _FakeOpener("google"))
        assert check_outbound_country(proxy_url=None) == ("TW", "103.246.219.152")

        monkeypatch.setattr(urllib.request, "build_opener", lambda *a: _FakeOpener("cf_fallback"))
        assert check_outbound_country(proxy_url=None) == ("DE", "185.20.10.5")

        monkeypatch.setattr(urllib.request, "build_opener", lambda *a: _FakeOpener("aws_fallback"))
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
        monkeypatch.setattr(pm, "_check_ytm_next_clean", lambda *a, **kw: True)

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

    def test_ytm_next_clean_probe_and_quarantine_switch(self, isolated_registry: RegistryStore, monkeypatch):
        import io
        import urllib.error
        import urllib.request
        from network.proxy_manager import check_ytm_next_clean

        # 1. Unit test check_ytm_next_clean HTTP/HTML handling
        class _Resp:
            def __init__(self, body: bytes, ctype: str):
                self._bio = io.BytesIO(body)
                self.headers = {"Content-Type": ctype}
            def read(self, n: int = -1) -> bytes:
                return self._bio.read(n)
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        class _Opener:
            def __init__(self, mode: str):
                self.mode = mode
            def open(self, req, timeout=3.5):
                if self.mode == "ok_json":
                    return _Resp(b'{"contents":{}}', "application/json; charset=UTF-8")
                if self.mode == "http_403":
                    raise urllib.error.HTTPError(
                        req.full_url, 403, "Forbidden", {"Content-Type": "text/html; charset=UTF-8"},
                        io.BytesIO(b"<html><h1>We're sorry...</h1></html>"),
                    )
                if self.mode == "http_429":
                    raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b""))
                if self.mode == "html_200":
                    return _Resp(b"<html>We're sorry... automated queries</html>", "text/html; charset=UTF-8")
                if self.mode == "tarpit_timeout":
                    raise TimeoutError("timed out")
                raise ConnectionRefusedError("proxy down")

        monkeypatch.setattr(urllib.request, "build_opener", lambda *a: _Opener("ok_json"))
        assert check_ytm_next_clean(proxy_url=None) is True

        monkeypatch.setattr(urllib.request, "build_opener", lambda *a: _Opener("http_403"))
        assert check_ytm_next_clean(proxy_url=None) is False

        monkeypatch.setattr(urllib.request, "build_opener", lambda *a: _Opener("http_429"))
        assert check_ytm_next_clean(proxy_url=None) is False

        monkeypatch.setattr(urllib.request, "build_opener", lambda *a: _Opener("html_200"))
        assert check_ytm_next_clean(proxy_url=None) is False

        monkeypatch.setattr(urllib.request, "build_opener", lambda *a: _Opener("tarpit_timeout"))
        assert check_ytm_next_clean(proxy_url=None) is False

        monkeypatch.setattr(urllib.request, "build_opener", lambda *a: _Opener("net_err"))
        assert check_ytm_next_clean(proxy_url=None) is None

        # 2. Active node passing generate_204 but failing YTM /next -> quarantined & switched immediately
        pm = ProxyManager(store=isolated_registry, auto_start=False)
        dirty = ProxyNode(
            tag="FR-Dirty", type="hysteria2", server="62.210.124.146", server_port=443,
            country="FR", actual_country="FR", latency_yt=180, latency_ytm=190,
            available_services=["youtube", "youtube_music"], is_alive=True,
        )
        clean = ProxyNode(
            tag="NL-Clean", type="vless", server="185.20.10.9", server_port=443,
            country="NL", actual_country="NL", latency_yt=210, latency_ytm=220,
            available_services=["youtube", "youtube_music"], is_alive=True,
        )
        pm.nodes = [dirty, clean]
        pm.current_node_tag = "FR-Dirty"

        monkeypatch.setattr(type(pm.runner), "is_running", property(lambda self: True))
        monkeypatch.setattr(pm.runner.clash_client, "select_proxy", lambda tag, selector="GLOBAL": True)
        monkeypatch.setattr(
            pm.runner.clash_client,
            "ping_services",
            lambda tag, timeout_ms=1500: {"youtube": 180, "youtube_music": 190},
        )
        monkeypatch.setattr(pm, "_check_ytm_next_clean", lambda *a, **kw: False)

        res = pm.probe_node_health("FR-Dirty")
        assert res["checked"] is True
        assert res["healthy"] is False
        assert res["ytm_blocked"] is True
        assert res["switched_to"] == "NL-Clean"
        assert pm.current_node_tag == "NL-Clean"
        assert dirty.pool_status == "quarantine"
        assert pm._consecutive_global_fails == 0

    def test_sync_drops_ytm_blocked_nodes_when_clean_exist(self, isolated_registry: RegistryStore, monkeypatch):
        from network import proxy_manager as pm_mod

        pm = ProxyManager(store=isolated_registry, auto_start=False)
        raw_nodes = [
            ProxyNode(tag="FR-Dirty", type="socks5", server="62.210.124.146", server_port=1080, country="FR"),
            ProxyNode(tag="NL-Clean", type="socks5", server="185.20.10.9", server_port=1080, country="NL"),
        ]
        monkeypatch.setattr(pm_mod, "parse_nodes_universal", lambda *a, **kw: list(raw_nodes))
        monkeypatch.setattr(pm, "restart", lambda worker_count=0: True)
        monkeypatch.setattr(pm, "stop", lambda: None)
        monkeypatch.setattr(pm, "get_host_country", lambda force_refresh=False: "RU")
        monkeypatch.setattr(pm.runner.clash_client, "ping_services", lambda tag, timeout_ms=800: {"youtube": 150, "youtube_music": 160})

        selected_by_worker = {}

        def fake_select(tag, selector="GLOBAL"):
            selected_by_worker[selector] = tag
            return True

        monkeypatch.setattr(pm.runner.clash_client, "select_proxy", fake_select)
        monkeypatch.setattr(pm_mod, "check_outbound_country", lambda proxy_url=None, timeout=4.0: ("FR", "62.210.124.146") if selected_by_worker.get(f"WORKER_{int(proxy_url.rsplit(':', 1)[1]) - (pm.listen_port + DEFAULT_WORKER_PORT_OFFSET)}") == "FR-Dirty" else ("NL", "185.20.10.9"))
        monkeypatch.setattr(
            pm,
            "_check_ytm_next_clean",
            lambda w_url, timeout=3.5: selected_by_worker.get(f"WORKER_{int(w_url.rsplit(':', 1)[1]) - (pm.listen_port + DEFAULT_WORKER_PORT_OFFSET)}") != "FR-Dirty",
        )

        res = pm.sync_nodes(source_type="custom", custom_text="socks5://1.1.1.1:1080")
        assert res["success"] is True
        assert [n.tag for n in pm.nodes] == ["NL-Clean"]
