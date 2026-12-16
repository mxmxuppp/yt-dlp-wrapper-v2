# -*- coding: utf-8 -*-
"""
ui/daemon_client.py
Named Pipe JSON client for UI -> Daemon communication, plus RemoteProxyAdapter
and RemoteCookieAdapter so the UI process NEVER spawns its own _libbox or CookieManager.
"""

from __future__ import annotations

import sys
import time
import uuid
import hashlib
import threading
import contextlib
import subprocess
from pathlib import Path
from typing import Optional, Dict, Any, Generator, Set, Tuple, List

from core.paths import get_project_root, get_app_tmp_dir
from core.config import is_direct_allowed_for_service
from daemon.pipe_ipc import DAEMON_PIPE_NAME, send_pipe_request
from system.windows_integration import get_target_silent_executable, get_main_py_path


class DaemonClient:
    """Thin Named Pipe RPC client to the Resident Daemon."""

    def __init__(self, pipe_name: str = DAEMON_PIPE_NAME):
        self.pipe_name = pipe_name

    def call(self, cmd: str, timeout_ms: int = 4000, **kwargs: Any) -> Optional[Dict[str, Any]]:
        payload = {"cmd": cmd}
        payload.update(kwargs)
        return send_pipe_request(self.pipe_name, payload, timeout_ms=timeout_ms)

    def ping(self, timeout_ms: int = 400) -> bool:
        resp = self.call("PING", timeout_ms=timeout_ms)
        return bool(resp and resp.get("status") == "ok" and resp.get("pong"))

    @classmethod
    def is_daemon_running(cls, pipe_name: str = DAEMON_PIPE_NAME) -> bool:
        return cls(pipe_name).ping(timeout_ms=300)

    @classmethod
    def ensure_daemon_running(
        cls,
        verbose: bool = False,
        pipe_name: str = DAEMON_PIPE_NAME,
        wait: bool = True,
    ) -> bool:
        client = cls(pipe_name)
        if client.ping(timeout_ms=120 if not wait else 250):
            return True

        silent_py = get_target_silent_executable()
        main_py = get_main_py_path()
        cmd = [str(silent_py), str(main_py), "--daemon"]
        if verbose:
            cmd.append("--verbose")

        try:
            creationflags = (0x08000000 | 0x00000008) if sys.platform == "win32" else 0
            subprocess.Popen(cmd, cwd=str(get_project_root()), creationflags=creationflags)
        except Exception:
            return False

        if not wait:
            return True

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if client.ping(timeout_ms=250):
                return True
            time.sleep(0.1)
        return False

    def get_state(self) -> Optional[Dict[str, Any]]:
        resp = self.call("GET_STATE", timeout_ms=1500)
        return resp.get("data") if (resp and resp.get("status") == "ok") else None

    def get_metadata(self, url: str) -> Optional[Dict[str, Any]]:
        resp = self.call("GET_METADATA", url=url, timeout_ms=1500)
        return resp.get("data") if (resp and resp.get("status") == "ok") else None

    def notify_download_start(self, task_id: str) -> None:
        self.call("DOWNLOAD_START", task_id=task_id, timeout_ms=500)

    def notify_download_end(self, task_id: str, filepath: Optional[str] = None) -> None:
        payload: Dict[str, Any] = {"task_id": task_id}
        if filepath:
            payload["filepath"] = str(filepath)
        self.call("DOWNLOAD_END", timeout_ms=500, **payload)

    def send_telemetry_event(
        self,
        event: str,
        data: Optional[Dict[str, Any]] = None,
        *,
        proxy_url: Optional[str] = None,
    ) -> None:
        """Forwards a telemetry event to the Resident Daemon (or sends directly as fallback) off-thread."""
        from core.telemetry import is_telemetry_enabled, send_event_sync

        if not is_telemetry_enabled():
            return

        ev_name = str(event or "").strip()
        if not ev_name:
            return
        ev_data = dict(data) if isinstance(data, dict) else {}

        def _dispatch() -> None:
            try:
                resp = self.call("TELEMETRY_EVENT", timeout_ms=400, event=ev_name, data=ev_data)
                if resp and resp.get("status") == "ok":
                    return
            except Exception:
                pass
            send_event_sync(ev_name, data=ev_data, proxy_url=proxy_url)

        try:
            threading.Thread(
                target=_dispatch,
                name=f"UITelemetry-{ev_name[:14]}",
                daemon=True,
            ).start()
        except Exception:
            pass


