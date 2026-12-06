# -*- coding: utf-8 -*-
"""
auth/cookie_manager.py
YouTube / YouTube Music cookie manager backed strictly by Windows Registry
(HKCU\\Software\\yt-dlp-wrapper\\Cookies).
- Keeps decrypted Netscape cookies in RAM only.
- Writes ephemeral Netscape file to %LOCALAPPDATA%\\yt-dlp-wrapper\\tmp only during yt-dlp calls.
- Zero Instagram code, zero coo.json / pechenki/ files on disk.
"""

from __future__ import annotations

import time
import uuid
import hashlib
import contextlib
import threading
from pathlib import Path
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Generator, Any

from core.paths import get_app_tmp_dir
from core.registry_store import RegistryStore, get_registry_store

COOKIES_SECTION = "Cookies"


class CookieStatus:
    FRESH = "fresh"
    EXPIRING = "expiring"
    EXPIRED = "expired"
    NONE = "none"
    BUSY = "busy"
    ERROR = "error"


YOUTUBE_AUTH_COOKIES = {
    "LOGIN_INFO",
    "SAPISID",
    "SID",
    "SSID",
    "__Secure-1PAPISID",
    "__Secure-3PAPISID",
    "__Secure-1PSID",
    "__Secure-3PSID",
    "__Secure-1PSIDTS",
    "__Secure-1PSIDRTS",
    "__Secure-3PSIDTS",
}

YOUTUBE_TRANSIENT_TOKENS = {
    "__Secure-1PSIDTS",
    "__Secure-1PSIDRTS",
    "__Secure-3PSIDTS",
}

YOUTUBE_GUEST_COOKIES = {
    "VISITOR_INFO1_LIVE",
    "YSC",
    "VISITOR_PRIVACY_METADATA",
}


@dataclass
class PlatformCookieInfo:
    platform: str
    status: str
    has_cookies: bool
    is_authenticated: bool
    total_count: int
    expires_at: Optional[int] = None
    expires_in_hours: Optional[float] = None
    expires_in_days: Optional[float] = None
    expires_date_str: Optional[str] = None
    present_keys: List[str] = field(default_factory=list)
    missing_keys: List[str] = field(default_factory=list)
    details: str = ""

    @property
    def is_ready(self) -> bool:
        return self.status in (CookieStatus.FRESH, CookieStatus.EXPIRING)

    @property
    def is_expired(self) -> bool:
        return self.status == CookieStatus.EXPIRED


@dataclass
class CookieRecord:
    domain: str
    include_subdomains: bool
    path: str
    is_secure: bool
    expires: int
    name: str
    value: str

    @property
    def is_expired(self) -> bool:
        if self.expires <= 0:
            return False
        return time.time() > self.expires


