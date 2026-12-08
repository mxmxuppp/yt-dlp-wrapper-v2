# -*- coding: utf-8 -*-
"""
network/subscription.py
Загрузка и парсинг списков прокси из внешних URL-подписок (Base64 / v2ray / raw links / Clash YAML / sing-box JSON).
Поддержка VLESS, Hysteria2, TUIC, Shadowsocks, Trojan, VMess, SOCKS5, HTTP.
Поддержка nested inline-dict в Clash YAML, gzip, ETag/If-Modified-Since и автоматического proxy-fallback при загрузке.
"""

from __future__ import annotations

import base64
import gzip
import json
import re
import urllib.error
import urllib.parse
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

from .models import ProxyNode
from .singbox_config import clean_reality_short_id


COUNTRY_KEYWORDS = {
    "NL": ["NL", "NETHERLANDS", "AMSTERDAM", "ГОЛЛАНДИЯ", "НИДЕРЛАНДЫ"],
    "DE": ["DE", "GERMANY", "FRANKFURT", "BERLIN", "ГЕРМАНИЯ", "ФРАНКФУРТ"],
    "US": ["US", "USA", "UNITED STATES", "AMERICA", "США", "АМЕРИКА"],
    "GB": ["GB", "UK", "UNITED KINGDOM", "LONDON", "АНГЛИЯ", "ЛОНДОН"],
    "FI": ["FI", "FINLAND", "HELSINKI", "ФИНЛЯНДИЯ"],
    "SE": ["SE", "SWEDEN", "STOCKHOLM", "ШВЕЦИЯ"],
    "FR": ["FR", "FRANCE", "PARIS", "ФРАНЦИЯ"],
    "PL": ["PL", "POLAND", "WARSAW", "ПОЛЬША"],
    "TR": ["TR", "TURKEY", "ISTANBUL", "ТУРЦИЯ"],
    "KZ": ["KZ", "KAZAKHSTAN", "ALMATY", "КАЗАХСТАН"],
    "RU": ["RU", "RUSSIA", "MOSCOW", "РОССИЯ", "МОСКВА"],
    "JP": ["JP", "JAPAN", "TOKYO", "ЯПОНИЯ"],
    "SG": ["SG", "SINGAPORE", "СИНГАПУР"],
    "CA": ["CA", "CANADA", "TORONTO", "MONTREAL", "VANCOUVER", "КАНАДА"],
    "AU": ["AU", "AUSTRALIA", "SYDNEY", "MELBOURNE", "АВСТРАЛИЯ"],
    "ES": ["ES", "SPAIN", "MADRID", "BARCELONA", "ИСПАНИЯ"],
    "IT": ["ITALY", "MILAN", "ROME", "ИТАЛИЯ", "РИМ", "МИЛАН"],
    "CH": ["CH", "SWITZERLAND", "ZURICH", "GENEVA", "ШВЕЙЦАРИЯ", "ЦЮРИХ"],
    "AT": ["AUSTRIA", "VIENNA", "АВСТРИЯ", "ВЕНА"],
    "NO": ["NORWAY", "OSLO", "НОРВЕГИЯ"],
    "UA": ["UA", "UKRAINE", "KYIV", "УКРАИНА", "КИЕВ"],
    "KR": ["KR", "KOREA", "SEOUL", "КОРЕЯ", "СЕУЛ"],
    "EE": ["EE", "ESTONIA", "TALLINN", "ЭСТОНИЯ"],
    "LV": ["LV", "LATVIA", "RIGA", "ЛАТВИЯ"],
    "LT": ["LT", "LITHUANIA", "VILNIUS", "ЛИТВА"],
    "CZ": ["CZ", "CZECH", "PRAGUE", "ЧЕХИЯ"],
    "RO": ["RO", "ROMANIA", "BUCHAREST", "РУМЫНИЯ"],
    "BG": ["BG", "BULGARIA", "SOFIA", "БОЛГАРИЯ"],
    "MD": ["MD", "MOLDOVA", "CHISINAU", "МОЛДОВА"],
    "GE": ["GE", "GEORGIA", "TBILISI", "ГРУЗИЯ"],
    "AM": ["ARMENIA", "YEREVAN", "АРМЕНИЯ"],
    "AZ": ["AZ", "AZERBAIJAN", "BAKU", "АЗЕРБАЙДЖАН"],
    "UZ": ["UZ", "UZBEKISTAN", "TASHKENT", "УЗБЕКИСТАН"],
    "IN": ["INDIA", "MUMBAI", "DELHI", "ИНДИЯ"],
    "BR": ["BR", "BRAZIL", "SAO PAULO", "БРАЗИЛИЯ"],
    "HK": ["HK", "HONG KONG", "HONGKONG", "ГОНКОНГ"],
    "TW": ["TW", "TAIWAN", "ТАЙВАНЬ"],
    "IE": ["IE", "IRELAND", "DUBLIN", "ИРЛАНДИЯ"],
}


def detect_country_from_text(text: str) -> str:
    """
    Определяет двухбуквенный код страны по названию ноды или тегу:
    - Unicode emoji-флаги (Regional Indicator Symbols U+1F1E6 - U+1F1FF).
    - Коды и ключевые слова стран на английском и русском.
    """
    if not text:
        return "XX"

    flag_match = re.findall(r"[\U0001F1E6-\U0001F1FF]{2}", text)
    if flag_match:
        first_flag = flag_match[0]
        c_code = "".join(chr(ord(c) - 0x1F1E6 + ord("A")) for c in first_flag)
        if len(c_code) == 2 and c_code.isalpha():
            return c_code

    t = text.upper()
    for code, keywords in COUNTRY_KEYWORDS.items():
        for kw in keywords:
            if len(kw) <= 3:
                if re.search(rf"(?:^|[\s_\[\(-/|]){re.escape(kw)}(?:$|[\s_\]\)-/|])", t):
                    return code
            else:
                if kw in t:
                    return code
    return "XX"


# ==========================================
# Парсинг Clash YAML/JSON профилей (без PyYAML, с поддержкой вложенных inline-словарей)
# ==========================================

