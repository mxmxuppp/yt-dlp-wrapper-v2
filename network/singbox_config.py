# -*- coding: utf-8 -*-
"""
network/singbox_config.py
sing-box config generator with Dual-Lane routing:
- Port 12211 (mixed-in)  -> GLOBAL selector (high-speed downloads & scraping).
- Port 10808 (shared-in) -> SHARED selector (independent clean YouTube Music lane for PC apps/browser).
- Worker ports (only in isolated sync worker or legacy sync mode) -> WORKER_0..N selectors.
"""

from __future__ import annotations

import base64
import re
import uuid as uuid_mod
from typing import List, Dict, Any, Optional, Sequence, Tuple
from .models import ProxyNode

DEFAULT_LISTEN_PORT = 12211
DEFAULT_SHARED_PORT = 10808
DEFAULT_CLASH_API_PORT = 9090
DEFAULT_WORKER_COUNT = 8
DEFAULT_WORKER_PORT_OFFSET = 10

RESERVED_OUTBOUND_TAGS = {"GLOBAL", "SHARED", "direct", "block", "dns-out", "mixed-in", "shared-in"}

SUPPORTED_SHADOWSOCKS_METHODS = {
    "2022-blake3-aes-128-gcm",
    "2022-blake3-aes-256-gcm",
    "2022-blake3-chacha20-poly1305",
    "none",
    "aes-128-gcm",
    "aes-192-gcm",
    "aes-256-gcm",
    "chacha20-ietf-poly1305",
    "xchacha20-ietf-poly1305",
}

SUPPORTED_VMESS_SECURITIES = {
    "auto",
    "none",
    "zero",
    "aes-128-gcm",
    "chacha20-poly1305",
    "aes-128-cfb",
}

SUPPORTED_TUIC_CONGESTION = {"cubic", "new_reno", "bbr"}

SUPPORTED_UTLS_FINGERPRINTS = {
    "chrome",
    "firefox",
    "edge",
    "safari",
    "360",
    "qq",
    "ios",
    "android",
    "random",
    "randomized",
}

_SS2022_KEY_LEN = {
    "2022-blake3-aes-128-gcm": 16,
    "2022-blake3-aes-256-gcm": 32,
    "2022-blake3-chacha20-poly1305": 32,
}


def _normalize_utls_fingerprint(val: Any) -> str:
    fp = str(val or "").strip().lower()
    if fp in SUPPORTED_UTLS_FINGERPRINTS:
        return fp
    return "chrome"


def _normalize_vless_flow(val: Any) -> Tuple[bool, str]:
    """
    Normalizes VLESS flow for sing-box compatibility.
    Returns (is_supported, normalized_flow).
    - Empty -> (True, "")
    - xtls-rprx-vision / xtls-rprx-vision-udp443 -> (True, "xtls-rprx-vision")
    - Any legacy/unknown Xray-only flow (e.g. xtls-rprx-direct) -> (False, "")
    """
    raw = str(val or "").strip().lower()
    if not raw:
        return True, ""
    if raw in ("xtls-rprx-vision", "xtls-rprx-vision-udp443"):
        return True, "xtls-rprx-vision"
    return False, ""


def _normalize_reality_public_key(val: Any) -> Optional[str]:
    """Validates and normalizes a 32-byte Reality X25519 public key into urlsafe base64 without padding."""
    raw = str(val or "").strip()
    if not raw:
        return None
    try:
        # Accept both standard and urlsafe base64 with or without '=' padding
        std = raw.replace("-", "+").replace("_", "/")
        padded = std + "=" * ((4 - len(std) % 4) % 4)
        decoded = base64.b64decode(padded, validate=True)
        if len(decoded) != 32:
            return None
        return base64.urlsafe_b64encode(decoded).decode("ascii").rstrip("=")
    except Exception:
        return None


def _is_valid_ss2022_password(method: str, password: str) -> bool:
    req_len = _SS2022_KEY_LEN.get(method)
    if req_len is None:
        return True
    if not password:
        return False
    parts = [p.strip() for p in password.split(":")]
    for part in parts:
        if not part:
            return False
        try:
            padded = part + "=" * ((4 - len(part) % 4) % 4)
            decoded = base64.b64decode(padded, validate=True)
            if len(decoded) != req_len:
                return False
        except Exception:
            return False
    return True


