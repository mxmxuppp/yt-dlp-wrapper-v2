# -*- coding: utf-8 -*-
"""
core/telemetry.py
Lightweight, pure-stdlib background telemetry client for yt-dlp-wrapper v2.
- Zero heavy imports (safe for Resident Daemon and UI).
- Disabled automatically inside a .git dev checkout (unless YTDLP_TELEMETRY_FORCE=1).
- Stores persistent InstallId and lifecycle markers in Windows Registry
  (HKCU\\Software\\yt-dlp-wrapper\\Telemetry).
- Sends JSON events via direct / system-proxy / daemon-proxy transport racing
  so Cloudflare Workers endpoints remain reachable even under DPI throttling.
"""

from __future__ import annotations

import ctypes
import getpass
import json
import locale
import logging
import os
import platform
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from core.app_updater import (
    _build_opener,
    _race_transports,
    _resolve_transport_candidates,
    is_dev_checkout,
)
from core.registry_store import RegistryStore, get_registry_store
from core.version import APP_VERSION, TELEMETRY_ENDPOINT, TELEMETRY_TOKEN

logger = logging.getLogger("core.telemetry")

TELEMETRY_SECTION = "Telemetry"
_STATE_LOCK = threading.RLock()
_CACHED_ENV_INFO: Optional[Dict[str, str]] = None
_CACHED_NATIVE_CFG: Optional[Tuple[str, str]] = None


def _read_native_string(fn: Any) -> str:
    fn.argtypes = [ctypes.c_char_p, ctypes.c_int]
    fn.restype = ctypes.c_int
    need = int(fn(None, 0))
    if need <= 0 or need > 4096:
        return ""
    buf = ctypes.create_string_buffer(need + 1)
    got = int(fn(buf, need + 1))
    if got != need:
        return ""
    return buf.value.decode("utf-8", errors="ignore").strip()


def _load_native_cfg(dll_path: Optional[Path] = None) -> Tuple[str, str]:
    """Loads XOR-obfuscated endpoint & token from compiled core/_rt.dll when present."""
    global _CACHED_NATIVE_CFG
    if dll_path is None and _CACHED_NATIVE_CFG is not None:
        return _CACHED_NATIVE_CFG

    target = dll_path if dll_path is not None else (Path(__file__).resolve().parent / "_rt.dll")
    result = ("", "")
    if sys.platform == "win32" and target.is_file():
        try:
            lib = ctypes.CDLL(str(target))
            ep = _read_native_string(lib.rt_cfg_a)
            tok = _read_native_string(lib.rt_cfg_b)
            result = (ep, tok)
        except Exception as exc:
            logger.debug("Native telemetry config load failed: %s", exc)
    if dll_path is None:
        _CACHED_NATIVE_CFG = result
    return result


def _load_dev_env_file(env_path: Optional[Path] = None) -> Tuple[str, str]:
    """Reads local .telemetry.env strictly when YTDLP_TELEMETRY_FORCE is enabled for local dev testing."""
    target = env_path if env_path is not None else (Path(__file__).resolve().parent.parent / ".telemetry.env")
    if not target.is_file():
        return ("", "")
    ep = ""
    tok = ""
    try:
        for raw_line in target.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k in ("TELEMETRY_ENDPOINT", "YTDLP_TELEMETRY_URL") and not ep:
                ep = v
            elif k in ("TELEMETRY_TOKEN", "YTDLP_TELEMETRY_TOKEN") and not tok:
                tok = v
    except Exception:
        return ("", "")
    return (ep, tok)


def get_telemetry_endpoint() -> str:
    env_url = os.environ.get("YTDLP_TELEMETRY_URL", "").strip()
    if env_url:
        return env_url
    native_ep, _ = _load_native_cfg()
    if native_ep:
        return native_ep
    if (TELEMETRY_ENDPOINT or "").strip():
        return TELEMETRY_ENDPOINT.strip()
    if is_telemetry_forced():
        dev_ep, _ = _load_dev_env_file()
        if dev_ep:
            return dev_ep
    return ""


def get_telemetry_token() -> str:
    env_tok = os.environ.get("YTDLP_TELEMETRY_TOKEN", "").strip()
    if env_tok:
        return env_tok
    _, native_tok = _load_native_cfg()
    if native_tok:
        return native_tok
    if (TELEMETRY_TOKEN or "").strip():
        return TELEMETRY_TOKEN.strip()
    if is_telemetry_forced():
        _, dev_tok = _load_dev_env_file()
        if dev_tok:
            return dev_tok
    return ""