def _split_top_level(s: str, sep: str = ",") -> List[str]:
    """Splits string by sep only at nesting depth 0 outside single/double quotes."""
    parts: List[str] = []
    buf: List[str] = []
    depth_brace = 0
    depth_bracket = 0
    in_quote: Optional[str] = None
    escaped = False

    for ch in s:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if in_quote:
            buf.append(ch)
            if ch == "\\" and in_quote == '"':
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
            buf.append(ch)
        elif ch == "{":
            depth_brace += 1
            buf.append(ch)
        elif ch == "}":
            depth_brace = max(0, depth_brace - 1)
            buf.append(ch)
        elif ch == "[":
            depth_bracket += 1
            buf.append(ch)
        elif ch == "]":
            depth_bracket = max(0, depth_bracket - 1)
            buf.append(ch)
        elif ch == sep and depth_brace == 0 and depth_bracket == 0:
            part = "".join(buf).strip()
            if part:
                parts.append(part)
            buf.clear()
        else:
            buf.append(ch)

    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _split_kv_top_level(entry: str) -> Optional[Tuple[str, str]]:
    """Splits 'key: value' on the first colon outside quotes/braces."""
    in_quote: Optional[str] = None
    escaped = False
    for idx, ch in enumerate(entry):
        if escaped:
            escaped = False
            continue
        if in_quote:
            if ch == "\\" and in_quote == '"':
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch == ":":
            return entry[:idx].strip(), entry[idx + 1:].strip()
    return None


def _parse_yaml_scalar(val: str) -> Any:
    val = val.strip()
    if not val:
        return ""
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        return val[1:-1]
    if val.startswith("{") and val.endswith("}"):
        return _parse_inline_dict(val)
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_yaml_scalar(item) for item in _split_top_level(inner, ",")]
    low = val.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if low in ("null", "~"):
        return None
    try:
        return int(val)
    except ValueError:
        try:
            return float(val)
        except ValueError:
            pass
    return val


def _parse_inline_dict(s: str) -> Dict[str, Any]:
    s = s.strip()
    if s.startswith("{") and s.endswith("}"):
        try:
            parsed_json = json.loads(s)
            if isinstance(parsed_json, dict):
                return parsed_json
        except Exception:
            pass
        s = s[1:-1].strip()

    d: Dict[str, Any] = {}
    for entry in _split_top_level(s, ","):
        kv = _split_kv_top_level(entry)
        if not kv:
            continue
        raw_k, raw_v = kv
        k = raw_k.strip("\"' ")
        if not k:
            continue
        d[k] = _parse_yaml_scalar(raw_v)
    return d


def _clash_dict_to_node(d: Dict[str, Any]) -> Optional[ProxyNode]:
    try:
        tag = str(d.get("name") or d.get("tag") or "").strip()
        ptype = str(d.get("type", "")).lower().strip()
        server = str(d.get("server", "")).strip("[] ")
        port_raw = d.get("port", 0)
        port = int(port_raw) if str(port_raw).isdigit() else 0

        if not tag or not server or port <= 0:
            return None

        country = detect_country_from_text(tag)
        extra: Dict[str, Any] = {}

        if ptype in ("ss", "shadowsocks"):
            method = str(d.get("cipher") or d.get("method") or "aes-256-gcm")
            password = str(d.get("password", ""))
            extra["method"] = method
            extra["password"] = password
            return ProxyNode(
                tag=tag,
                type="shadowsocks",
                server=server,
                server_port=port,
                country=country,
                password=password,
                extra=extra,
            )

        elif ptype == "vless":
            uuid = str(d.get("uuid", ""))
            flow = str(d.get("flow", ""))
            sni = str(d.get("servername") or d.get("sni") or server)
            network = str(d.get("network", "tcp")).lower()
            reality_opts = d.get("reality-opts") if isinstance(d.get("reality-opts"), dict) else {}
            ws_opts = d.get("ws-opts") if isinstance(d.get("ws-opts"), dict) else {}
            grpc_opts = d.get("grpc-opts") if isinstance(d.get("grpc-opts"), dict) else {}

            extra["uuid"] = uuid
            extra["flow"] = flow
            extra["sni"] = sni
            extra["type"] = network
            extra["security"] = "reality" if reality_opts else ("tls" if d.get("tls") else "")
            if d.get("skip-cert-verify"):
                extra["insecure"] = True
            if d.get("alpn"):
                extra["alpn"] = d["alpn"]
            if reality_opts:
                extra["public_key"] = reality_opts.get("public-key", "")
                extra["short_id"] = clean_reality_short_id(reality_opts.get("short-id", ""))
            if d.get("client-fingerprint"):
                extra["fp"] = str(d["client-fingerprint"])
            if ws_opts:
                extra["path"] = ws_opts.get("path", "/")
                headers = ws_opts.get("headers")
                if isinstance(headers, dict) and "Host" in headers:
                    extra["host"] = headers["Host"]
            if grpc_opts:
                extra["service_name"] = grpc_opts.get("grpc-service-name", "")

            return ProxyNode(
                tag=tag,
                type="vless",
                server=server,
                server_port=port,
                country=country,
                username=uuid,
                extra=extra,
            )

        elif ptype == "vmess":
            uuid = str(d.get("uuid", ""))
            aid_raw = d.get("alterId", 0)
            alter_id = int(aid_raw) if str(aid_raw).isdigit() else 0
            sni = str(d.get("servername") or d.get("sni") or server)
            network = str(d.get("network", "tcp")).lower()
            ws_opts = d.get("ws-opts") if isinstance(d.get("ws-opts"), dict) else {}
            grpc_opts = d.get("grpc-opts") if isinstance(d.get("grpc-opts"), dict) else {}

            extra["uuid"] = uuid
            extra["alter_id"] = alter_id
            extra["security"] = str(d.get("cipher") or "auto")
            extra["sni"] = sni
            extra["type"] = network
            extra["tls"] = bool(d.get("tls", False))
            if d.get("skip-cert-verify"):
                extra["insecure"] = True
            if d.get("client-fingerprint"):
                extra["fp"] = str(d["client-fingerprint"])
            if d.get("alpn"):
                extra["alpn"] = d["alpn"]
            if ws_opts:
                extra["path"] = ws_opts.get("path", "/")
                headers = ws_opts.get("headers")
                if isinstance(headers, dict) and "Host" in headers:
                    extra["host"] = headers["Host"]
            if grpc_opts:
                extra["service_name"] = grpc_opts.get("grpc-service-name", "")

            return ProxyNode(
                tag=tag,
                type="vmess",
                server=server,
                server_port=port,
                country=country,
                username=uuid,
                extra=extra,
            )

        elif ptype == "trojan":
            password = str(d.get("password", ""))
            sni = str(d.get("sni") or d.get("servername") or server)
            network = str(d.get("network", "tcp")).lower()
            ws_opts = d.get("ws-opts") if isinstance(d.get("ws-opts"), dict) else {}
            grpc_opts = d.get("grpc-opts") if isinstance(d.get("grpc-opts"), dict) else {}
            extra["sni"] = sni
            extra["type"] = network
            if d.get("skip-cert-verify"):
                extra["insecure"] = True
            if d.get("client-fingerprint"):
                extra["fp"] = str(d["client-fingerprint"])
            if d.get("alpn"):
                extra["alpn"] = d["alpn"]
            if ws_opts:
                extra["path"] = ws_opts.get("path", "/")
                headers = ws_opts.get("headers")
                if isinstance(headers, dict) and "Host" in headers:
                    extra["host"] = headers["Host"]
            if grpc_opts:
                extra["service_name"] = grpc_opts.get("grpc-service-name", "")
            return ProxyNode(
                tag=tag,
                type="trojan",
                server=server,
                server_port=port,
                country=country,
                password=password,
                extra=extra,
            )

        elif ptype in ("hysteria2", "hy2"):
            password = str(d.get("password", ""))
            sni = str(d.get("sni") or server)
            extra["sni"] = sni
            extra["insecure"] = bool(d.get("skip-cert-verify", False))
            if d.get("alpn"):
                extra["alpn"] = d["alpn"]
            obfs_pw = d.get("obfs-password") or d.get("obfs_password")
            if obfs_pw:
                extra["obfs_password"] = str(obfs_pw)
            return ProxyNode(
                tag=tag,
                type="hysteria2",
                server=server,
                server_port=port,
                country=country,
                password=password,
                extra=extra,
            )

        elif ptype == "tuic":
            uuid = str(d.get("uuid", ""))
            password = str(d.get("password", ""))
            if not uuid:
                return None
            extra["uuid"] = uuid
            extra["sni"] = str(d.get("sni") or server)
            extra["insecure"] = bool(d.get("skip-cert-verify", False))
            if d.get("congestion-controller") or d.get("congestion_control"):
                extra["congestion_control"] = str(d.get("congestion-controller") or d.get("congestion_control"))
            if d.get("alpn"):
                extra["alpn"] = d["alpn"]
            return ProxyNode(
                tag=tag,
                type="tuic",
                server=server,
                server_port=port,
                country=country,
                username=uuid,
                password=password,
                extra=extra,
            )

        elif ptype in ("socks5", "socks", "http"):
            return ProxyNode(
                tag=tag,
                type=ptype,
                server=server,
                server_port=port,
                country=country,
                username=d.get("username"),
                password=d.get("password"),
            )
    except Exception:
        pass
    return None


