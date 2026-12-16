# -*- coding: utf-8 -*-
"""
daemon/clipboard_engine.py
Event-driven clipboard pre-scraper (0% CPU idle, triggered by WM_CLIPBOARDUPDATE).
Uses ONLY lightweight YouTubeScraper (InnerTube via requests) — NEVER imports yt_dlp or quickjs!
"""

from __future__ import annotations

import os
import sys
import time
import struct
import logging
import threading
import contextlib
from pathlib import Path
from typing import Optional, Callable, Dict, Set, Any, List, Iterable, Union, Generator, TYPE_CHECKING

from ui.filters import filter_media_url, FilterResult
if TYPE_CHECKING:
    from scraper.models import MediaMetadata

logger = logging.getLogger("daemon.clipboard_engine")

CF_UNICODETEXT = 13
CF_HDROP = 15
GMEM_MOVEABLE = 0x0002
GMEM_ZEROINIT = 0x0040
DROPEFFECT_COPY = 1
HWND_MESSAGE = -3


@contextlib.contextmanager
def _open_clipboard_win32(retries: int = 15, delay: float = 0.02) -> Generator[Optional[tuple[Any, Any]], None, None]:
    """
    Opens the Win32 clipboard with a valid temporary HWND_MESSAGE owner window.
    Using HWND=0 with EmptyClipboard() is explicitly documented as unreliable by MSDN
    and causes SetClipboardData/GetClipboardData to fail with ERROR_CLIPBOARD_NOT_OPEN.
    """
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterClipboardFormatW.restype = wintypes.UINT
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    hwnd = user32.CreateWindowExW(
        0, "STATIC", "", 0, 0, 0, 0, 0, wintypes.HWND(HWND_MESSAGE), 0, 0, 0
    )
    opened = False
    try:
        for _ in range(retries):
            if user32.OpenClipboard(hwnd or 0):
                opened = True
                break
            time.sleep(delay)
        if not opened:
            yield None
            return
        yield (user32, kernel32)
    finally:
        if opened:
            try:
                user32.CloseClipboard()
            except Exception:
                pass
        if hwnd:
            try:
                user32.DestroyWindow(hwnd)
            except Exception:
                pass


def get_clipboard_text_win32() -> Optional[str]:
    if sys.platform != "win32":
        return None
    import ctypes

    with _open_clipboard_win32(retries=6, delay=0.02) as ctx:
        if not ctx:
            return None
        user32, kernel32 = ctx
        try:
            handle = user32.GetClipboardData(CF_UNICODETEXT)
            if not handle:
                return None
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return None
            try:
                return ctypes.wstring_at(ptr)
            finally:
                kernel32.GlobalUnlock(handle)
        except Exception:
            return None


def set_clipboard_text_win32(text: str) -> bool:
    if sys.platform != "win32" or text is None:
        return False

    raw_bytes = (text + "\0").encode("utf-16le")
    with _open_clipboard_win32() as ctx:
        if not ctx:
            return False
        user32, kernel32 = ctx
        try:
            user32.EmptyClipboard()
            return _alloc_and_set_clipboard_bytes(user32, kernel32, CF_UNICODETEXT, raw_bytes)
        except Exception:
            return False


def _alloc_and_set_clipboard_bytes(user32: Any, kernel32: Any, fmt: int, payload: bytes) -> bool:
    import ctypes

    h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE | GMEM_ZEROINIT, len(payload))
    if not h_mem:
        return False
    ptr = kernel32.GlobalLock(h_mem)
    if not ptr:
        kernel32.GlobalFree(h_mem)
        return False
    try:
        ctypes.memmove(ptr, payload, len(payload))
    finally:
        kernel32.GlobalUnlock(h_mem)
    if not user32.SetClipboardData(fmt, h_mem):
        kernel32.GlobalFree(h_mem)
        return False
    return True