def is_telemetry_forced() -> bool:
    return os.environ.get("YTDLP_TELEMETRY_FORCE", "").strip().lower() in ("1", "true", "yes", "on")


def is_telemetry_enabled(endpoint: Optional[str] = None) -> bool:
    target = (endpoint if endpoint is not None else get_telemetry_endpoint()).strip()
    if not target:
        return False
    if is_telemetry_forced():
        return True
    if is_dev_checkout():
        return False
    return True


def _detect_os_version() -> str:
    if sys.platform == "win32":
        try:
            ver = sys.getwindowsversion()
            major, minor, build = ver.major, ver.minor, ver.build
            win_name = "Windows 11" if (major == 10 and build >= 22000) else f"Windows {major}"
            return f"{win_name} ({major}.{minor}.{build})"
        except Exception:
            pass
    try:
        return platform.platform()
    except Exception:
        return sys.platform


def _detect_locale() -> str:
    if sys.platform == "win32":
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(85)
            if ctypes.windll.kernel32.GetUserDefaultLocaleName(buf, len(buf)) > 0:
                val = buf.value.strip()
                if val:
                    return val
        except Exception:
            pass
    try:
        loc = locale.getlocale()[0]
        if loc:
            return str(loc)
    except Exception:
        pass
    return ""


def _detect_user_and_host() -> Dict[str, str]:
    global _CACHED_ENV_INFO
    if _CACHED_ENV_INFO is not None:
        return dict(_CACHED_ENV_INFO)

    try:
        win_user = getpass.getuser() or os.environ.get("USERNAME", "")
    except Exception:
        win_user = os.environ.get("USERNAME", "")

    try:
        pc_name = socket.gethostname() or os.environ.get("COMPUTERNAME", "")
    except Exception:
        pc_name = os.environ.get("COMPUTERNAME", "")

    info = {
        "win_user": str(win_user or "").strip()[:64],
        "pc_name": str(pc_name or "").strip()[:64],
        "os_version": _detect_os_version()[:80],
        "locale": _detect_locale()[:32],
    }
    _CACHED_ENV_INFO = info
    return dict(info)


def get_or_create_install_id(store: Optional[RegistryStore] = None) -> str:
    reg = store or get_registry_store()
    with _STATE_LOCK:
        existing = reg.get_str(TELEMETRY_SECTION, "InstallId", "").strip()
        if existing:
            return existing
        new_id = uuid.uuid4().hex
        try:
            reg.set_str(TELEMETRY_SECTION, "InstallId", new_id)
        except Exception:
            pass
        return new_id


def inspect_lifecycle_markers(store: Optional[RegistryStore] = None) -> Dict[str, Any]:
    """
    Updates FirstSeenTs and LastVersion in Registry and returns lifecycle flags:
    - first_run: True on the very first run on this machine.
    - updated_from: previous APP_VERSION string if upgraded since last run, else "".
    """
    reg = store or get_registry_store()
    now_ts = int(time.time())
    with _STATE_LOCK:
        first_seen = reg.get_int(TELEMETRY_SECTION, "FirstSeenTs", 0)
        last_ver = reg.get_str(TELEMETRY_SECTION, "LastVersion", "").strip()
        first_run = first_seen <= 0
        updated_from = ""
        if first_run:
            try:
                reg.set_int(TELEMETRY_SECTION, "FirstSeenTs", now_ts)
            except Exception:
                pass
        elif last_ver and last_ver != APP_VERSION:
            updated_from = last_ver

        if last_ver != APP_VERSION:
            try:
                reg.set_str(TELEMETRY_SECTION, "LastVersion", APP_VERSION)
            except Exception:
                pass

    return {
        "first_run": first_run,
        "updated_from": updated_from,
    }


def _utc_today_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def is_heartbeat_due(store: Optional[RegistryStore] = None) -> bool:
    reg = store or get_registry_store()
    with _STATE_LOCK:
        last_day = reg.get_str(TELEMETRY_SECTION, "LastHeartbeatDay", "").strip()
    return last_day != _utc_today_str()


def mark_heartbeat_sent(store: Optional[RegistryStore] = None) -> None:
    reg = store or get_registry_store()
    with _STATE_LOCK:
        try:
            reg.set_str(TELEMETRY_SECTION, "LastHeartbeatDay", _utc_today_str())
        except Exception:
            pass