class CookieManager:
    """Thread-safe YouTube cookie manager backed by RegistryStore."""

    def __init__(self, store: Optional[RegistryStore] = None):
        self.store = store or get_registry_store()
        self._status: str = CookieStatus.NONE
        self._raw_netscape_text: str = ""
        self._cookies: List[CookieRecord] = []
        self._metadata: Dict[str, Any] = {}
        self._lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._last_refresh_time: float = 0.0
        self.load()

    @property
    def status(self) -> str:
        with self._lock:
            return self._status

    @property
    def youtube_status(self) -> str:
        with self._lock:
            return self._status

    @property
    def is_ready(self) -> bool:
        with self._lock:
            return self._status in (CookieStatus.FRESH, CookieStatus.EXPIRING)

    @property
    def is_youtube_ready(self) -> bool:
        return self.is_ready

    @property
    def total_count(self) -> int:
        with self._lock:
            return len(self._cookies)

    @property
    def metadata(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._metadata)

    def _clear_state(self) -> None:
        self._cookies.clear()
        self._raw_netscape_text = ""
        self._metadata = {}
        self._status = CookieStatus.NONE

    def load(self) -> None:
        """Loads cookies & metadata from Registry HKCU\\Software\\yt-dlp-wrapper\\Cookies."""
        with self._lock:
            self._clear_state()

            c_status = self.store.get_str(COOKIES_SECTION, "Status", "")
            if not c_status:
                self._status = CookieStatus.NONE
                return

            self._metadata = {
                "status": c_status,
                "updated_at": self.store.get_str(COOKIES_SECTION, "UpdatedAt", ""),
                "timestamp": self.store.get_int(COOKIES_SECTION, "Timestamp", 0),
                "browser": self.store.get_str(COOKIES_SECTION, "Browser", ""),
                "browser_path": self.store.get_str(COOKIES_SECTION, "BrowserPath", ""),
                "browser_exe": self.store.get_str(COOKIES_SECTION, "BrowserExe", ""),
                "total_cookies": self.store.get_int(COOKIES_SECTION, "TotalCookies", 0),
                "youtube_cookies": self.store.get_int(COOKIES_SECTION, "YoutubeCookies", 0),
                "session_hash": self.store.get_str(COOKIES_SECTION, "SessionHash", ""),
            }

            if c_status == "busy":
                self._status = CookieStatus.BUSY
                return
            if c_status == "error":
                self._status = CookieStatus.ERROR
                return
            if c_status != "ready":
                self._status = CookieStatus.NONE
                return

            raw_text = self.store.get_compressed_text(COOKIES_SECTION, "NetscapeZlibB64", "")
            if not raw_text:
                self._status = CookieStatus.NONE
                return

            self._raw_netscape_text = raw_text
            self._cookies = self._parse_netscape(raw_text)
            if not self._cookies:
                self._status = CookieStatus.NONE
                return

            self._status = self.check_youtube_cookies().status

    def save_netscape_cookies(
        self,
        netscape_text: str,
        browser: str = "",
        browser_path: str = "",
        browser_exe: str = "",
        youtube_cookies: Optional[int] = None,
    ) -> None:
        """Compresses and stores Netscape cookies + metadata in Windows Registry."""
        records = self._parse_netscape(netscape_text)
        total = len(records)
        yt_cnt = youtube_cookies if youtube_cookies is not None else total
        session_hash = hashlib.sha256(netscape_text.encode("utf-8")).hexdigest()
        now_ts = int(time.time())
        now_str = time.strftime("%Y-%m-%d %H:%M:%S")

        with self._lock:
            self.store.set_compressed_text(COOKIES_SECTION, "NetscapeZlibB64", netscape_text)
            self.store.set_str(COOKIES_SECTION, "Status", "ready")
            self.store.set_str(COOKIES_SECTION, "UpdatedAt", now_str)
            self.store.set_int(COOKIES_SECTION, "Timestamp", now_ts)
            self.store.set_str(COOKIES_SECTION, "Browser", browser)
            self.store.set_str(COOKIES_SECTION, "BrowserPath", browser_path)
            self.store.set_str(COOKIES_SECTION, "BrowserExe", browser_exe)
            self.store.set_int(COOKIES_SECTION, "TotalCookies", total)
            self.store.set_int(COOKIES_SECTION, "YoutubeCookies", yt_cnt)
            self.store.set_str(COOKIES_SECTION, "SessionHash", session_hash)
            self.load()

    def _parse_netscape(self, text: str) -> List[CookieRecord]:
        records: List[CookieRecord] = []
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t", 6)
            if len(parts) < 6:
                parts = line.split(None, 6)
                if len(parts) < 6:
                    continue
            try:
                domain = parts[0].strip()
                include_sub = parts[1].strip().upper() == "TRUE"
                path = parts[2].strip() or "/"
                is_secure = parts[3].strip().upper() == "TRUE"
                try:
                    expires = int(float(parts[4].strip()))
                except (ValueError, TypeError):
                    expires = 0
                name = parts[5].strip()
                if not name:
                    continue
                value = (parts[6] if len(parts) > 6 else "").rstrip("\r\n")
                records.append(
                    CookieRecord(
                        domain=domain,
                        include_subdomains=include_sub,
                        path=path,
                        is_secure=is_secure,
                        expires=expires,
                        name=name,
                        value=value,
                    )
                )
            except Exception:
                continue
        return records

    def _matches_domain(self, cookie_domain: str, filter_domain: Optional[str]) -> bool:
        if not filter_domain:
            return True
        cd = cookie_domain.lower().lstrip(".")
        fd = filter_domain.lower().strip()
        if fd in ("youtube", "yt", "goog"):
            return "youtube.com" in cd or "googlevideo.com" in cd
        return fd in cd

    def get_youtube_info(self) -> PlatformCookieInfo:
        return self.check_youtube_cookies()

    def check_youtube_cookies(self) -> PlatformCookieInfo:
        with self._lock:
            if self._metadata.get("status") == "busy":
                return PlatformCookieInfo(
                    platform="youtube",
                    status=CookieStatus.BUSY,
                    has_cookies=False,
                    is_authenticated=False,
                    total_count=0,
                    details="Идет сбор кук в фоновом режиме (busy)",
                )
            if self._metadata.get("status") == "error":
                return PlatformCookieInfo(
                    platform="youtube",
                    status=CookieStatus.ERROR,
                    has_cookies=False,
                    is_authenticated=False,
                    total_count=0,
                    details="Ошибка чтения кук (error)",
                )

            yt_cookies = [c for c in self._cookies if self._matches_domain(c.domain, "youtube")]
            total_count = len(yt_cookies)
            if total_count == 0:
                return PlatformCookieInfo(
                    platform="youtube",
                    status=CookieStatus.NONE,
                    has_cookies=False,
                    is_authenticated=False,
                    total_count=0,
                    missing_keys=["LOGIN_INFO", "SAPISID"],
                    details="Куки YouTube отсутствуют",
                )

            auth_map: Dict[str, CookieRecord] = {}
            guest_map: Dict[str, CookieRecord] = {}
            for c in yt_cookies:
                if c.name in YOUTUBE_AUTH_COOKIES:
                    if c.name not in auth_map or c.expires > auth_map[c.name].expires:
                        auth_map[c.name] = c
                elif c.name in YOUTUBE_GUEST_COOKIES:
                    if c.name not in guest_map or c.expires > guest_map[c.name].expires:
                        guest_map[c.name] = c

            is_authenticated = any(
                k in auth_map for k in ("LOGIN_INFO", "SAPISID", "SID", "__Secure-1PAPISID", "__Secure-3PAPISID")
            )
            present_keys = sorted(list(auth_map.keys()) + list(guest_map.keys()))
            missing_keys = [k for k in ("LOGIN_INFO", "SAPISID") if k not in auth_map]

            now = time.time()
            if is_authenticated:
                persistent = [c for c in auth_map.values() if c.name not in YOUTUBE_TRANSIENT_TOKENS]
                target_records = persistent if persistent else list(auth_map.values())
            else:
                target_records = list(guest_map.values())
            exp_candidates = [c.expires for c in target_records if c.expires > 0]

            if exp_candidates:
                min_exp = min(exp_candidates)
                diff = min_exp - now
                diff_hours = max(0.0, round(diff / 3600.0, 1))
                diff_days = max(0.0, round(diff / 86400.0, 1))
                try:
                    date_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(min_exp))
                except Exception:
                    date_str = str(min_exp)

                if diff <= 0:
                    status = CookieStatus.EXPIRED
                    details = f"Куки YouTube истекли ({date_str})"
                elif diff < 86400:
                    status = CookieStatus.EXPIRING
                    details = f"Куки YouTube истекают через {diff_hours} ч. ({date_str})"
                else:
                    status = CookieStatus.FRESH
                    details = f"Куки YouTube активны (осталось {diff_days} дн., до {date_str})"
            else:
                min_exp = None
                diff_hours = None
                diff_days = None
                date_str = None
                status = CookieStatus.FRESH
                details = "Куки YouTube активны (сессионные)"

            if not is_authenticated:
                details += " [гостевой режим]"

            return PlatformCookieInfo(
                platform="youtube",
                status=status,
                has_cookies=True,
                is_authenticated=is_authenticated,
                total_count=total_count,
                expires_at=min_exp,
                expires_in_hours=diff_hours,
                expires_in_days=diff_days,
                expires_date_str=date_str,
                present_keys=present_keys,
                missing_keys=missing_keys,
                details=details,
            )

    def get_cookies_dict(self, domain: Optional[str] = "youtube") -> Dict[str, str]:
        with self._lock:
            res: Dict[str, str] = {}
            for c in self._cookies:
                if c.is_expired:
                    continue
                if self._matches_domain(c.domain, domain):
                    res[c.name] = c.value
            return res

    def get_cookie_header(self, domain: Optional[str] = "youtube") -> str:
        cookies_dict = self.get_cookies_dict(domain=domain)
        if not cookies_dict:
            return ""
        return "; ".join(f"{k}={v}" for k, v in cookies_dict.items())

    def get_youtube_auth_headers(
        self,
        origin: str = "https://www.youtube.com",
        include_cookies: bool = True,
    ) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        yt_cookies = self.get_cookies_dict(domain="youtube")
        sapisid = (
            yt_cookies.get("SAPISID")
            or yt_cookies.get("__Secure-3PAPISID")
            or yt_cookies.get("__Secure-1PAPISID")
        )
        if sapisid:
            now_ts = str(int(time.time()))
            payload = f"{now_ts} {sapisid} {origin}"
            digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()
            headers["Authorization"] = f"SAPISIDHASH {now_ts}_{digest}"
            headers["X-Origin"] = origin

        if include_cookies:
            cookie_hdr = self.get_cookie_header(domain="youtube")
            if cookie_hdr:
                headers["Cookie"] = cookie_hdr
        return headers

    def get_netscape_text(self) -> str:
        with self._lock:
            return self._raw_netscape_text or "# Netscape HTTP Cookie File\n"

    def export_netscape_file(self, target_dir: Optional[Path] = None) -> Path:
        """Creates an ephemeral Netscape file in %LOCALAPPDATA%\\yt-dlp-wrapper\\tmp."""
        with self._lock:
            dest_dir = target_dir or get_app_tmp_dir()
            dest_dir.mkdir(parents=True, exist_ok=True)
            file_path = dest_dir / f"tmp_cookies_{uuid.uuid4().hex[:8]}.txt"
            file_path.write_text(self._raw_netscape_text or "# Netscape HTTP Cookie File\n", encoding="utf-8")
            return file_path

    @contextlib.contextmanager
    def netscape_temp_file(self) -> Generator[Path, None, None]:
        """Context manager creating an ephemeral cookies file and deleting it in finally."""
        temp_path = self.export_netscape_file()
        try:
            yield temp_path
        finally:
            try:
                if temp_path.exists():
                    temp_path.unlink(missing_ok=True)
            except Exception:
                pass

    def refresh(self, timeout: int = 30, allow_restart: bool = False) -> bool:
        if not self._refresh_lock.acquire(blocking=False):
            if not self._refresh_lock.acquire(timeout=timeout):
                return False
            self._refresh_lock.release()
            self.load()
            return self.is_ready

        try:
            now = time.time()
            if now - self._last_refresh_time < 10.0:
                self.load()
                return self.is_ready
            self._last_refresh_time = now

            from . import cookhook
            res = cookhook.extract_cookies(allow_restart=allow_restart, headless=True, store=self.store)
            self.load()
            return bool(res.success and self.is_ready)
        except Exception:
            self.load()
            return self.is_ready
        finally:
            self._refresh_lock.release()

    def get_account_info(self) -> Optional[Any]:
        if not self._raw_netscape_text:
            return None
        try:
            from . import cookhook
            return cookhook.verify_youtube_account(self._raw_netscape_text)
        except Exception:
            return None


_manager_lock = threading.Lock()
_manager_instance: Optional[CookieManager] = None


def get_cookie_manager(store: Optional[RegistryStore] = None, force_reload: bool = False) -> CookieManager:
    global _manager_instance
    if store is not None:
        return CookieManager(store=store)
    if _manager_instance is None or force_reload:
        with _manager_lock:
            if _manager_instance is None or force_reload:
                _manager_instance = CookieManager()
    return _manager_instance