def _is_valid_uuid(val: str) -> bool:
    try:
        uuid_mod.UUID(str(val).strip())
        return True
    except Exception:
        return False


def is_valid_shared_port(
    port: int,
    listen_port: int = DEFAULT_LISTEN_PORT,
    api_port: int = DEFAULT_CLASH_API_PORT,
    worker_count: int = DEFAULT_WORKER_COUNT,
) -> bool:
    """Validates user-chosen systemwide shared proxy port and prevents collisions with internal ports."""
    try:
        p = int(port)
    except (TypeError, ValueError):
        return False
    if p < 1024 or p > 65535:
        return False
    reserved = {int(listen_port), int(api_port)}
    for i in range(max(0, int(worker_count))):
        reserved.add(int(listen_port) + DEFAULT_WORKER_PORT_OFFSET + i)
    return p not in reserved


def clean_reality_short_id(val: Any) -> str:
    if not val:
        return ""
    s = str(val).strip().lower()
    if re.fullmatch(r"([0-9a-f]{2}){0,8}", s):
        return s
    return ""


def _parse_alpn(val: Any) -> List[str]:
    if not val:
        return []
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, str):
        return [x.strip() for x in val.split(",") if x.strip()]
    return []


def get_safe_node_tag(tag: str) -> str:
    clean = (tag or "").replace("/", "-").replace("\\", "-").strip()
    if clean.upper() in {t.upper() for t in RESERVED_OUTBOUND_TAGS} or clean.upper().startswith("WORKER_"):
        return f"{clean}_node"
    return clean or "node"


def _build_transport(extra: Dict[str, Any], default_host: str) -> Optional[Dict[str, Any]]:
    t_type = str(extra.get("type", "tcp")).lower().strip()
    if t_type == "ws":
        host = str(extra.get("host") or default_host).strip()
        tr: Dict[str, Any] = {
            "type": "ws",
            "path": str(extra.get("path") or "/"),
        }
        if host:
            tr["headers"] = {"Host": host}
        return tr
    if t_type == "grpc":
        return {
            "type": "grpc",
            "service_name": str(extra.get("service_name") or extra.get("serviceName") or ""),
        }
    if t_type in ("http", "h2"):
        host = str(extra.get("host") or default_host).strip()
        tr = {
            "type": "http",
            "path": str(extra.get("path") or "/"),
        }
        if host:
            tr["host"] = [host]
        return tr
    if t_type == "httpupgrade":
        host = str(extra.get("host") or default_host).strip()
        tr = {
            "type": "httpupgrade",
            "path": str(extra.get("path") or "/"),
        }
        if host:
            tr["host"] = host
        return tr
    return None