def parse_clash_proxies(text: str) -> List[ProxyNode]:
    """Извлекает и парсит секцию proxies из Clash YAML/JSON конфигураций."""
    nodes: List[ProxyNode] = []
    lines = text.splitlines()
    in_proxies = False
    current_item: Optional[Dict[str, Any]] = None
    dict_stack: List[Tuple[int, Dict[str, Any]]] = []

    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        if re.match(r"^proxies\s*:", stripped, re.IGNORECASE):
            in_proxies = True
            continue
        elif in_proxies and re.match(r"^[a-zA-Z0-9_-]+\s*:", raw_line) and not raw_line.startswith(" ") and not raw_line.startswith("\t"):
            if current_item:
                n = _clash_dict_to_node(current_item)
                if n:
                    nodes.append(n)
                current_item = None
            break

        if not in_proxies:
            continue

        indent = len(raw_line) - len(raw_line.lstrip())

        if stripped.startswith("- "):
            if current_item:
                n = _clash_dict_to_node(current_item)
                if n:
                    nodes.append(n)
                current_item = None
                dict_stack.clear()

            rest = stripped[2:].strip()
            if rest.startswith("{") and rest.endswith("}"):
                item_dict = _parse_inline_dict(rest)
                n = _clash_dict_to_node(item_dict)
                if n:
                    nodes.append(n)
                continue
            elif ":" in rest:
                current_item = {}
                dict_stack = [(indent, current_item)]
                k, v = rest.split(":", 1)
                k = k.strip()
                v = v.strip()
                if v:
                    current_item[k] = _parse_yaml_scalar(v)
                else:
                    sub_d: Dict[str, Any] = {}
                    current_item[k] = sub_d
                    dict_stack.append((indent + 2, sub_d))
            continue

        if current_item is not None and ":" in stripped:
            k, v = stripped.split(":", 1)
            k = k.strip()
            v = v.strip()

            while len(dict_stack) > 1 and dict_stack[-1][0] >= indent:
                dict_stack.pop()

            target_dict = dict_stack[-1][1] if dict_stack else current_item

            if not v:
                sub_d = {}
                target_dict[k] = sub_d
                dict_stack.append((indent, sub_d))
            else:
                target_dict[k] = _parse_yaml_scalar(v)

    if current_item:
        n = _clash_dict_to_node(current_item)
        if n:
            nodes.append(n)

    return nodes


# ==========================================
# Парсинг ссылок v2ray / raw URI
# ==========================================

def _is_truthy_param(val: Any) -> bool:
    return str(val or "").strip().lower() in ("1", "true", "yes")


def parse_vless_url(link: str) -> Optional[ProxyNode]:
    """Парсит ссылку vless://uuid@host:port?query#tag"""
    try:
        parsed = urllib.parse.urlparse(link)
        if parsed.scheme != "vless":
            return None

        uuid = urllib.parse.unquote(parsed.username or "")
        host = (parsed.hostname or "").strip("[]")
        port = int(parsed.port) if parsed.port else 443
        if not host or not uuid:
            return None

        tag = urllib.parse.unquote(parsed.fragment) if parsed.fragment else f"VLESS-{host}:{port}"
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        country = detect_country_from_text(tag)

        raw_sec = query.get("security", ["tls"])[0].strip().lower()
        if not raw_sec and ("pbk" not in query):
            raw_sec = "none"

        extra: Dict[str, Any] = {
            "uuid": uuid,
            "flow": query.get("flow", [""])[0],
            "sni": query.get("sni", [host])[0] or host,
            "security": raw_sec,
            "type": query.get("type", ["tcp"])[0] or "tcp",
        }

        if "pbk" in query and query["pbk"][0]:
            extra["public_key"] = query["pbk"][0]
        if "sid" in query and query["sid"][0]:
            extra["short_id"] = clean_reality_short_id(query["sid"][0])
        if "fp" in query and query["fp"][0]:
            extra["fp"] = query["fp"][0]
        if "path" in query and query["path"][0]:
            extra["path"] = query["path"][0]
        if "host" in query and query["host"][0]:
            extra["host"] = query["host"][0]
        if "serviceName" in query and query["serviceName"][0]:
            extra["service_name"] = query["serviceName"][0]
        if "alpn" in query and query["alpn"][0]:
            extra["alpn"] = query["alpn"][0]
        if _is_truthy_param(query.get("allowInsecure", ["0"])[0]) or _is_truthy_param(query.get("insecure", ["0"])[0]):
            extra["insecure"] = True

        return ProxyNode(
            tag=tag,
            type="vless",
            server=host,
            server_port=port,
            country=country,
            username=uuid,
            extra=extra,
        )
    except Exception:
        return None