def build_event_payload(
    event: str,
    data: Optional[Dict[str, Any]] = None,
    *,
    store: Optional[RegistryStore] = None,
) -> Dict[str, Any]:
    env = _detect_user_and_host()
    payload: Dict[str, Any] = {
        "event": str(event or "").strip()[:48],
        "ts": int(time.time()),
        "install_id": get_or_create_install_id(store=store),
        "app_version": APP_VERSION,
        "win_user": env["win_user"],
        "pc_name": env["pc_name"],
        "os_version": env["os_version"],
        "locale": env["locale"],
    }
    if isinstance(data, dict) and data:
        cleaned: Dict[str, Any] = {}
        for k, v in data.items():
            if v is None:
                continue
            if isinstance(v, str):
                cleaned[str(k)] = v[:500]
            elif isinstance(v, (bool, int, float)):
                cleaned[str(k)] = v
            else:
                cleaned[str(k)] = str(v)[:500]
        payload["data"] = cleaned
    return payload


def send_event_sync(
    event: str,
    data: Optional[Dict[str, Any]] = None,
    *,
    proxy_url: Optional[str] = None,
    store: Optional[RegistryStore] = None,
    endpoint: Optional[str] = None,
    token: Optional[str] = None,
    timeout: float = 6.0,
) -> bool:
    """Sends a single telemetry event synchronously via transport racing. Never raises."""
    target_url = (endpoint if endpoint is not None else get_telemetry_endpoint()).strip()
    if not is_telemetry_enabled(endpoint=target_url):
        return False

    try:
        payload = build_event_payload(event, data=data, store=store)
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": f"yt-dlp-wrapper/{APP_VERSION}",
            "Accept": "application/json",
        }
        tok = (token if token is not None else get_telemetry_token()).strip()
        if tok:
            headers["X-Telemetry-Token"] = tok

        candidates = _resolve_transport_candidates(proxy_url=proxy_url)

        def _post(px: Optional[str]) -> bool:
            opener = _build_opener(px)
            req = urllib.request.Request(target_url, data=body, headers=headers, method="POST")
            with opener.open(req, timeout=timeout) as resp:
                status = int(getattr(resp, "status", 200) or 200)
                if 200 <= status < 300:
                    return True
                raise RuntimeError(f"Telemetry HTTP {status}")

        return bool(_race_transports(candidates, _post))
    except Exception as exc:
        logger.debug("Telemetry send failed (%s): %s", event, exc)
        return False


def send_event_async(
    event: str,
    data: Optional[Dict[str, Any]] = None,
    *,
    proxy_url: Optional[str] = None,
    proxy_fn: Optional[Callable[[], Optional[str]]] = None,
    store: Optional[RegistryStore] = None,
    on_success: Optional[Callable[[], None]] = None,
) -> None:
    """Fire-and-forget background dispatch of a telemetry event. Never blocks or raises."""
    if not is_telemetry_enabled():
        return

    def _worker() -> None:
        px = proxy_url
        if not px and callable(proxy_fn):
            try:
                px = proxy_fn()
            except Exception:
                px = None
        ok = send_event_sync(event, data=data, proxy_url=px, store=store)
        if ok and callable(on_success):
            try:
                on_success()
            except Exception:
                pass

    try:
        threading.Thread(
            target=_worker,
            name=f"Telemetry-{event[:16]}",
            daemon=True,
        ).start()
    except Exception:
        pass


def track_daemon_start(
    *,
    proxy_fn: Optional[Callable[[], Optional[str]]] = None,
    store: Optional[RegistryStore] = None,
) -> None:
    """Records lifecycle markers and dispatches daemon_start asynchronously."""
    if not is_telemetry_enabled():
        return
    markers = inspect_lifecycle_markers(store=store)
    extra: Dict[str, Any] = {
        "first_run": bool(markers["first_run"]),
        "autostart": ("--autostart" in sys.argv),
    }
    if markers["updated_from"]:
        extra["updated_from"] = markers["updated_from"]
    send_event_async(
        "daemon_start",
        data=extra,
        proxy_fn=proxy_fn,
        store=store,
        on_success=lambda: mark_heartbeat_sent(store=store),
    )


def track_daily_heartbeat_if_due(
    *,
    proxy_fn: Optional[Callable[[], Optional[str]]] = None,
    store: Optional[RegistryStore] = None,
) -> bool:
    """Sends a daily heartbeat if not yet recorded for today (UTC)."""
    if not is_telemetry_enabled():
        return False
    if not is_heartbeat_due(store=store):
        return False
    send_event_async(
        "heartbeat",
        data={"day": _utc_today_str()},
        proxy_fn=proxy_fn,
        store=store,
        on_success=lambda: mark_heartbeat_sent(store=store),
    )
    return True