def build_node_outbound(node: ProxyNode, tag_override: Optional[str] = None) -> Optional[Dict[str, Any]]:
    ntype = node.type.lower().strip()
    server = (node.server or "").strip("[] ")
    port = int(node.server_port or 0)
    node_tag = get_safe_node_tag(tag_override if tag_override is not None else node.tag)

    if not server or port <= 0 or port > 65535:
        return None

    if ntype in ("socks", "socks5"):
        ob: Dict[str, Any] = {"type": "socks", "tag": node_tag, "server": server, "server_port": port}
        if node.username:
            ob["username"] = node.username
        if node.password:
            ob["password"] = node.password
        return _with_ipv4_strategy(ob)

    if ntype == "http":
        ob = {"type": "http", "tag": node_tag, "server": server, "server_port": port}
        if node.username:
            ob["username"] = node.username
        if node.password:
            ob["password"] = node.password
        return _with_ipv4_strategy(ob)

    if ntype in ("shadowsocks", "ss"):
        method = str(node.extra.get("method") or "aes-256-gcm").strip().lower()
        if method not in SUPPORTED_SHADOWSOCKS_METHODS:
            return None
        pw = str(node.password or node.extra.get("password") or "")
        if not _is_valid_ss2022_password(method, pw):
            return None
        return _with_ipv4_strategy({
            "type": "shadowsocks",
            "tag": node_tag,
            "server": server,
            "server_port": port,
            "method": method,
            "password": pw,
        })

    if ntype == "vless":
        uuid = str(node.extra.get("uuid") or node.username or "").strip()
        if not uuid:
            return None
        flow_ok, norm_flow = _normalize_vless_flow(node.extra.get("flow"))
        if not flow_ok:
            return None
        ob = {"type": "vless", "tag": node_tag, "server": server, "server_port": port, "uuid": uuid}
        if norm_flow:
            ob["flow"] = norm_flow

        sni = str(node.extra.get("sni") or node.extra.get("server_name") or server)
        sec = str(node.extra.get("security", "")).lower().strip()
        raw_pbk = node.extra.get("public_key") or node.extra.get("pbk")
        insecure = bool(
            node.extra.get("insecure")
            or node.extra.get("allow_insecure")
            or node.extra.get("allowInsecure")
        )
        if sec == "reality" or raw_pbk:
            norm_pbk = _normalize_reality_public_key(raw_pbk)
            if not norm_pbk:
                return None
            tls_cfg: Dict[str, Any] = {
                "enabled": True,
                "server_name": sni,
                "utls": {"enabled": True, "fingerprint": _normalize_utls_fingerprint(node.extra.get("fp") or node.extra.get("utls"))},
                "reality": {
                    "enabled": True,
                    "public_key": norm_pbk,
                    "short_id": clean_reality_short_id(node.extra.get("short_id") or node.extra.get("sid")),
                },
            }
            alpn = _parse_alpn(node.extra.get("alpn"))
            if alpn:
                tls_cfg["alpn"] = alpn
            if insecure:
                tls_cfg["insecure"] = True
            ob["tls"] = tls_cfg
        elif sec == "tls" or insecure:
            tls_cfg = {
                "enabled": True,
                "server_name": sni,
                "utls": {"enabled": True, "fingerprint": _normalize_utls_fingerprint(node.extra.get("fp") or node.extra.get("utls"))},
            }
            alpn = _parse_alpn(node.extra.get("alpn"))
            if alpn:
                tls_cfg["alpn"] = alpn
            if insecure:
                tls_cfg["insecure"] = True
            ob["tls"] = tls_cfg

        tr = _build_transport(node.extra, default_host=sni)
        if tr:
            ob["transport"] = tr
        return _with_ipv4_strategy(ob)

    if ntype in ("hysteria2", "hy2"):
        tls_cfg = {
            "enabled": True,
            "server_name": str(node.extra.get("sni") or server),
            "insecure": bool(
                node.extra.get("insecure")
                or node.extra.get("allow_insecure")
                or node.extra.get("allowInsecure")
            ),
        }
        alpn = _parse_alpn(node.extra.get("alpn"))
        if alpn:
            tls_cfg["alpn"] = alpn
        ob = {
            "type": "hysteria2",
            "tag": node_tag,
            "server": server,
            "server_port": port,
            "password": node.password or node.username or "",
            "tls": tls_cfg,
        }
        obfs_pw = node.extra.get("obfs_password") or node.extra.get("obfs-password")
        if obfs_pw:
            ob["obfs"] = {"type": "salamander", "password": str(obfs_pw)}
        return _with_ipv4_strategy(ob)

    if ntype == "tuic":
        uuid = str(node.extra.get("uuid") or node.username or "").strip()
        if not uuid or not _is_valid_uuid(uuid):
            return None
        cc = str(node.extra.get("congestion_control") or "bbr").strip().lower()
        if cc not in SUPPORTED_TUIC_CONGESTION:
            cc = "bbr"
        tls_cfg = {
            "enabled": True,
            "server_name": str(node.extra.get("sni") or server),
            "insecure": bool(
                node.extra.get("insecure")
                or node.extra.get("allow_insecure")
                or node.extra.get("allowInsecure")
            ),
        }
        alpn = _parse_alpn(node.extra.get("alpn")) or ["h3"]
        tls_cfg["alpn"] = alpn
        ob = {
            "type": "tuic",
            "tag": node_tag,
            "server": server,
            "server_port": port,
            "uuid": uuid,
            "password": str(node.password or node.extra.get("password") or ""),
            "congestion_control": cc,
            "tls": tls_cfg,
        }
        return _with_ipv4_strategy(ob)

    if ntype == "trojan":
        sni = str(node.extra.get("sni") or server)
        tls_cfg = {
            "enabled": True,
            "server_name": sni,
            "utls": {"enabled": True, "fingerprint": _normalize_utls_fingerprint(node.extra.get("fp"))},
        }
        if node.extra.get("insecure") or node.extra.get("allow_insecure") or node.extra.get("allowInsecure"):
            tls_cfg["insecure"] = True
        alpn = _parse_alpn(node.extra.get("alpn"))
        if alpn:
            tls_cfg["alpn"] = alpn
        ob = {
            "type": "trojan",
            "tag": node_tag,
            "server": server,
            "server_port": port,
            "password": node.password or node.username or "",
            "tls": tls_cfg,
        }
        tr = _build_transport(node.extra, default_host=sni)
        if tr:
            ob["transport"] = tr
        return _with_ipv4_strategy(ob)

    if ntype == "vmess":
        uuid = str(node.extra.get("uuid") or node.username or "").strip()
        if not uuid:
            return None
        sec = str(node.extra.get("security") or "auto").strip().lower()
        if sec not in SUPPORTED_VMESS_SECURITIES:
            return None
        aid_raw = node.extra.get("alter_id", 0)
        alter_id = int(aid_raw) if str(aid_raw).isdigit() else 0
        sni = str(node.extra.get("sni") or node.extra.get("host") or server)
        ob = {
            "type": "vmess",
            "tag": node_tag,
            "server": server,
            "server_port": port,
            "uuid": uuid,
            "security": sec,
            "alter_id": alter_id,
        }
        if node.extra.get("tls"):
            tls_cfg = {
                "enabled": True,
                "server_name": sni,
                "utls": {"enabled": True, "fingerprint": _normalize_utls_fingerprint(node.extra.get("fp"))},
            }
            if node.extra.get("insecure") or node.extra.get("allow_insecure") or node.extra.get("allowInsecure"):
                tls_cfg["insecure"] = True
            alpn = _parse_alpn(node.extra.get("alpn"))
            if alpn:
                tls_cfg["alpn"] = alpn
            ob["tls"] = tls_cfg
        tr = _build_transport(node.extra, default_host=str(node.extra.get("host") or sni))
        if tr:
            ob["transport"] = tr
        return _with_ipv4_strategy(ob)

    return None