def parse_ss_url(link: str) -> Optional[ProxyNode]:
    """Парсит ссылку shadowsocks: ss://BASE64@host:port#tag, ss://method:pass@host:port#tag или ss://BASE64#tag"""
    try:
        parsed = urllib.parse.urlparse(link)
        if parsed.scheme != "ss":
            return None

        tag = urllib.parse.unquote(parsed.fragment) if parsed.fragment else "Shadowsocks"
        country = detect_country_from_text(tag)

        # Вариант 1: ss://USERINFO@host:port (base64 или plain method:password)
        if parsed.hostname and parsed.username:
            if parsed.password is not None:
                method = urllib.parse.unquote(parsed.username).strip()
                pw = urllib.parse.unquote(parsed.password)
                if method:
                    return ProxyNode(
                        tag=tag,
                        type="shadowsocks",
                        server=parsed.hostname.strip("[]"),
                        server_port=parsed.port or 8388,
                        country=country,
                        password=pw,
                        extra={"method": method, "password": pw},
                    )
            b64_user = urllib.parse.unquote(parsed.username).strip()
            padded = b64_user + "=" * ((4 - len(b64_user) % 4) % 4)
            for dec_fn in (base64.urlsafe_b64decode, base64.b64decode):
                try:
                    decoded = dec_fn(padded).decode("utf-8", errors="ignore")
                    if ":" in decoded:
                        method, password = decoded.split(":", 1)
                        pw = urllib.parse.unquote(password)
                        return ProxyNode(
                            tag=tag,
                            type="shadowsocks",
                            server=parsed.hostname.strip("[]"),
                            server_port=parsed.port or 8388,
                            country=country,
                            password=pw,
                            extra={"method": method, "password": pw},
                        )
                except Exception:
                    pass

        # Вариант 2: ss://BASE64_FULL
        netloc = parsed.netloc
        if "@" not in netloc:
            if "?" in netloc:
                netloc = netloc.split("?", 1)[0]
            padded = netloc + "=" * ((4 - len(netloc) % 4) % 4)
            for dec_fn in (base64.urlsafe_b64decode, base64.b64decode):
                try:
                    decoded = dec_fn(padded).decode("utf-8", errors="ignore")
                    if "@" in decoded:
                        user_part, host_part = decoded.split("@", 1)
                        if "?" in host_part:
                            host_part = host_part.split("?", 1)[0]
                        if ":" in user_part and ":" in host_part:
                            method, password = user_part.split(":", 1)
                            host, port_str = host_part.rsplit(":", 1)
                            if port_str.isdigit():
                                pw = urllib.parse.unquote(password)
                                return ProxyNode(
                                    tag=tag,
                                    type="shadowsocks",
                                    server=host.strip("[]"),
                                    server_port=int(port_str),
                                    country=country,
                                    password=pw,
                                    extra={"method": method, "password": pw},
                                )
                except Exception:
                    pass
    except Exception:
        pass
    return None


def parse_trojan_url(link: str) -> Optional[ProxyNode]:
    """Парсит ссылку trojan://password@host:port?query#tag"""
    try:
        parsed = urllib.parse.urlparse(link)
        if parsed.scheme != "trojan":
            return None

        password = urllib.parse.unquote(parsed.username or "")
        host = (parsed.hostname or "").strip("[]")
        port = int(parsed.port) if parsed.port else 443
        if not host:
            return None

        tag = urllib.parse.unquote(parsed.fragment) if parsed.fragment else f"Trojan-{host}:{port}"
        query = urllib.parse.parse_qs(parsed.query)
        country = detect_country_from_text(tag)

        is_insecure = _is_truthy_param(query.get("allowInsecure", ["0"])[0]) or _is_truthy_param(
            query.get("insecure", ["0"])[0]
        )

        extra: Dict[str, Any] = {
            "sni": query.get("sni", [host])[0] or host,
            "type": query.get("type", ["tcp"])[0],
            "path": query.get("path", ["/"])[0],
            "host": query.get("host", [""])[0],
            "fp": query.get("fp", ["chrome"])[0],
            "insecure": is_insecure,
        }
        if "serviceName" in query:
            extra["service_name"] = query["serviceName"][0]
        if "alpn" in query:
            extra["alpn"] = query["alpn"][0]

        return ProxyNode(
            tag=tag,
            type="trojan",
            server=host,
            server_port=port,
            country=country,
            password=password,
            extra=extra,
        )
    except Exception:
        return None


def parse_hysteria2_url(link: str) -> Optional[ProxyNode]:
    """Парсит ссылку hysteria2://pass@host:port/?query#tag или hy2://"""
    try:
        parsed = urllib.parse.urlparse(link)
        if parsed.scheme not in ("hysteria2", "hy2"):
            return None

        password = urllib.parse.unquote(parsed.username or parsed.password or "")
        host = (parsed.hostname or "").strip("[]")
        port = int(parsed.port) if parsed.port else 443
        if not host:
            return None

        tag = urllib.parse.unquote(parsed.fragment) if parsed.fragment else f"Hysteria2-{host}:{port}"
        query = urllib.parse.parse_qs(parsed.query)
        country = detect_country_from_text(tag)

        is_insecure = _is_truthy_param(query.get("insecure", ["0"])[0]) or _is_truthy_param(
            query.get("allowInsecure", ["0"])[0]
        )
        extra: Dict[str, Any] = {
            "sni": query.get("sni", [host])[0] or host,
            "insecure": is_insecure,
            "obfs": query.get("obfs", [""])[0],
            "obfs_password": query.get("obfs-password", [""])[0] or query.get("obfs_password", [""])[0],
        }
        if "alpn" in query:
            extra["alpn"] = query["alpn"][0]

        return ProxyNode(
            tag=tag,
            type="hysteria2",
            server=host,
            server_port=port,
            country=country,
            password=password,
            extra=extra,
        )
    except Exception:
        return None


def parse_tuic_url(link: str) -> Optional[ProxyNode]:
    """Парсит ссылку tuic://uuid:password@host:port?query#tag"""
    try:
        parsed = urllib.parse.urlparse(link)
        if parsed.scheme != "tuic":
            return None

        uuid = urllib.parse.unquote(parsed.username or "")
        password = urllib.parse.unquote(parsed.password or "")
        host = (parsed.hostname or "").strip("[]")
        port = int(parsed.port) if parsed.port else 443
        if not host or not uuid:
            return None

        tag = urllib.parse.unquote(parsed.fragment) if parsed.fragment else f"TUIC-{host}:{port}"
        query = urllib.parse.parse_qs(parsed.query)
        country = detect_country_from_text(tag)

        extra: Dict[str, Any] = {
            "uuid": uuid,
            "sni": query.get("sni", [host])[0] or host,
            "congestion_control": query.get("congestion_control", ["bbr"])[0],
            "insecure": _is_truthy_param(query.get("allow_insecure", ["0"])[0])
            or _is_truthy_param(query.get("insecure", ["0"])[0]),
        }
        if "alpn" in query:
            extra["alpn"] = query["alpn"][0]

        return ProxyNode(
            tag=tag,
            type="tuic",
            server=host,
            server_port=port,
            country=country,
            username=uuid,
            password=password,
            extra=extra,
        )
    except Exception:
        return None


def parse_vmess_url(link: str) -> Optional[ProxyNode]:
    """Парсит ссылку vmess://BASE64"""
    try:
        if not link.startswith("vmess://"):
            return None
        raw = link[8:].strip()
        if "#" in raw:
            raw, frag = raw.split("#", 1)
        else:
            frag = ""

        clean_raw = re.sub(r"[\s\r\n]+", "", raw)
        padded = clean_raw + "=" * ((4 - len(clean_raw) % 4) % 4)

        decoded = ""
        for dec_fn in (base64.urlsafe_b64decode, base64.b64decode):
            try:
                decoded = dec_fn(padded).decode("utf-8", errors="ignore")
                if decoded.startswith("{") and decoded.endswith("}"):
                    break
            except Exception:
                pass

        if decoded.startswith("{") and decoded.endswith("}"):
            j = json.loads(decoded)
            server = str(j.get("add", "")).strip("[] ")
            port_raw = j.get("port", 443)
            port = int(port_raw) if str(port_raw).isdigit() else 443
            if not server or port <= 0:
                return None

            aid_raw = j.get("aid", 0)
            alter_id = int(aid_raw) if str(aid_raw).isdigit() else 0
            host_hdr = str(j.get("host") or "").strip()
            sni = str(j.get("sni") or host_hdr or server)

            extra: Dict[str, Any] = {
                "uuid": str(j.get("id", "")),
                "alter_id": alter_id,
                "security": str(j.get("scy", "auto")),
                "type": str(j.get("net", "tcp")),
                "tls": bool(
                    str(j.get("tls", "")).strip().lower() in ("tls", "true", "1")
                    or j.get("tls") is True
                    or j.get("tls") == 1
                ),
                "sni": sni,
                "path": str(j.get("path", "/")),
            }
            if host_hdr:
                extra["host"] = host_hdr
            if j.get("fp"):
                extra["fp"] = str(j["fp"])
            if j.get("alpn"):
                extra["alpn"] = j["alpn"]
            if _is_truthy_param(j.get("allowInsecure")) or _is_truthy_param(j.get("insecure")):
                extra["insecure"] = True
            if str(j.get("net", "")).lower() == "grpc" and j.get("path"):
                extra["service_name"] = str(j["path"])

            tag = urllib.parse.unquote(str(frag or j.get("ps") or f"VMess-{server}:{port}"))
            country = detect_country_from_text(tag)
            return ProxyNode(
                tag=tag,
                type="vmess",
                server=server,
                server_port=port,
                country=country,
                username=str(j.get("id", "")),
                extra=extra,
            )
    except Exception:
        pass
    return None


def parse_socks_url(link: str) -> Optional[ProxyNode]:
    """Парсит ссылку socks5://user:pass@host:port#tag или socks:// или http://"""
    try:
        parsed = urllib.parse.urlparse(link)
        if parsed.scheme not in ("socks", "socks5", "http"):
            return None

        host = (parsed.hostname or "").strip("[]")
        port = int(parsed.port) if parsed.port else (1080 if "socks" in parsed.scheme else 8080)
        if not host:
            return None

        tag = urllib.parse.unquote(parsed.fragment) if parsed.fragment else f"{parsed.scheme.upper()}-{host}:{port}"
        country = detect_country_from_text(tag)

        return ProxyNode(
            tag=tag,
            type=parsed.scheme,
            server=host,
            server_port=port,
            country=country,
            username=parsed.username,
            password=parsed.password,
        )
    except Exception:
        return None


def parse_proxy_link(link: str) -> Optional[ProxyNode]:
    """Универсальный парсер строки-ссылки любого поддерживаемого протокола."""
    l = link.strip()
    if not l or "://" not in l:
        return None

    scheme = l.split("://")[0].lower()
    if scheme == "vless":
        return parse_vless_url(l)
    if scheme == "ss":
        return parse_ss_url(l)
    if scheme == "trojan":
        return parse_trojan_url(l)
    if scheme in ("hysteria2", "hy2"):
        return parse_hysteria2_url(l)
    if scheme == "tuic":
        return parse_tuic_url(l)
    if scheme == "vmess":
        return parse_vmess_url(l)
    if scheme in ("socks", "socks5", "http"):
        return parse_socks_url(l)
    return None


NESTED_SUB_BOUNDARY = "\n# --- NESTED_SUB_BOUNDARY ---\n"
_PROXY_SCHEMES_PREFIXES = (
    "vless://", "vmess://", "ss://", "socks://", "socks5://", "trojan://", "hysteria2://", "hy2://", "tuic://"
)


def _decode_base64_subscription(text: str) -> Optional[str]:
    """
    Decodes Base64-encoded subscription payloads, including Hiddify/v2rayN profiles
    where #profile-title / #subscription-userinfo comment headers precede the Base64 body.
    """
    if not text:
        return None
    body_lines = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if not body_lines:
        return None
    clean_b64 = re.sub(r"[\s\r\n]+", "", "".join(body_lines))
    if len(clean_b64) <= 16 or not re.match(r"^[A-Za-z0-9+/=_-]+$", clean_b64):
        return None
    padded = clean_b64 + "=" * ((4 - len(clean_b64) % 4) % 4)
    for decode_fn in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            decoded = decode_fn(padded).decode("utf-8", errors="replace").strip()
            if (
                "://" in decoded
                or re.search(r"^proxies\s*:", decoded, re.MULTILINE | re.IGNORECASE)
                or '"outbounds"' in decoded
            ):
                return decoded
        except Exception:
            pass
    return None