def copy_files_to_clipboard_win32(paths: Union[str, Path, Iterable[Union[str, Path]]]) -> bool:
    """
    Copies one or more existing files to the Windows clipboard using standard Shell formats:
    - CF_HDROP (UTF-16LE DROPFILES) for Explorer, Telegram, CapCut, Discord, browsers, etc.
    - Preferred DropEffect (DROPEFFECT_COPY = 1) so targets treat it as a copy operation.
    - FileNameW (single-file UTF-16LE path) for apps expecting legacy single-file format.
    Intentionally omits CF_UNICODETEXT so messengers/editors paste the file, not its path string.
    """
    if sys.platform != "win32" or not paths:
        return False

    if isinstance(paths, (str, Path)):
        raw_list = [paths]
    else:
        raw_list = list(paths)

    resolved: List[str] = []
    for item in raw_list:
        if not item:
            continue
        try:
            p = Path(str(item)).resolve()
            if p.is_file():
                resolved.append(os.path.normpath(str(p)))
        except Exception:
            continue

    if not resolved:
        return False

    # DROPFILES header (20 bytes): pFiles=20, pt=(0,0), fNC=0, fWide=1
    dropfiles_header = struct.pack("<IiiII", 20, 0, 0, 0, 1)
    files_blob = ("\0".join(resolved) + "\0\0").encode("utf-16le")
    hdrop_payload = dropfiles_header + files_blob
    effect_payload = struct.pack("<I", DROPEFFECT_COPY)
    filename_w_payload = (resolved[0] + "\0").encode("utf-16le")

    with _open_clipboard_win32() as ctx:
        if not ctx:
            return False
        user32, kernel32 = ctx
        try:
            user32.EmptyClipboard()
            if not _alloc_and_set_clipboard_bytes(user32, kernel32, CF_HDROP, hdrop_payload):
                return False

            fmt_effect = user32.RegisterClipboardFormatW("Preferred DropEffect")
            if fmt_effect:
                _alloc_and_set_clipboard_bytes(user32, kernel32, fmt_effect, effect_payload)

            fmt_fnw = user32.RegisterClipboardFormatW("FileNameW")
            if fmt_fnw:
                _alloc_and_set_clipboard_bytes(user32, kernel32, fmt_fnw, filename_w_payload)

            return True
        except Exception as e:
            logger.debug("Ошибка копирования файла в буфер обмена: %s", e)
            return False


def get_clipboard_files_win32() -> List[str]:
    """Reads file paths currently stored in CF_HDROP clipboard format."""
    if sys.platform != "win32":
        return []
    import ctypes
    from ctypes import wintypes

    shell32 = ctypes.windll.shell32
    shell32.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
    shell32.DragQueryFileW.restype = wintypes.UINT

    with _open_clipboard_win32() as ctx:
        if not ctx:
            return []
        user32, _ = ctx
        try:
            h_drop = user32.GetClipboardData(CF_HDROP)
            if not h_drop:
                return []
            count = shell32.DragQueryFileW(h_drop, 0xFFFFFFFF, None, 0)
            result: List[str] = []
            for i in range(count):
                length = shell32.DragQueryFileW(h_drop, i, None, 0)
                if length <= 0:
                    continue
                buf = ctypes.create_unicode_buffer(length + 1)
                shell32.DragQueryFileW(h_drop, i, buf, length + 1)
                if buf.value:
                    result.append(buf.value)
            return result
        except Exception:
            return []


class ClipboardEngine:
    """
    Event-driven clipboard pre-scraper (zero background polling thread).
    Only invoked when Windows posts WM_CLIPBOARDUPDATE.
    """

    def __init__(
        self,
        proxy_fn: Optional[Callable[[], Optional[str]]] = None,
        cookie_manager: Optional[Any] = None,
        direct_allowed_fn: Optional[Callable[[str], bool]] = None,
        scraper_fn: Optional[Callable[[str], Any]] = None,
        on_after_scrape: Optional[Callable[[], None]] = None,
        max_cache_size: int = 8,
        cache_ttl_seconds: float = 300.0,
    ):
        self.proxy_fn = proxy_fn
        self.cookie_manager = cookie_manager
        self.direct_allowed_fn = direct_allowed_fn
        self.scraper_fn = scraper_fn
        self.on_after_scrape = on_after_scrape
        self.max_cache_size = max(1, int(max_cache_size))
        self.cache_ttl_seconds = max(0.0, float(cache_ttl_seconds))

        self.last_clipboard_text: str = ""
        self._metadata_cache: Dict[str, tuple[float, MediaMetadata]] = {}
        self._cache_keys_order: List[List[str]] = []
        self._active_scrapes: Set[str] = set()
        self._lock = threading.RLock()
        self._enabled = True

    def stop(self) -> None:
        self._enabled = False

    def clear(self) -> None:
        with self._lock:
            self._metadata_cache.clear()
            self._cache_keys_order.clear()

    def _prune_expired_locked(self, now: Optional[float] = None) -> None:
        if self.cache_ttl_seconds <= 0.0 or not self._metadata_cache:
            return
        cur = time.monotonic() if now is None else now
        expired_keys = [k for k, (exp, _) in self._metadata_cache.items() if exp > 0.0 and cur > exp]
        if not expired_keys:
            return
        exp_set = set(expired_keys)
        for k in expired_keys:
            self._metadata_cache.pop(k, None)
        self._cache_keys_order = [
            grp for grp in self._cache_keys_order
            if any(k not in exp_set and k in self._metadata_cache for k in grp)
        ]

    def get_metadata(self, url_or_id: str) -> Optional[MediaMetadata]:
        if not url_or_id:
            return None
        with self._lock:
            self._prune_expired_locked()
            entry = self._metadata_cache.get(url_or_id)
            if entry is not None:
                return entry[1]
            filt = filter_media_url(url_or_id)
            if filt.is_valid:
                if filt.clean_url and filt.clean_url in self._metadata_cache:
                    return self._metadata_cache[filt.clean_url][1]
                if filt.media_id and filt.media_id in self._metadata_cache:
                    return self._metadata_cache[filt.media_id][1]
        return None

    def on_clipboard_event(self, text_override: Optional[str] = None) -> None:
        """Triggered by WM_CLIPBOARDUPDATE (or unit tests with text_override)."""
        if not self._enabled:
            return
        raw_text = text_override if text_override is not None else get_clipboard_text_win32()
        if not raw_text:
            return
        text = raw_text.strip()
        if not text or text == self.last_clipboard_text:
            return
        self.last_clipboard_text = text

        filt: FilterResult = filter_media_url(text)
        if not filt.is_valid or not filt.clean_url:
            return

        clean_url = filt.clean_url
        media_id = filt.media_id or clean_url
        platform = filt.platform or "youtube"

        with self._lock:
            self._prune_expired_locked()
            if clean_url in self._metadata_cache or media_id in self._metadata_cache:
                return
            if clean_url in self._active_scrapes:
                return
            self._active_scrapes.add(clean_url)

        threading.Thread(
            target=self._scrape_worker,
            args=(clean_url, media_id, platform),
            name=f"ClipPreScrape-{media_id[:11]}",
            daemon=True,
        ).start()

    def _scrape_worker(self, url: str, media_id: str, platform: str) -> None:
        try:
            meta: Optional[MediaMetadata] = None
            if callable(self.scraper_fn):
                from scraper.models import MediaMetadata as _MM
                res = self.scraper_fn(url)
                meta = res.data if hasattr(res, "data") else (res if isinstance(res, _MM) else None)
            else:
                # Lightweight InnerTube scrape only (never imports yt_dlp)
                from scraper.youtube import YouTubeScraper
                direct_ok = self.direct_allowed_fn(platform) if callable(self.direct_allowed_fn) else False
                proxy_url = self.proxy_fn() if callable(self.proxy_fn) else None
                if not direct_ok and not proxy_url:
                    return

                yt_scraper = YouTubeScraper(cookie_manager=self.cookie_manager)
                profile = "WEB_REMIX" if platform == "youtube_music" else "VISIONOS"

                # Prefer direct when allowed for this service (datacenter proxy IPs trigger
                # VISIONOS bot-check and degrade to 360p-only WEB SABR fallback).
                routes: List[Optional[str]] = []
                if direct_ok:
                    routes.append(None)
                if proxy_url:
                    routes.append(proxy_url)

                for route_px in routes:
                    try:
                        cand = yt_scraper.scrape(url, proxy_url=route_px, timeout=4.5, client_profile=profile)
                        if cand and cand.has_rich_formats:
                            if route_px:
                                cand.used_proxy = True
                                cand.used_proxy_url = route_px
                            meta = cand
                            break
                    except Exception:
                        continue

            if meta and meta.has_rich_formats:
                with self._lock:
                    now = time.monotonic()
                    self._prune_expired_locked(now)
                    expires_at = (now + self.cache_ttl_seconds) if self.cache_ttl_seconds > 0.0 else 0.0
                    keys = list(dict.fromkeys(k for k in (url, media_id, getattr(meta, "id", None)) if k))
                    for k in keys:
                        self._metadata_cache[k] = (expires_at, meta)
                    self._cache_keys_order.append(keys)
                    while len(self._cache_keys_order) > self.max_cache_size:
                        old_keys = self._cache_keys_order.pop(0)
                        for ok in old_keys:
                            self._metadata_cache.pop(ok, None)
                logger.info("Предзагружены метаданные из буфера: %s (%s)", media_id, meta.title[:50])
        except Exception as e:
            logger.debug("Фоновый пре-скрапинг %s пропущен: %s", media_id, e)
        finally:
            with self._lock:
                self._active_scrapes.discard(url)
            if callable(self.on_after_scrape):
                try:
                    self.on_after_scrape()
                except Exception:
                    pass
