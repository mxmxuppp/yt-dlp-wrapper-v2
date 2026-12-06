# -*- coding: utf-8 -*-
"""
network/singbox_config.py
sing-box config generator:
- Idle mode (worker_count=0): exactly 1 mixed port (127.0.0.1:12211) + Clash API (127.0.0.1:9090).
- Sync mode (worker_count=8): temporarily adds 8 isolated worker ports (12221..12228) for parallel egress checks.
"""

from __future__ import annotations

import re
from typing import List, Dict, Any, Optional
from .models import ProxyNode

DEFAULT_LISTEN_PORT = 12211
DEFAULT_SHARED_PORT = 10808
DEFAULT_CLASH_API_PORT = 9090
DEFAULT_WORKER_COUNT = 8
DEFAULT_WORKER_PORT_OFFSET = 10

RESERVED_OUTBOUND_TAGS = {"GLOBAL", "direct", "block", "dns-out", "mixed-in", "shared-in"}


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


def get_safe_node_tag(tag: str) -> str:
    clean = (tag or "").replace("/", "-").replace("\\", "-").strip()
    if clean.upper() in {t.upper() for t in RESERVED_OUTBOUND_TAGS} or clean.upper().startswith("WORKER_"):
        return f"{clean}_node"
    return clean or "node"


def build_node_outbound(node: ProxyNode) -> Optional[Dict[str, Any]]:
    ntype = node.type.lower().strip()
    server = (node.server or "").strip("[] ")
    port = node.server_port
    node_tag = get_safe_node_tag(node.tag)

    if not server or port <= 0 or port > 65535:
        return None

    if ntype in ("socks", "socks5"):
        ob: Dict[str, Any] = {"type": "socks", "tag": node_tag, "server": server, "server_port": port}
        if node.username:
            ob["username"] = node.username
        if node.password:
            ob["password"] = node.password
        return ob

    if ntype == "http":
        ob = {"type": "http", "tag": node_tag, "server": server, "server_port": port}
        if node.username:
            ob["username"] = node.username
        if node.password:
            ob["password"] = node.password
        return ob

    if ntype in ("shadowsocks", "ss"):
        return {
            "type": "shadowsocks",
            "tag": node_tag,
            "server": server,
            "server_port": port,
            "method": node.extra.get("method") or "aes-256-gcm",
            "password": node.password or node.extra.get("password") or "",
        }

    if ntype == "vless":
        uuid = node.extra.get("uuid") or node.username or ""
        ob = {"type": "vless", "tag": node_tag, "server": server, "server_port": port, "uuid": uuid}
        if node.extra.get("flow"):
            ob["flow"] = node.extra["flow"]

        sni = node.extra.get("sni") or node.extra.get("server_name") or server
        tls_cfg: Dict[str, Any] = {
            "enabled": True,
            "server_name": sni,
            "utls": {"enabled": True, "fingerprint": node.extra.get("fp") or node.extra.get("utls") or "chrome"},
        }
        pbk = node.extra.get("public_key") or node.extra.get("pbk")
        if pbk:
            tls_cfg["reality"] = {
                "enabled": True,
                "public_key": str(pbk),
                "short_id": clean_reality_short_id(node.extra.get("short_id") or node.extra.get("sid")),
            }
        sec = str(node.extra.get("security", "")).lower()
        if node.extra.get("insecure") or node.extra.get("allow_insecure") or node.extra.get("allowInsecure"):
            tls_cfg["insecure"] = True
        if sec in ("tls", "reality") or pbk or tls_cfg.get("insecure"):
            ob["tls"] = tls_cfg

        t_type = str(node.extra.get("type", "tcp")).lower()
        if t_type == "ws":
            ob["transport"] = {
                "type": "ws",
                "path": node.extra.get("path") or "/",
                "headers": {"Host": node.extra.get("host") or sni},
            }
        elif t_type == "grpc":
            ob["transport"] = {
                "type": "grpc",
                "service_name": node.extra.get("service_name") or node.extra.get("serviceName") or "",
            }
        elif t_type in ("http", "h2"):
            ob["transport"] = {
                "type": "http",
                "host": [node.extra.get("host") or sni],
                "path": node.extra.get("path") or "/",
            }
        return ob

    if ntype in ("hysteria2", "hy2"):
        ob = {
            "type": "hysteria2",
            "tag": node_tag,
            "server": server,
            "server_port": port,
            "password": node.password or node.username or "",
            "tls": {
                "enabled": True,
                "server_name": node.extra.get("sni") or server,
                "insecure": bool(node.extra.get("insecure", False)),
            },
        }
        obfs_pw = node.extra.get("obfs_password") or node.extra.get("obfs-password")
        if obfs_pw:
            ob["obfs"] = {"type": "salamander", "password": obfs_pw}
        return ob

    if ntype == "trojan":
        ob = {
            "type": "trojan",
            "tag": node_tag,
            "server": server,
            "server_port": port,
            "password": node.password or node.username or "",
            "tls": {
                "enabled": True,
                "server_name": node.extra.get("sni") or server,
                "utls": {"enabled": True, "fingerprint": node.extra.get("fp") or "chrome"},
            },
        }
        if node.extra.get("insecure") or node.extra.get("allow_insecure") or node.extra.get("allowInsecure"):
            ob["tls"]["insecure"] = True
        t_type = str(node.extra.get("type", "tcp")).lower()
        if t_type == "ws":
            ob["transport"] = {
                "type": "ws",
                "path": node.extra.get("path") or "/",
                "headers": {"Host": node.extra.get("host") or server},
            }
        return ob

    if ntype == "vmess":
        aid_raw = node.extra.get("alter_id", 0)
        alter_id = int(aid_raw) if str(aid_raw).isdigit() else 0
        ob = {
            "type": "vmess",
            "tag": node_tag,
            "server": server,
            "server_port": port,
            "uuid": node.extra.get("uuid") or node.username or "",
            "security": node.extra.get("security") or "auto",
            "alter_id": alter_id,
        }
        if node.extra.get("tls"):
            ob["tls"] = {"enabled": True, "server_name": node.extra.get("sni") or server}
        t_type = str(node.extra.get("type", "tcp")).lower()
        if t_type == "ws":
            ob["transport"] = {
                "type": "ws",
                "path": node.extra.get("path") or "/",
                "headers": {"Host": node.extra.get("host") or server},
            }
        return ob

    return {"type": "socks", "tag": node_tag, "server": server, "server_port": port}


def generate_singbox_config(
    nodes: List[ProxyNode],
    current_node_tag: Optional[str] = None,
    listen_port: int = DEFAULT_LISTEN_PORT,
    api_port: int = DEFAULT_CLASH_API_PORT,
    worker_count: int = 0,
    shared_port: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Generates sing-box JSON config.
    By default worker_count=0 (1 mixed port only).
    When shared_port is provided and valid, opens an additional mixed (HTTP + SOCKS5) inbound
    on 127.0.0.1:<shared_port> routed to GLOBAL so external apps (e.g. YouTube Music client)
    can share the exact same active proxy node.
    During subscription sync pass worker_count=8 for isolated parallel egress verification.
    """
    outbound_nodes: List[Dict[str, Any]] = []
    valid_tags: List[str] = []
    seen_safe_tags: set[str] = set()
    tag_map: Dict[str, str] = {}

    for node in nodes:
        safe_tag = get_safe_node_tag(node.tag)
        if safe_tag in seen_safe_tags:
            continue
        ob = build_node_outbound(node)
        if ob is not None:
            seen_safe_tags.add(safe_tag)
            tag_map[node.tag] = safe_tag
            valid_tags.append(safe_tag)
            outbound_nodes.append(ob)

    active_tags = [
        tag_map[n.tag] for n in nodes
        if n.tag in tag_map and n.is_active and n.is_alive
    ]
    if not active_tags:
        active_tags = list(valid_tags)

    safe_current = tag_map.get(current_node_tag) if current_node_tag else None
    if safe_current and safe_current in valid_tags and safe_current not in active_tags:
        active_tags.append(safe_current)
    if not active_tags:
        active_tags = ["direct"]

    default_tag = safe_current if (safe_current and safe_current in active_tags) else active_tags[0]

    inbounds: List[Dict[str, Any]] = [
        {
            "type": "mixed",
            "tag": "mixed-in",
            "listen": "127.0.0.1",
            "listen_port": int(listen_port),
        }
    ]
    global_inbounds: List[str] = ["mixed-in"]

    if shared_port is not None and is_valid_shared_port(
        shared_port, listen_port=listen_port, api_port=api_port
    ):
        inbounds.append({
            "type": "mixed",
            "tag": "shared-in",
            "listen": "127.0.0.1",
            "listen_port": int(shared_port),
        })
        global_inbounds.append("shared-in")

    worker_selectors: List[Dict[str, Any]] = []
    worker_rules: List[Dict[str, Any]] = []

    if worker_count > 0:
        for i in range(worker_count):
            w_port = int(listen_port) + DEFAULT_WORKER_PORT_OFFSET + i
            w_in = f"worker-in-{i}"
            w_sel = f"WORKER_{i}"
            inbounds.append({
                "type": "mixed",
                "tag": w_in,
                "listen": "127.0.0.1",
                "listen_port": w_port,
            })
            worker_selectors.append({
                "type": "selector",
                "tag": w_sel,
                "outbounds": active_tags,
                "default": default_tag,
            })
            worker_rules.append({"inbound": [w_in], "outbound": w_sel})

    return {
        "log": {"level": "warn", "disabled": False},
        "inbounds": inbounds,
        "outbounds": [
            {"type": "selector", "tag": "GLOBAL", "outbounds": active_tags, "default": default_tag},
            *worker_selectors,
            *outbound_nodes,
            {"type": "direct", "tag": "direct"},
            {"type": "block", "tag": "block"},
        ],
        "route": {
            "rules": [
                *worker_rules,
                {"inbound": global_inbounds, "outbound": "GLOBAL"},
            ],
            "auto_detect_interface": True,
        },
        "experimental": {
            "clash_api": {
                "external_controller": f"127.0.0.1:{int(api_port)}",
                "secret": "",
            }
        },
    }
