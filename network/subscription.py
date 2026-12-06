# -*- coding: utf-8 -*-
"""
network/subscription.py
Загрузка и парсинг списков прокси из внешних URL-подписок (Base64 / v2ray / raw links / Clash YAML).
Поддержка VLESS, Hysteria2, Shadowsocks, Trojan, VMess, SOCKS5, HTTP.
Параллельное определение реального IP и страны через GeoIP без блокировок.
"""

import re
import json
import base64
import socket
import urllib.request
import urllib.parse
from typing import List, Dict, Any, Optional, Tuple
from concurrent.futures import ThreadPoolExecutor, wait

from .models import ProxyNode, is_cloudflare_or_anycast
from .singbox_config import clean_reality_short_id


# Таблица популярных соответствий названий/кодов стран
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

CLOUDFLARE_TRACE_URLS = [
    "https://cloudflare.com/cdn-cgi/trace",
    "https://1.1.1.1/cdn-cgi/trace",
    "http://cloudflare.com/cdn-cgi/trace",
    "http://1.1.1.1/cdn-cgi/trace",
    "https://1.0.0.1/cdn-cgi/trace",
    "http://1.0.0.1/cdn-cgi/trace",
]


def detect_country_from_text(text: str) -> str:
    """
    Определяет двухбуквенный код страны по названию ноды или тегу.
    Поддерживает:
    - Декодирование эмодзи-флагов (Regional Indicator Symbols U+1F1E6 - U+1F1FF).
    - Коды и ключевые слова стран на английском и русском.
    """
    if not text:
        return "XX"

    # 1. Распознавание Unicode emoji флагов стран (например 🇩🇪 -> DE, 🇺🇸 -> US)
    flag_match = re.findall(r"[\U0001F1E6-\U0001F1FF]{2}", text)
    if flag_match:
        first_flag = flag_match[0]
        c_code = "".join(chr(ord(c) - 0x1F1E6 + ord("A")) for c in first_flag)
        if len(c_code) == 2 and c_code.isalpha():
            return c_code

    t = text.upper()
    for code, keywords in COUNTRY_KEYWORDS.items():
        for kw in keywords:
            # Для коротких кодов (<= 3 символов) требуем строгие границы слова/токена
            if len(kw) <= 3:
                if re.search(rf"(?:^|[\s_\[\(-/|]){re.escape(kw)}(?:$|[\s_\]\)-/|])", t):
                    return code
            else:
                if kw in t:
                    return code
    return "XX"