def _is_nested_subscription_url(line: str) -> Optional[str]:
    """
    Returns defragged URL if line is a standalone http(s):// nested subscription link
    (excluding # comments and http://user:pass@host:port / bare http://host:port proxy links).
    """
    s = line.strip()
    if not s or s.startswith("#") or any(ch.isspace() for ch in s):
        return None
    low = s.lower()
    if not (low.startswith("https://") or low.startswith("http://")):
        return None
    try:
        clean_url, _ = urllib.parse.urldefrag(s)
        parsed = urllib.parse.urlparse(clean_url)
    except Exception:
        return None
    if not parsed.hostname:
        return None
    if parsed.scheme == "http":
        if parsed.username or parsed.password:
            return None
        if not parsed.query and parsed.path in ("", "/"):
            return None
    return clean_url


def _extract_nested_subscription_urls(text: str) -> Tuple[List[str], str]:
    """Splits subscription text into (deduplicated nested http(s) URLs, remaining text)."""
    urls: List[str] = []
    seen: set[str] = set()
    kept_lines: List[str] = []
    for raw_line in text.splitlines():
        nested = _is_nested_subscription_url(raw_line)
        if nested:
            if nested not in seen:
                seen.add(nested)
                urls.append(nested)
        else:
            kept_lines.append(raw_line)
    return urls, "\n".join(kept_lines).strip()


def _decompress_http_body(raw: bytes, content_encoding: str) -> bytes:
    enc = (content_encoding or "").lower().strip()
    if "gzip" in enc:
        try:
            return gzip.decompress(raw)
        except Exception:
            return raw
    if "deflate" in enc:
        try:
            return zlib.decompress(raw)
        except Exception:
            try:
                return zlib.decompress(raw, -zlib.MAX_WBITS)
            except Exception:
                return raw
    return raw


def _fetch_single_url_with_meta(
    url: str,
    timeout: float = 12.0,
    proxy_url: Optional[str] = None,
    etag: str = "",
    last_modified: str = "",
) -> Tuple[str, Dict[str, Any]]:
    """
    Fetches a single subscription URL (stripping #fragment) with gzip, conditional headers,
    and automatic fallback through proxy_url when direct fetch fails.
    """
    clean_url, _ = urllib.parse.urldefrag(url.strip())
    headers: Dict[str, str] = {
        "User-Agent": "sing-box/1.14.0",
        "Accept": "*/*",
        "Accept-Encoding": "gzip, deflate",
    }
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    attempts: List[Optional[str]] = [None, proxy_url] if proxy_url else [None]
    last_err: Optional[Exception] = None
    raw = b""
    resp_meta: Dict[str, Any] = {"not_modified": False, "etag": etag, "last_modified": last_modified}

    for px in attempts:
        req = urllib.request.Request(clean_url, headers=headers)
        try:
            if px is None:
                # Direct request: use urllib.request.urlopen directly so monkeypatches in tests work cleanly
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read()
                    resp_hdrs = getattr(resp, "headers", None)
                    if resp_hdrs is not None:
                        raw = _decompress_http_body(raw, resp_hdrs.get("Content-Encoding", ""))
                        resp_meta["etag"] = str(resp_hdrs.get("ETag") or etag or "")
                        resp_meta["last_modified"] = str(resp_hdrs.get("Last-Modified") or last_modified or "")
                last_err = None
                break
            else:
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({"http": px, "https": px})
                )
                with opener.open(req, timeout=timeout) as resp:
                    raw = resp.read()
                    resp_hdrs = getattr(resp, "headers", None)
                    if resp_hdrs is not None:
                        raw = _decompress_http_body(raw, resp_hdrs.get("Content-Encoding", ""))
                        resp_meta["etag"] = str(resp_hdrs.get("ETag") or etag or "")
                        resp_meta["last_modified"] = str(resp_hdrs.get("Last-Modified") or last_modified or "")
                last_err = None
                break
        except urllib.error.HTTPError as e:
            if e.code == 304:
                resp_meta["not_modified"] = True
                return "", resp_meta
            last_err = e
        except Exception as e:
            last_err = e

    if last_err is not None:
        raise last_err

    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return "", resp_meta

    if re.search(r"^proxies\s*:", text, re.MULTILINE | re.IGNORECASE) or any(
        text.startswith(p) for p in _PROXY_SCHEMES_PREFIXES
    ):
        return text, resp_meta

    decoded = _decode_base64_subscription(text)
    return (decoded if decoded is not None else text), resp_meta


def _fetch_single_url_text(url: str, timeout: float = 12.0, proxy_url: Optional[str] = None) -> str:
    text, _ = _fetch_single_url_with_meta(url, timeout=timeout, proxy_url=proxy_url)
    return text


def resolve_nested_subscriptions(
    text: str,
    timeout: float = 12.0,
    max_depth: int = 3,
    max_sub_urls: int = 32,
    proxy_url: Optional[str] = None,
    _visited: Optional[set[str]] = None,
    _depth: int = 0,
) -> str:
    """
    Expands nested http(s):// subscription links inside a profile (e.g. Hiddify meta-configs
    containing #profile-title headers and multiple sub_*.txt Base64/YAML/JSON URLs).
    Fetches nested links in parallel with cycle detection and per-link fault tolerance.
    """
    if not text:
        return ""

    decoded = _decode_base64_subscription(text)
    work_text = decoded if decoded is not None else text

    nested_urls, remaining = _extract_nested_subscription_urls(work_text)
    if not nested_urls or _depth >= max_depth:
        return work_text

    visited = _visited if _visited is not None else set()
    to_fetch: List[str] = []
    for u in nested_urls:
        if u not in visited and len(visited) + len(to_fetch) < max_sub_urls:
            to_fetch.append(u)
            visited.add(u)

    if not to_fetch:
        return remaining

    def _fetch_child(child_url: str) -> str:
        try:
            child_text = _fetch_single_url_text(child_url, timeout=timeout, proxy_url=proxy_url)
            if not child_text:
                return ""
            return resolve_nested_subscriptions(
                child_text,
                timeout=timeout,
                max_depth=max_depth,
                max_sub_urls=max_sub_urls,
                proxy_url=proxy_url,
                _visited=visited,
                _depth=_depth + 1,
            )
        except Exception:
            return ""

    parts: List[str] = []
    if remaining and any(
        l.strip() and not l.strip().startswith("#") for l in remaining.splitlines()
    ):
        parts.append(remaining)

    with ThreadPoolExecutor(max_workers=min(8, len(to_fetch))) as ex:
        for chunk in ex.map(_fetch_child, to_fetch):
            if chunk and chunk.strip():
                parts.append(chunk.strip())

    if not parts:
        return remaining
    if len(parts) == 1:
        return parts[0]
    return NESTED_SUB_BOUNDARY.join(parts)


def fetch_subscription_with_meta(
    url: str,
    timeout: float = 12.0,
    max_depth: int = 3,
    max_sub_urls: int = 32,
    proxy_url: Optional[str] = None,
    etag: str = "",
    last_modified: str = "",
) -> Tuple[str, Dict[str, Any]]:
    """Fetches subscription text plus ETag/Last-Modified/not_modified metadata."""
    clean_url, _ = urllib.parse.urldefrag(url.strip())
    root_text, meta = _fetch_single_url_with_meta(
        clean_url,
        timeout=timeout,
        proxy_url=proxy_url,
        etag=etag,
        last_modified=last_modified,
    )
    if meta.get("not_modified") or not root_text:
        return "", meta
    expanded = resolve_nested_subscriptions(
        root_text,
        timeout=timeout,
        max_depth=max_depth,
        max_sub_urls=max_sub_urls,
        proxy_url=proxy_url,
        _visited={clean_url},
        _depth=0,
    )
    return expanded, meta


def fetch_subscription_text(
    url: str,
    timeout: float = 12.0,
    max_depth: int = 3,
    max_sub_urls: int = 32,
    proxy_url: Optional[str] = None,
) -> str:
    """
    Загружает содержимое по URL подписки с поддержкой:
    - URL с #fragment, Base64 (включая с #profile-title), Clash YAML, sing-box JSON,
    - вложенных профилей и fallback через локальный прокси при недоступности прямого канала.
    """
    text, _ = fetch_subscription_with_meta(
        url,
        timeout=timeout,
        max_depth=max_depth,
        max_sub_urls=max_sub_urls,
        proxy_url=proxy_url,
    )
    return text


def parse_singbox_json(text: str) -> List[ProxyNode]:
    """
    Парсит JSON-конфигурацию sing-box с массивом outbounds:
    vless, shadowsocks, trojan, vmess, hysteria2, tuic, socks, http.
    """
    nodes: List[ProxyNode] = []
    clean = text.strip()
    if not (clean.startswith("{") and clean.endswith("}")):
        return []
    try:
        data = json.loads(clean)
    except Exception:
        return []

    outbounds = data.get("outbounds")
    if not isinstance(outbounds, list):
        return []

    for ob in outbounds:
        if not isinstance(ob, dict):
            continue
        ob_type = str(ob.get("type", "")).lower().strip()
        if ob_type in ("direct", "block", "dns", "selector", "urltest", "mixed"):
            continue

        tag = str(ob.get("tag") or "").strip()
        server = str(ob.get("server") or "").strip("[] ")
        port = int(ob.get("server_port") or 0)
        if not tag:
            tag = f"{ob_type.upper()}-{server}:{port}"
        if not server or port <= 0:
            continue

        country = detect_country_from_text(tag)
        extra: Dict[str, Any] = {}

        def _extract_transport(tr_obj: Any) -> None:
            if not isinstance(tr_obj, dict):
                return
            tr_type = str(tr_obj.get("type", "")).lower()
            extra["type"] = tr_type
            if tr_type == "ws":
                extra["path"] = tr_obj.get("path", "/")
                headers = tr_obj.get("headers")
                if isinstance(headers, dict) and "Host" in headers:
                    extra["host"] = headers["Host"]
            elif tr_type == "grpc":
                extra["service_name"] = tr_obj.get("service_name") or ""
            elif tr_type in ("http", "h2"):
                extra["path"] = tr_obj.get("path", "/")
                hosts = tr_obj.get("host")
                if isinstance(hosts, list) and hosts:
                    extra["host"] = hosts[0]
            elif tr_type == "httpupgrade":
                extra["path"] = tr_obj.get("path", "/")
                if tr_obj.get("host"):
                    extra["host"] = str(tr_obj["host"])

        if ob_type in ("shadowsocks", "ss"):
            method = str(ob.get("method") or "aes-256-gcm")
            password = str(ob.get("password") or "")
            extra["method"] = method
            extra["password"] = password
            nodes.append(ProxyNode(
                tag=tag, type="shadowsocks", server=server, server_port=port,
                country=country, password=password, extra=extra,
            ))
        elif ob_type == "vless":
            uuid = str(ob.get("uuid") or "")
            extra["uuid"] = uuid
            extra["flow"] = str(ob.get("flow") or "")
            tls = ob.get("tls") if isinstance(ob.get("tls"), dict) else {}
            if tls:
                extra["sni"] = tls.get("server_name") or server
                if tls.get("insecure"):
                    extra["insecure"] = True
                if tls.get("alpn"):
                    extra["alpn"] = tls["alpn"]
                reality = tls.get("reality") if isinstance(tls.get("reality"), dict) else {}
                if reality and reality.get("enabled"):
                    extra["security"] = "reality"
                    extra["public_key"] = reality.get("public_key") or reality.get("pbk") or ""
                    extra["short_id"] = clean_reality_short_id(reality.get("short_id") or reality.get("sid") or "")
                elif tls.get("enabled"):
                    extra["security"] = "tls"
                utls = tls.get("utls") if isinstance(tls.get("utls"), dict) else {}
                if utls:
                    extra["fp"] = utls.get("fingerprint") or "chrome"
            _extract_transport(ob.get("transport"))
            nodes.append(ProxyNode(
                tag=tag, type="vless", server=server, server_port=port,
                country=country, username=uuid, extra=extra,
            ))
        elif ob_type == "trojan":
            password = str(ob.get("password") or "")
            tls = ob.get("tls") if isinstance(ob.get("tls"), dict) else {}
            if tls:
                extra["sni"] = tls.get("server_name") or server
                if tls.get("insecure"):
                    extra["insecure"] = True
                if tls.get("alpn"):
                    extra["alpn"] = tls["alpn"]
                utls = tls.get("utls") if isinstance(tls.get("utls"), dict) else {}
                if utls:
                    extra["fp"] = utls.get("fingerprint") or "chrome"
            _extract_transport(ob.get("transport"))
            nodes.append(ProxyNode(
                tag=tag, type="trojan", server=server, server_port=port,
                country=country, password=password, extra=extra,
            ))
        elif ob_type in ("hysteria2", "hy2"):
            password = str(ob.get("password") or "")
            tls = ob.get("tls") if isinstance(ob.get("tls"), dict) else {}
            if tls:
                extra["sni"] = tls.get("server_name") or server
                if tls.get("insecure"):
                    extra["insecure"] = True
                if tls.get("alpn"):
                    extra["alpn"] = tls["alpn"]
            obfs = ob.get("obfs") if isinstance(ob.get("obfs"), dict) else {}
            if obfs:
                extra["obfs_password"] = obfs.get("password") or ""
            nodes.append(ProxyNode(
                tag=tag, type="hysteria2", server=server, server_port=port,
                country=country, password=password, extra=extra,
            ))
        elif ob_type == "tuic":
            uuid = str(ob.get("uuid") or "")
            password = str(ob.get("password") or "")
            if not uuid:
                continue
            extra["uuid"] = uuid
            if ob.get("congestion_control"):
                extra["congestion_control"] = str(ob["congestion_control"])
            tls = ob.get("tls") if isinstance(ob.get("tls"), dict) else {}
            if tls:
                extra["sni"] = tls.get("server_name") or server
                if tls.get("insecure"):
                    extra["insecure"] = True
                if tls.get("alpn"):
                    extra["alpn"] = tls["alpn"]
            nodes.append(ProxyNode(
                tag=tag, type="tuic", server=server, server_port=port,
                country=country, username=uuid, password=password, extra=extra,
            ))
        elif ob_type == "vmess":
            uuid = str(ob.get("uuid") or "")
            alter_id = int(ob.get("alter_id") or 0)
            extra["uuid"] = uuid
            extra["alter_id"] = alter_id
            extra["security"] = ob.get("security", "auto")
            tls = ob.get("tls") if isinstance(ob.get("tls"), dict) else {}
            if tls and tls.get("enabled", True):
                extra["tls"] = True
                extra["sni"] = tls.get("server_name") or server
                if tls.get("insecure"):
                    extra["insecure"] = True
                if tls.get("alpn"):
                    extra["alpn"] = tls["alpn"]
                utls = tls.get("utls") if isinstance(tls.get("utls"), dict) else {}
                if utls:
                    extra["fp"] = utls.get("fingerprint") or "chrome"
            _extract_transport(ob.get("transport"))
            nodes.append(ProxyNode(
                tag=tag, type="vmess", server=server, server_port=port,
                country=country, username=uuid, extra=extra,
            ))
        elif ob_type in ("socks", "socks5"):
            nodes.append(ProxyNode(
                tag=tag, type="socks5", server=server, server_port=port,
                country=country, username=ob.get("username"), password=ob.get("password"),
            ))
        elif ob_type == "http":
            nodes.append(ProxyNode(
                tag=tag, type="http", server=server, server_port=port,
                country=country, username=ob.get("username"), password=ob.get("password"),
            ))
    return nodes