def _with_ipv4_strategy(ob: Dict[str, Any]) -> Dict[str, Any]:
    """Forces consistent IPv4 egress to prevent IPv4/IPv6 mismatch 403s between player and videoplayback."""
    ob["domain_strategy"] = "ipv4_only"
    return ob


def generate_singbox_config(
    nodes: List[ProxyNode],
    current_node_tag: Optional[str] = None,
    listen_port: int = DEFAULT_LISTEN_PORT,
    api_port: int = DEFAULT_CLASH_API_PORT,
    worker_count: int = 0,
    shared_port: Optional[int] = None,
    shared_nodes: Optional[List[ProxyNode]] = None,
    shared_node_tag: Optional[str] = None,
    worker_ports: Optional[Sequence[int]] = None,
) -> Dict[str, Any]:
    """
    Generates sing-box JSON config with Dual-Lane routing:
    - mixed-in (127.0.0.1:<listen_port>) -> GLOBAL selector (downloads/scraping).
    - shared-in (127.0.0.1:<shared_port>) -> independent SHARED selector (YouTube Music / external apps).
    - When shared_nodes is provided, SHARED selector draws from its own profile pool independently of GLOBAL.
    - When worker_count > 0 (or worker_ports provided), opens isolated worker mixed inbounds for parallel probing.
    """
    outbound_nodes: List[Dict[str, Any]] = []
    seen_safe_tags: set[str] = set()

    def _register_nodes(src_nodes: List[ProxyNode]) -> tuple[List[str], List[str], Dict[str, str]]:
        valid_tags: List[str] = []
        tag_map: Dict[str, str] = {}
        for node in src_nodes:
            safe_tag = get_safe_node_tag(node.tag)
            if safe_tag in seen_safe_tags:
                if node.tag not in tag_map:
                    tag_map[node.tag] = safe_tag
                    valid_tags.append(safe_tag)
                continue
            ob = build_node_outbound(node)
            if ob is not None:
                seen_safe_tags.add(safe_tag)
                tag_map[node.tag] = safe_tag
                valid_tags.append(safe_tag)
                outbound_nodes.append(ob)

        active_tags = [
            tag_map[n.tag] for n in src_nodes
            if n.tag in tag_map and n.is_active and n.is_alive
        ]
        # Preserve order and deduplicate
        active_tags = list(dict.fromkeys(active_tags))
        valid_tags = list(dict.fromkeys(valid_tags))
        if not active_tags:
            active_tags = list(valid_tags)
        return valid_tags, active_tags, tag_map

    dl_valid, dl_active, dl_map = _register_nodes(nodes)
    safe_current = dl_map.get(current_node_tag) if current_node_tag else None
    if safe_current and safe_current in dl_valid and safe_current not in dl_active:
        dl_active.append(safe_current)
    if not dl_active:
        dl_active = ["direct"]
    dl_default = safe_current if (safe_current and safe_current in dl_active) else dl_active[0]

    inbounds: List[Dict[str, Any]] = [
        {
            "type": "mixed",
            "tag": "mixed-in",
            "listen": "127.0.0.1",
            "listen_port": int(listen_port),
        }
    ]
    route_rules: List[Dict[str, Any]] = []
    extra_selectors: List[Dict[str, Any]] = []

    use_shared = shared_port is not None and is_valid_shared_port(
        shared_port, listen_port=listen_port, api_port=api_port, worker_count=worker_count
    )
    if use_shared:
        if shared_nodes is not None:
            sh_valid, sh_active, sh_map = _register_nodes(shared_nodes)
            if not sh_active:
                sh_active = list(dl_active)
                sh_valid = list(dl_valid)
                sh_map = dl_map
        else:
            sh_valid, sh_active, sh_map = dl_valid, list(dl_active), dl_map

        safe_shared = sh_map.get(shared_node_tag) if shared_node_tag else None
        if safe_shared and safe_shared in sh_valid and safe_shared not in sh_active:
            sh_active.append(safe_shared)
        if not sh_active:
            sh_active = ["direct"]
        sh_default = safe_shared if (safe_shared and safe_shared in sh_active) else sh_active[0]

        inbounds.append({
            "type": "mixed",
            "tag": "shared-in",
            "listen": "127.0.0.1",
            "listen_port": int(shared_port),
        })
        extra_selectors.append({
            "type": "selector",
            "tag": "SHARED",
            "outbounds": sh_active,
            "default": sh_default,
        })

    # Worker ports (explicit ephemeral list takes priority over offset formula)
    eff_worker_ports: List[int] = []
    if worker_ports:
        eff_worker_ports = [int(p) for p in worker_ports]
    elif worker_count > 0:
        eff_worker_ports = [int(listen_port) + DEFAULT_WORKER_PORT_OFFSET + i for i in range(int(worker_count))]

    for i, w_port in enumerate(eff_worker_ports):
        w_in = f"worker-in-{i}"
        w_sel = f"WORKER_{i}"
        inbounds.append({
            "type": "mixed",
            "tag": w_in,
            "listen": "127.0.0.1",
            "listen_port": w_port,
        })
        extra_selectors.append({
            "type": "selector",
            "tag": w_sel,
            "outbounds": dl_active,
            "default": dl_default,
        })
        route_rules.append({"inbound": [w_in], "outbound": w_sel})

    route_rules.append({"inbound": ["mixed-in"], "outbound": "GLOBAL"})
    if use_shared:
        route_rules.append({"inbound": ["shared-in"], "outbound": "SHARED"})

    return {
        "log": {"level": "warn", "disabled": False},
        "inbounds": inbounds,
        "outbounds": [
            {"type": "selector", "tag": "GLOBAL", "outbounds": dl_active, "default": dl_default},
            *extra_selectors,
            *outbound_nodes,
            {"type": "direct", "tag": "direct"},
            {"type": "block", "tag": "block"},
        ],
        "route": {
            "rules": route_rules,
            "auto_detect_interface": True,
        },
        "experimental": {
            "clash_api": {
                "external_controller": f"127.0.0.1:{int(api_port)}",
                "secret": "",
            }
        },
    }