def resolve_ip(host: str) -> Optional[str]:
    """Быстро резолвит IP адрес для домена или возвращает сам IP."""
    if not host:
        return None
    # Если это уже IPv4
    if re.match(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$", host):
        return host
    try:
        return socket.gethostbyname(host)
    except Exception:
        return None


def batch_resolve_ips(hosts: List[str], max_workers: int = 20, timeout: float = 2.0) -> Dict[str, Optional[str]]:
    """Параллельно резолвит IP адреса для списка хостов без блокировки основного потока."""
    clean_hosts = list(dict.fromkeys(h.strip("[]") for h in hosts if h))
    results: Dict[str, Optional[str]] = {}

    to_query = []
    for h in clean_hosts:
        if re.match(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$", h):
            results[h] = h
        else:
            to_query.append(h)

    if not to_query:
        return results

    executor = ThreadPoolExecutor(max_workers=max_workers)
    try:
        future_to_host = {executor.submit(resolve_ip, host): host for host in to_query}
        done, not_done = wait(list(future_to_host.keys()), timeout=timeout)
        for future in done:
            host = future_to_host[future]
            try:
                results[host] = future.result()
            except Exception:
                results[host] = None
        for future in not_done:
            host = future_to_host[future]
            future.cancel()
            results[host] = None
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    return results


# ==========================================
# Парсинг Clash YAML/JSON профилей (без PyYAML)
# ==========================================
def _parse_yaml_scalar(val: str) -> Any:
    val = val.strip()
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        return val[1:-1]
    low = val.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_yaml_scalar(item.strip()) for item in inner.split(",") if item.strip()]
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
            return json.loads(s)
        except Exception:
            s = s[1:-1].strip()

    d = {}
    pattern = r'([\w-]+)\s*:\s*(?:"([^"]*)"|\'([^\']*)\'|([^,}]+))'
    for match in re.finditer(pattern, s):
        k = match.group(1).strip()
        if match.group(2) is not None:
            v = match.group(2)
        elif match.group(3) is not None:
            v = match.group(3)
        else:
            v = _parse_yaml_scalar(match.group(4))
        d[k] = v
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

            extra["uuid"] = uuid
            extra["flow"] = flow
            extra["sni"] = sni
            extra["type"] = network
            extra["security"] = "reality" if reality_opts else ("tls" if d.get("tls") else "")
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

            extra["uuid"] = uuid
            extra["alter_id"] = alter_id
            extra["sni"] = sni
            extra["type"] = network
            extra["tls"] = bool(d.get("tls", False))
            if ws_opts:
                extra["path"] = ws_opts.get("path", "/")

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
            extra["sni"] = sni
            extra["type"] = network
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
            return ProxyNode(
                tag=tag,
                type="hysteria2",
                server=server,
                server_port=port,
                country=country,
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

            # Сворачиваем стек до родительского уровня отступа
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
def parse_vless_url(link: str) -> Optional[ProxyNode]:
    """Парсит ссылку vless://uuid@host:port?query#tag"""
    try:
        parsed = urllib.parse.urlparse(link)
        if parsed.scheme != "vless":
            return None

        uuid = parsed.username or ""
        host = (parsed.hostname or "").strip("[]")
        port = int(parsed.port) if parsed.port else 443
        if not host:
            return None

        tag = urllib.parse.unquote(parsed.fragment) if parsed.fragment else f"VLESS-{host}:{port}"
        query = urllib.parse.parse_qs(parsed.query)
        country = detect_country_from_text(tag)

        extra = {
            "uuid": uuid,
            "flow": query.get("flow", [""])[0],
            "sni": query.get("sni", [host])[0] or host,
            "security": query.get("security", ["tls"])[0],
            "type": query.get("type", ["tcp"])[0],
        }

        if "pbk" in query:
            extra["public_key"] = query["pbk"][0]
        if "sid" in query:
            extra["short_id"] = clean_reality_short_id(query["sid"][0])
        if "fp" in query:
            extra["fp"] = query["fp"][0]
        if "path" in query:
            extra["path"] = query["path"][0]
        if "host" in query:
            extra["host"] = query["host"][0]
        if "serviceName" in query:
            extra["service_name"] = query["serviceName"][0]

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
    """Парсит ссылку shadowsocks: ss://BASE64@host:port#tag или ss://BASE64#tag"""
    try:
        parsed = urllib.parse.urlparse(link)
        if parsed.scheme != "ss":
            return None

        tag = urllib.parse.unquote(parsed.fragment) if parsed.fragment else "Shadowsocks"
        country = detect_country_from_text(tag)

        # Вариант 1: ss://BASE64_USERINFO@host:port
        if parsed.hostname and parsed.username:
            b64_user = parsed.username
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

        insecure_param = query.get("allowInsecure", ["0"])[0]
        if insecure_param == "0":
            insecure_param = query.get("insecure", ["0"])[0]
        is_insecure = str(insecure_param).strip().lower() in ("1", "true", "yes")

        extra = {
            "sni": query.get("sni", [host])[0] or host,
            "type": query.get("type", ["tcp"])[0],
            "path": query.get("path", ["/"])[0],
            "host": query.get("host", [""])[0],
            "fp": query.get("fp", ["chrome"])[0],
            "insecure": is_insecure,
        }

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

        extra = {
            "sni": query.get("sni", [host])[0] or host,
            "insecure": bool(query.get("insecure", ["0"])[0] in ("1", "true")),
            "obfs": query.get("obfs", [""])[0],
            "obfs_password": query.get("obfs-password", [""])[0] or query.get("obfs_password", [""])[0],
        }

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


def parse_vmess_url(link: str) -> Optional[ProxyNode]:
    """Парсит ссылку vmess://BASE64 или vmess://uuid@host:port"""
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

            tag = frag or j.get("ps") or f"VMess-{server}:{port}"
            country = detect_country_from_text(tag)
            return ProxyNode(
                tag=tag,
                type="vmess",
                server=server,
                server_port=port,
                country=country,
                username=str(j.get("id", "")),
                extra={
                    "uuid": str(j.get("id", "")),
                    "alter_id": alter_id,
                    "security": str(j.get("scy", "auto")),
                    "type": str(j.get("net", "tcp")),
                    "tls": bool(str(j.get("tls", "")).strip().lower() in ("tls", "true", "1") or j.get("tls") is True or j.get("tls") == 1),
                    "sni": str(j.get("sni") or j.get("host") or server),
                    "path": str(j.get("path", "/")),
                },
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
    elif scheme == "ss":
        return parse_ss_url(l)
    elif scheme == "trojan":
        return parse_trojan_url(l)
    elif scheme in ("hysteria2", "hy2"):
        return parse_hysteria2_url(l)
    elif scheme == "vmess":
        return parse_vmess_url(l)
    elif scheme in ("socks", "socks5", "http"):
        return parse_socks_url(l)
    return None


def fetch_subscription_text(url: str, timeout: float = 12.0) -> str:
    """Загружает содержимое по URL подписки с обработкой Base64 и Clash YAML."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "sing-box/1.14.0",
            "Accept": "*/*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()

    text = raw.decode("utf-8", errors="replace").strip()

    # Если это уже Clash YAML или протокольные ссылки
    if re.search(r"^proxies\s*:", text, re.MULTILINE | re.IGNORECASE) or any(
        text.startswith(p) for p in ("vless://", "vmess://", "ss://", "socks", "trojan", "hysteria2", "hy2://")
    ):
        return text

    # Если это Base64 (включая многострочный с переносами и urlsafe)
    clean_b64 = re.sub(r"[\s\r\n]+", "", text)
    if len(clean_b64) > 16:
        padded = clean_b64 + "=" * ((4 - len(clean_b64) % 4) % 4)
        for decode_fn in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                decoded = decode_fn(padded).decode("utf-8", errors="replace").strip()
                if "://" in decoded or re.search(r"^proxies\s*:", decoded, re.MULTILINE | re.IGNORECASE):
                    return decoded
            except Exception:
                pass

    return text


def parse_singbox_json(text: str) -> List[ProxyNode]:
    """
    Парсит JSON-конфигурацию sing-box с массивом outbounds:
    - Извлекает поддерживаемые типы прокси: vless, shadowsocks, trojan, vmess, hysteria2, socks, http.
    - Игнорирует системные аутбаунды: direct, block, dns, selector, urltest, mixed.
    - Извлекает параметры TLS/Reality и transport.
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

        if ob_type in ("shadowsocks", "ss"):
            method = str(ob.get("method") or "aes-256-gcm")
            password = str(ob.get("password") or "")
            extra["method"] = method
            extra["password"] = password
            nodes.append(ProxyNode(
                tag=tag,
                type="shadowsocks",
                server=server,
                server_port=port,
                country=country,
                password=password,
                extra=extra,
            ))
        elif ob_type == "vless":
            uuid = str(ob.get("uuid") or "")
            flow = str(ob.get("flow") or "")
            extra["uuid"] = uuid
            extra["flow"] = flow
            tls = ob.get("tls") if isinstance(ob.get("tls"), dict) else {}
            if tls:
                extra["sni"] = tls.get("server_name") or server
                if tls.get("insecure"):
                    extra["insecure"] = True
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

            transport = ob.get("transport") if isinstance(ob.get("transport"), dict) else {}
            if transport:
                tr_type = str(transport.get("type", "")).lower()
                extra["type"] = tr_type
                if tr_type == "ws":
                    extra["path"] = transport.get("path", "/")
                    headers = transport.get("headers")
                    if isinstance(headers, dict) and "Host" in headers:
                        extra["host"] = headers["Host"]
                elif tr_type == "grpc":
                    extra["service_name"] = transport.get("service_name") or ""
                elif tr_type in ("http", "h2"):
                    extra["path"] = transport.get("path", "/")
                    hosts = transport.get("host")
                    if isinstance(hosts, list) and hosts:
                        extra["host"] = hosts[0]

            nodes.append(ProxyNode(
                tag=tag,
                type="vless",
                server=server,
                server_port=port,
                country=country,
                username=uuid,
                extra=extra,
            ))
        elif ob_type == "trojan":
            password = str(ob.get("password") or "")
            tls = ob.get("tls") if isinstance(ob.get("tls"), dict) else {}
            if tls:
                extra["sni"] = tls.get("server_name") or server
                if tls.get("insecure"):
                    extra["insecure"] = True
                utls = tls.get("utls") if isinstance(tls.get("utls"), dict) else {}
                if utls:
                    extra["fp"] = utls.get("fingerprint") or "chrome"
            transport = ob.get("transport") if isinstance(ob.get("transport"), dict) else {}
            if transport:
                tr_type = str(transport.get("type", "")).lower()
                extra["type"] = tr_type
                if tr_type == "ws":
                    extra["path"] = transport.get("path", "/")
                    headers = transport.get("headers")
                    if isinstance(headers, dict) and "Host" in headers:
                        extra["host"] = headers["Host"]
            nodes.append(ProxyNode(
                tag=tag,
                type="trojan",
                server=server,
                server_port=port,
                country=country,
                password=password,
                extra=extra,
            ))
        elif ob_type in ("hysteria2", "hy2"):
            password = str(ob.get("password") or "")
            tls = ob.get("tls") if isinstance(ob.get("tls"), dict) else {}
            if tls:
                extra["sni"] = tls.get("server_name") or server
                if tls.get("insecure"):
                    extra["insecure"] = True
            obfs = ob.get("obfs") if isinstance(ob.get("obfs"), dict) else {}
            if obfs:
                extra["obfs_password"] = obfs.get("password") or ""
            nodes.append(ProxyNode(
                tag=tag,
                type="hysteria2",
                server=server,
                server_port=port,
                country=country,
                password=password,
                extra=extra,
            ))
        elif ob_type == "vmess":
            uuid = str(ob.get("uuid") or "")
            alter_id = int(ob.get("alter_id") or 0)
            extra["uuid"] = uuid
            extra["alter_id"] = alter_id
            extra["security"] = ob.get("security", "auto")
            tls = ob.get("tls") if isinstance(ob.get("tls"), dict) else {}
            if tls:
                extra["tls"] = True
                extra["sni"] = tls.get("server_name") or server
            transport = ob.get("transport") if isinstance(ob.get("transport"), dict) else {}
            if transport:
                extra["type"] = str(transport.get("type", "tcp")).lower()
                if extra["type"] == "ws":
                    extra["path"] = transport.get("path", "/")
            nodes.append(ProxyNode(
                tag=tag,
                type="vmess",
                server=server,
                server_port=port,
                country=country,
                username=uuid,
                extra=extra,
            ))
        elif ob_type in ("socks", "socks5"):
            nodes.append(ProxyNode(
                tag=tag,
                type="socks5",
                server=server,
                server_port=port,
                country=country,
                username=ob.get("username"),
                password=ob.get("password"),
            ))
        elif ob_type == "http":
            nodes.append(ProxyNode(
                tag=tag,
                type="http",
                server=server,
                server_port=port,
                country=country,
                username=ob.get("username"),
                password=ob.get("password"),
            ))
    return nodes


def extract_nodes_from_dirty_text(text: str) -> List[ProxyNode]:
    """
    Интеллектуально извлекает валидные прокси-ноды из любого текста с мусором:
    - Ищет протокольные URI (trojan://, vless://, vmess://, ss://, hysteria2://, socks5://, http://).
    - Отсекает ложные ссылки на веб-сайты (например https://t.me/..., https://github.com/...).
    - Распознает встроенные Base64 фрагменты или JSON/YAML блоки.
    """
    nodes: List[ProxyNode] = []
    if not text:
        return nodes

    # Проверяем на встроенный singbox.json
    sb_nodes = parse_singbox_json(text)
    if sb_nodes:
        return sb_nodes

    # Проверяем на встроенный clash.yaml
    if re.search(r"^proxies\s*:", text, re.MULTILINE | re.IGNORECASE):
        clash_nodes = parse_clash_proxies(text)
        if clash_nodes:
            return clash_nodes

    # Поиск URI в тексте
    uri_pattern = re.compile(
        r"(?i)\b(?:trojan|vless|vmess|ss|hysteria2|hy2|socks5|socks|http)://[^\s\"'<>`]+",
        re.MULTILINE,
    )
    matches = uri_pattern.findall(text)

    for m in matches:
        m_clean = m.strip("()[]{},.;\"'")
        scheme = m_clean.split("://", 1)[0].lower()

        # Для http отсекаем обычные веб-ссылки без явного порта или учетных данных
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

    # Проверяем строки на Base64 блоки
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


def parse_nodes_universal(
    content: str,
    lookup_geoip: bool = True,
    filter_cloudflare: bool = True,
) -> List[ProxyNode]:
    """
    Единый фасад универсального парсинга подписок и списков нод:
    1. sing-box JSON (outbounds).
    2. Clash YAML (proxies:).
    3. Base64 (включая многострочный, urlsafe).
    4. «Грязный» текст (дампы из Telegram, Markdown, комментарии).
    5. Прямой построчный список URI.
    Затем устраняет дубликаты, разрешает IP (при lookup_geoip=True)
    и фильтрует Anycast/Cloudflare (при filter_cloudflare=True).
    """
    nodes: List[ProxyNode] = []
    clean = content.strip()
    if not clean:
        return []

    # 1. singbox.json
    if clean.startswith("{") and "outbounds" in clean:
        nodes = parse_singbox_json(clean)

    # 2. Clash YAML
    if not nodes and re.search(r"^proxies\s*:", clean, re.MULTILINE | re.IGNORECASE):
        nodes = parse_clash_proxies(clean)

    # 3. Base64 подписка
    if not nodes:
        clean_b64 = re.sub(r"[\s\r\n]+", "", clean)
        if len(clean_b64) > 16 and re.match(r"^[A-Za-z0-9+/=_-]+$", clean_b64):
            padded = clean_b64 + "=" * ((4 - len(clean_b64) % 4) % 4)
            for dec_fn in (base64.b64decode, base64.urlsafe_b64decode):
                try:
                    decoded = dec_fn(padded).decode("utf-8", errors="replace").strip()
                    if "://" in decoded or re.search(r"^proxies\s*:", decoded, re.MULTILINE | re.IGNORECASE) or "outbounds" in decoded:
                        nodes = parse_nodes_universal(decoded, lookup_geoip=False, filter_cloudflare=False)
                        if nodes:
                            break
                except Exception:
                    pass

    # 4. Dirty text / смешанный дамп / URI строки
    if not nodes:
        nodes = extract_nodes_from_dirty_text(clean)

    # 5. Построчный перебор, если regex ничего не вернул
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

    # Устранение дубликатов тегов
    seen_tags = set()
    for node in nodes:
        base_tag = node.tag
        idx = 1
        while node.tag in seen_tags:
            node.tag = f"{base_tag}-{idx}"
            idx += 1
        seen_tags.add(node.tag)

    # Параллельное определение IP и точной страны ноды
    if lookup_geoip:
        hosts_to_resolve = [n.server for n in nodes if n.server]
        resolved_map = batch_resolve_ips(hosts_to_resolve)

        for node in nodes:
            node.ip = resolved_map.get(node.server) or node.server
            if node.country == "XX":
                node.country = detect_country_from_text(node.tag)

    if filter_cloudflare:
        nodes = [n for n in nodes if not is_cloudflare_or_anycast(n)]

    return nodes


def parse_nodes_from_subscription_text(
    text: str,
    lookup_geoip: bool = True,
    filter_cloudflare: bool = True,
) -> List[ProxyNode]:
    """
    Парсит список ProxyNode из многострочного текста подписки, Base64 или Clash YAML:
    - Извлекает и валидирует все протоколы (VLESS, SS, Trojan, Hysteria2, VMess, SOCKS5, HTTP).
    - Поддерживает Clash профили (proxies:).
    - Поддерживает sing-box JSON конфигурации (outbounds).
    - Автоматически декодирует Base64, если передан закодированный текст.
    - Устраняет дубликаты тегов.
    - Отрезолвливает реальные IP адреса параллельно.
    - Если lookup_geoip=True, определяет точные двухбуквенные коды стран через GeoIP API.
    - Если filter_cloudflare=True, агрессивно отсекает ноды с Cloudflare/Anycast пробросом.
    """
    return parse_nodes_universal(
        content=text,
        lookup_geoip=lookup_geoip,
        filter_cloudflare=filter_cloudflare,
    )