def extract_nodes_from_dirty_text(text: str) -> List[ProxyNode]:
    """
    Извлекает валидные прокси-ноды из произвольного текста (дампы Telegram, Markdown, комментарии, Base64).
    """
    nodes: List[ProxyNode] = []
    if not text:
        return nodes

    sb_nodes = parse_singbox_json(text)
    if sb_nodes:
        return sb_nodes

    if re.search(r"^proxies\s*:", text, re.MULTILINE | re.IGNORECASE):
        clash_nodes = parse_clash_proxies(text)
        if clash_nodes:
            return clash_nodes

    uri_pattern = re.compile(
        r"(?i)\b(?:trojan|vless|vmess|ss|hysteria2|hy2|tuic|socks5|socks|http)://[^\s\"'<>`]+",
        re.MULTILINE,
    )
    matches = uri_pattern.findall(text)

    for m in matches:
        m_clean = m.strip("()[]{},.;\"'")
        scheme = m_clean.split("://", 1)[0].lower()

        if scheme == "http":
            try:
                parsed = urllib.parse.urlparse(m_clean)
                if not parsed.port and not parsed.username:
                    continue
            except Exception:
                continue

        node = parse_proxy_link(m_clean)
        if node and node.server and node.server_port > 0:
            nodes.append(node)

    for line in text.splitlines():
        line_s = line.strip()
        if len(line_s) >= 32 and re.match(r"^[A-Za-z0-9+/=_-]+$", line_s):
            padded = line_s + "=" * ((4 - len(line_s) % 4) % 4)
            for dec_fn in (base64.b64decode, base64.urlsafe_b64decode):
                try:
                    dec = dec_fn(padded).decode("utf-8", errors="ignore").strip()
                    if "://" in dec:
                        for sub_m in uri_pattern.findall(dec):
                            sub_node = parse_proxy_link(sub_m.strip("()[]{},.;\"'"))
                            if sub_node and sub_node.server and sub_node.server_port > 0:
                                nodes.append(sub_node)
                        break
                except Exception:
                    pass

    return nodes


def deduplicate_nodes(nodes: List[ProxyNode]) -> List[ProxyNode]:
    """Removes duplicate proxy endpoints BEFORE sing-box startup and ensures unique tags."""
    out: List[ProxyNode] = []
    seen_endpoints: set[str] = set()
    seen_tags: set[str] = set()
    for node in nodes:
        if not (node.server and node.server_port > 0):
            continue
        ep = node.endpoint_key
        if ep in seen_endpoints:
            continue
        seen_endpoints.add(ep)
        base_tag = node.tag or f"{node.type.upper()}-{node.server}:{node.server_port}"
        tag = base_tag
        idx = 1
        while tag in seen_tags:
            tag = f"{base_tag}-{idx}"
            idx += 1
        node.tag = tag
        seen_tags.add(tag)
        out.append(node)
    return out


def parse_nodes_universal(
    content: str,
    lookup_geoip: bool = False,  # kept only for call-site backward compatibility; egress GeoIP runs via sing-box
) -> List[ProxyNode]:
    """
    Единый фасад универсального парсинга подписок и списков нод:
    1. Склеенные части вложенных подписок.
    2. sing-box JSON (outbounds).
    3. Clash YAML (proxies:).
    4. Base64 (включая с #profile-title комментариями).
    5. «Грязный» текст / URI строки.
    Затем удаляет дубликаты endpoints и конфликты тегов.
    """
    del lookup_geoip
    nodes: List[ProxyNode] = []
    clean = content.strip()
    if not clean:
        return []

    if NESTED_SUB_BOUNDARY.strip() in clean:
        for part in clean.split(NESTED_SUB_BOUNDARY.strip()):
            part_s = part.strip()
            if part_s:
                nodes.extend(parse_nodes_universal(part_s))
    else:
        if clean.startswith("{") and "outbounds" in clean:
            nodes = parse_singbox_json(clean)

        if not nodes and re.search(r"^proxies\s*:", clean, re.MULTILINE | re.IGNORECASE):
            nodes = parse_clash_proxies(clean)

        if not nodes:
            decoded_b64 = _decode_base64_subscription(clean)
            if decoded_b64:
                nodes = parse_nodes_universal(decoded_b64)

        if not nodes:
            nodes = extract_nodes_from_dirty_text(clean)

        if not nodes:
            for line in clean.splitlines():
                line_s = line.strip()
                if not line_s or line_s.startswith("#"):
                    continue
                n = parse_proxy_link(line_s)
                if n and n.server and n.server_port > 0:
                    nodes.append(n)

    if not nodes:
        return []

    return deduplicate_nodes(nodes)