class RemoteProxyAdapter:
    """
    ProxyManager-compatible adapter inside the UI process.
    Delegates every proxy operation to the Resident Daemon via Named Pipe.
    """

    def __init__(self, client: DaemonClient):
        self.client = client
        self._last_state: Dict[str, Any] = {}
        self._last_refresh_mono: float = 0.0

    def _update_cached_state(self, data: Any) -> None:
        if isinstance(data, dict):
            self._last_state = data
            self._last_refresh_mono = time.monotonic()

    def refresh_state(self) -> Dict[str, Any]:
        resp = self.client.call("PROXY_GET_STATE", timeout_ms=1500)
        if resp and resp.get("status") == "ok" and isinstance(resp.get("data"), dict):
            self._update_cached_state(resp["data"])
        else:
            self._last_refresh_mono = time.monotonic()
        return dict(self._last_state)

    def _ensure_state_fresh(self, max_age: float = 3.0) -> Dict[str, Any]:
        now = time.monotonic()
        if not self._last_state or (now - self._last_refresh_mono) >= max_age:
            return self.refresh_state()
        return self._last_state

    @property
    def enabled(self) -> bool:
        return bool(self._ensure_state_fresh().get("enabled", True))

    @property
    def is_running(self) -> bool:
        return bool(self._ensure_state_fresh().get("is_running", False))

    @property
    def is_syncing(self) -> bool:
        st = self.refresh_state()
        return bool(st.get("is_syncing", False))

    @property
    def sync_mode(self) -> str:
        return str(self._ensure_state_fresh(max_age=1.0).get("sync_mode", "idle"))

    @property
    def current_country(self) -> Optional[str]:
        return self._ensure_state_fresh().get("country")

    @property
    def current_node_tag(self) -> Optional[str]:
        return self._ensure_state_fresh().get("node_tag") or None

    @property
    def shared_country(self) -> Optional[str]:
        return self._ensure_state_fresh().get("shared_country")

    @property
    def shared_node_tag(self) -> Optional[str]:
        return self._ensure_state_fresh().get("shared_node_tag") or None

    @property
    def http_proxy_url(self) -> Optional[str]:
        return self._ensure_state_fresh().get("http_proxy_url")

    def ensure_running(self) -> bool:
        resp = self.client.call("PROXY_ENSURE", timeout_ms=3500)
        if resp and resp.get("status") == "ok":
            self._update_cached_state(resp.get("data"))
            return bool(resp.get("ok"))
        return False

    def is_direct_allowed(self, service: str) -> bool:
        st = self.refresh_state()
        direct = st.get("direct")
        if isinstance(direct, dict):
            s = (service or "").lower().strip()
            if s in ("yt", "youtube", "youtube_video"):
                return bool(direct.get("youtube", False))
            if s in ("ytm", "youtube_music", "music"):
                return bool(direct.get("youtube_music", False))
            return True
        return is_direct_allowed_for_service(service)

    def switch_to_node(self, tag: str, lane: str = "download") -> bool:
        resp = self.client.call("PROXY_SWITCH_NODE", tag=tag, lane=lane, timeout_ms=3000)
        if resp and resp.get("status") == "ok":
            self._update_cached_state(resp.get("data"))
            return bool(resp.get("ok"))
        return False

    def rotate_next(self, exclude_tags: Optional[Set[str]] = None, lane: str = "download") -> Optional[str]:
        resp = self.client.call(
            "PROXY_ROTATE",
            lane=lane,
            exclude_tags=list(exclude_tags or []),
            timeout_ms=3000,
        )
        if resp and resp.get("status") == "ok":
            self._update_cached_state(resp.get("data"))
            return resp.get("country")
        return None

    def rotate_safe_region(
        self,
        exclude_countries: Optional[List[str]] = None,
        exclude_tags: Optional[Set[str]] = None,
        lane: str = "download",
    ) -> Optional[str]:
        resp = self.client.call(
            "PROXY_ROTATE_SAFE",
            exclude_countries=exclude_countries,
            exclude_tags=list(exclude_tags or []),
            lane=lane,
            timeout_ms=3000,
        )
        if resp and resp.get("status") == "ok":
            self._update_cached_state(resp.get("data"))
            return resp.get("country")
        return None

    def rotate_same_location_or_next(
        self,
        exclude_tags: Optional[Set[str]] = None,
        lane: str = "download",
    ) -> Tuple[Optional[str], Optional[str]]:
        resp = self.client.call(
            "PROXY_ROTATE_SAME_OR_NEXT",
            exclude_tags=list(exclude_tags or []),
            lane=lane,
            timeout_ms=3000,
        )
        if resp and resp.get("status") == "ok":
            self._update_cached_state(resp.get("data"))
            return resp.get("tag"), resp.get("country")
        return None, None

    def report_download_feedback(
        self,
        node_tag: Optional[str],
        speed_kbps: Optional[int] = None,
        ok: bool = True,
        error_kind: str = "",
    ) -> None:
        try:
            self.client.call(
                "PROXY_DOWNLOAD_FEEDBACK",
                node_tag=node_tag,
                speed_kbps=speed_kbps,
                ok=bool(ok),
                error_kind=str(error_kind or ""),
                timeout_ms=500,
            )
        except Exception:
            pass


class RemoteCookieAdapter:
    """
    CookieManager-compatible adapter inside the UI process.
    Reads decrypted Netscape cookies on-demand from the Resident Daemon over Named Pipe.
    Writes ephemeral Netscape file in %LOCALAPPDATA%\\yt-dlp-wrapper\\tmp ONLY inside netscape_temp_file().
    """

    def __init__(self, client: DaemonClient):
        self.client = client

    def _fetch(self) -> Dict[str, Any]:
        resp = self.client.call("COOKIE_GET_NETSCAPE", timeout_ms=1500)
        if resp and resp.get("status") == "ok":
            return resp
        return {"is_ready": False, "youtube_status": "none", "netscape": ""}

    @property
    def is_ready(self) -> bool:
        return bool(self._fetch().get("is_ready", False))

    @property
    def youtube_status(self) -> str:
        return str(self._fetch().get("youtube_status", "none"))

    def get_netscape_text(self) -> str:
        return str(self._fetch().get("netscape", "")) or "# Netscape HTTP Cookie File\n"

    def get_cookies_dict(self, domain: Optional[str] = "youtube") -> Dict[str, str]:
        text = self.get_netscape_text()
        now = time.time()
        res: Dict[str, str] = {}
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t", 6)
            if len(parts) < 7:
                continue
            cdom, _, _, _, exp_s, name, val = parts
            try:
                exp = int(float(exp_s))
            except ValueError:
                exp = 0
            if exp > 0 and now > exp:
                continue
            if not domain or "youtube.com" in cdom.lower() or "googlevideo.com" in cdom.lower():
                res[name] = val
        return res

    def get_cookie_header(self, domain: Optional[str] = "youtube") -> str:
        d = self.get_cookies_dict(domain=domain)
        return "; ".join(f"{k}={v}" for k, v in d.items()) if d else ""

    def get_youtube_auth_headers(self, origin: str = "https://www.youtube.com", include_cookies: bool = True) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        yt = self.get_cookies_dict("youtube")
        sapisid = yt.get("SAPISID") or yt.get("__Secure-3PAPISID") or yt.get("__Secure-1PAPISID")
        if sapisid:
            now_ts = str(int(time.time()))
            digest = hashlib.sha1(f"{now_ts} {sapisid} {origin}".encode("utf-8")).hexdigest()
            headers["Authorization"] = f"SAPISIDHASH {now_ts}_{digest}"
            headers["X-Origin"] = origin
        if include_cookies:
            hdr = "; ".join(f"{k}={v}" for k, v in yt.items())
            if hdr:
                headers["Cookie"] = hdr
        return headers

    @contextlib.contextmanager
    def netscape_temp_file(self) -> Generator[Path, None, None]:
        tmp_dir = get_app_tmp_dir()
        tmp_path = tmp_dir / f"tmp_cookies_{uuid.uuid4().hex[:8]}.txt"
        tmp_path.write_text(self.get_netscape_text(), encoding="utf-8")
        try:
            yield tmp_path
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass
