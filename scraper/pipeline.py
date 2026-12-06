# -*- coding: utf-8 -*-
"""
scraper/pipeline.py
Hedged parallel scraping pipeline strictly for YouTube & YouTube Music.
- Supports honest cooperative cancellation via cancel_event (returns within <=100ms).
- Works with either a direct ProxyManager/CookieManager OR remote daemon proxy/cookie adapters
  (so the UI process never spawns its own _libbox or duplicate CookieManager).
"""

from __future__ import annotations

import time
import logging
import threading
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from typing import Optional, Dict, Any

from core.config import is_direct_allowed_for_service
from .models import MediaMetadata, ScrapeResult, Platform
from .youtube import YouTubeScraper
from .ytdlp_fallback import YtdlpFallback
from .session import GeoBlockError, RateLimitError, ScraperNetworkError
from .cache import MetadataCache, get_metadata_cache

logger = logging.getLogger("scraper.pipeline")


class ScraperPipeline:
    def __init__(
        self,
        proxy_manager: Optional[Any] = None,
        cookie_manager: Optional[Any] = None,
        cache: Optional[MetadataCache] = None,
        max_retries: int = 3,
    ):
        self.proxy_manager = proxy_manager
        self.cookie_manager = cookie_manager
        self.cache = cache if cache is not None else get_metadata_cache()
        self.max_retries = max_retries
        self.youtube_scraper = YouTubeScraper(cookie_manager=self.cookie_manager)
        self.ytdlp_fallback = YtdlpFallback(cookie_manager=self.cookie_manager)
        self._executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="ScraperPipeline")

    def set_providers(self, proxy_manager: Optional[Any] = None, cookie_manager: Optional[Any] = None) -> None:
        if proxy_manager is not None:
            self.proxy_manager = proxy_manager
        if cookie_manager is not None:
            self.cookie_manager = cookie_manager
            self.youtube_scraper.cookie_manager = cookie_manager
            self.ytdlp_fallback.cookie_manager = cookie_manager

    def close(self) -> None:
        if self._executor:
            self._executor.shutdown(wait=False, cancel_futures=True)

    def detect_platform(self, url: str) -> Platform:
        u = (url or "").strip().lower()
        if "music.youtube.com" in u:
            return Platform.YOUTUBE_MUSIC
        if "youtube.com" in u or "youtu.be" in u:
            return Platform.YOUTUBE
        return Platform.OTHER

    def is_direct_allowed(self, service: str) -> bool:
        if self.proxy_manager and hasattr(self.proxy_manager, "is_direct_allowed"):
            return bool(self.proxy_manager.is_direct_allowed(service))
        return is_direct_allowed_for_service(service)

    def scrape(
        self,
        url: str,
        force_proxy: bool = False,
        extract_flat: bool = False,
        use_cache: bool = True,
        mode: str = "auto",
        cancel_event: Optional[threading.Event] = None,
    ) -> ScrapeResult:
        if cancel_event and cancel_event.is_set():
            return ScrapeResult(success=False, error="Скрапинг отменен", error_code="CANCELLED", attempts=0, elapsed_ms=0)

        if self.proxy_manager and getattr(self.proxy_manager, "is_syncing", False) is True:
            return ScrapeResult(success=False, error="Выполняется обновление пула прокси...", error_code="PROXY_SYNCING")

        if use_cache and self.cache is not None:
            cached_meta = self.cache.get(url)
            if cached_meta is not None:
                return ScrapeResult(
                    success=True,
                    data=cached_meta,
                    attempts=0,
                    used_proxy=cached_meta.used_proxy,
                    proxy_country=cached_meta.proxy_region,
                    proxy_node_tag=cached_meta.proxy_node_tag,
                    cached=True,
                    elapsed_ms=0,
                )

        t0 = time.time()
        platform = self.detect_platform(url)
        norm_mode = (mode or "auto").lower().replace("-", "_")

        if norm_mode in ("ytdlp", "only_ytdlp") or platform == Platform.OTHER:
            res = self._scrape_ytdlp_only(url, force_proxy=force_proxy, extract_flat=extract_flat, t0=t0, cancel_event=cancel_event)
        else:
            res = self._race_scrape_youtube(
                url,
                is_music=(platform == Platform.YOUTUBE_MUSIC),
                force_proxy=force_proxy,
                t0=t0,
                mode=norm_mode,
                cancel_event=cancel_event,
            )

        if res.success and res.data and res.data.has_rich_formats and use_cache and self.cache is not None:
            self.cache.set(url, res.data)
        return res

    extract = scrape

    def _race_scrape_youtube(
        self,
        url: str,
        is_music: bool,
        force_proxy: bool,
        t0: float,
        mode: str = "auto",
        cancel_event: Optional[threading.Event] = None,
    ) -> ScrapeResult:
        proxy_url = self._ensure_proxy_running()
        service_key = "youtube_music" if is_music else "youtube"
        direct_allowed = self.is_direct_allowed(service_key) and not force_proxy

        if not direct_allowed and not proxy_url:
            return ScrapeResult(
                success=False,
                error=f"Direct запрещен для {service_key}, а рабочий прокси недоступен (обновите пул прокси).",
                error_code="PROXY_UNAVAILABLE",
                attempts=0,
                used_proxy=False,
                elapsed_ms=0,
            )
        if not direct_allowed:
            force_proxy = True

        race_cancel = threading.Event()
        futures: Dict[Any, str] = {}
        completed_tasks = 0
        errors: Dict[str, str] = {}
        winner_meta: Optional[MediaMetadata] = None
        winner_worker: Optional[str] = None
        fallback_meta: Optional[MediaMetadata] = None
        fallback_worker: Optional[str] = None
        allow_ytdlp = mode not in ("scraper", "only_scraper")

        try:
            profiles = ("VISIONOS", "WEB_REMIX") if is_music else ("VISIONOS", "WEB")
            if direct_allowed:
                # When direct is allowed, try direct first so a proxy response never hijacks
                # direct downloads; Safe-Hop proxy rescue below still triggers if direct fails.
                for prof in profiles:
                    futures[self._executor.submit(self.youtube_scraper.scrape, url, None, None, 4.5, prof)] = f"innertube:direct_{prof.lower()}"
            elif proxy_url:
                for prof in profiles:
                    futures[self._executor.submit(self.youtube_scraper.scrape, url, None, proxy_url, 4.8, prof)] = f"innertube:proxy_{prof.lower()}"
            if allow_ytdlp:
                ydl_px = proxy_url if (not direct_allowed or force_proxy) else None
                if direct_allowed or ydl_px:
                    futures[self._executor.submit(self.ytdlp_fallback.extract, url, ydl_px, False, race_cancel)] = "ytdlp_core"

            pending = set(futures.keys())
            while pending:
                if cancel_event and cancel_event.is_set():
                    race_cancel.set()
                    for f in pending:
                        f.cancel()
                    return ScrapeResult(
                        success=False,
                        error="Скрапинг отменен",
                        error_code="CANCELLED",
                        attempts=completed_tasks,
                        elapsed_ms=round((time.time() - t0) * 1000),
                    )

                done, pending = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
                for future in done:
                    worker_name = futures[future]
                    completed_tasks += 1
                    try:
                        meta = future.result()
                        if not meta:
                            continue
                        has_media = bool(meta.formats or (meta.is_playlist and meta.entries) or meta.direct_url)
                        if has_media:
                            if meta.has_rich_formats:
                                winner_meta = meta
                                winner_worker = worker_name
                                race_cancel.set()
                                for f in pending:
                                    f.cancel()
                                pending.clear()
                                break
                            elif not fallback_meta:
                                fallback_meta = meta
                                fallback_worker = worker_name
                        else:
                            errors[worker_name] = "Пустой список форматов"
                    except Exception as e:
                        errors[worker_name] = str(e)
        finally:
            race_cancel.set()
            for f in futures:
                f.cancel()

        if cancel_event and cancel_event.is_set():
            return ScrapeResult(
                success=False,
                error="Скрапинг отменен",
                error_code="CANCELLED",
                attempts=completed_tasks,
                elapsed_ms=round((time.time() - t0) * 1000),
            )

        if winner_meta and winner_worker:
            elapsed = round((time.time() - t0) * 1000)
            winner_meta.elapsed_ms = elapsed
            winner_meta.extractor = f"{winner_meta.source}:{winner_worker}"
            used_px = "proxy" in winner_worker or (winner_worker == "ytdlp_core" and bool(proxy_url if (not direct_allowed or force_proxy) else None))
            winner_meta.used_proxy = used_px
            if used_px:
                winner_meta.proxy_region = self._get_current_country()
                winner_meta.used_proxy_url = proxy_url
                winner_meta.proxy_node_tag = self._get_current_node_tag()
            elif proxy_url:
                winner_meta.used_proxy_url = proxy_url
            return ScrapeResult(
                success=True,
                data=winner_meta,
                attempts=completed_tasks,
                used_proxy=used_px,
                proxy_country=winner_meta.proxy_region,
                proxy_node_tag=winner_meta.proxy_node_tag,
                elapsed_ms=elapsed,
            )

        # Safe-Hop proxy rotation retries (also runs if initial race only got 360p SABR fallback)
        for retry_idx in range(max(1, self.max_retries)):
            if cancel_event and cancel_event.is_set():
                return ScrapeResult(success=False, error="Скрапинг отменен", error_code="CANCELLED", attempts=completed_tasks, elapsed_ms=round((time.time() - t0) * 1000))

            safe_c = self._rotate_safe_proxy() or self._rotate_proxy()
            completed_tasks += 1
            rescue_px = self._ensure_proxy_running()
            if not rescue_px:
                break

            profiles_to_try = ("VISIONOS", "WEB_REMIX", "WEB") if is_music else ("VISIONOS", "WEB")
            node_unusable = False
            for prof in profiles_to_try:
                if cancel_event and cancel_event.is_set():
                    return ScrapeResult(success=False, error="Скрапинг отменен", error_code="CANCELLED", attempts=completed_tasks, elapsed_ms=round((time.time() - t0) * 1000))
                try:
                    rescue_meta = self.youtube_scraper.scrape(url, proxy_url=rescue_px, timeout=3.5, client_profile=prof)
                    if rescue_meta and rescue_meta.has_rich_formats:
                        elapsed = round((time.time() - t0) * 1000)
                        rescue_meta.elapsed_ms = elapsed
                        rescue_meta.extractor = f"innertube:rescue_{prof.lower()}"
                        rescue_meta.used_proxy = True
                        rescue_meta.used_proxy_url = rescue_px
                        rescue_meta.proxy_region = safe_c or self._get_current_country()
                        rescue_meta.proxy_node_tag = self._get_current_node_tag()
                        return ScrapeResult(
                            success=True,
                            data=rescue_meta,
                            attempts=completed_tasks,
                            used_proxy=True,
                            proxy_country=rescue_meta.proxy_region,
                            proxy_node_tag=rescue_meta.proxy_node_tag,
                            elapsed_ms=elapsed,
                        )
                    elif rescue_meta and (rescue_meta.formats or rescue_meta.direct_url) and not fallback_meta:
                        fallback_meta = rescue_meta
                        fallback_worker = f"rescue_{prof.lower()}"
                except (ScraperNetworkError, RateLimitError, GeoBlockError) as e:
                    errors[f"rescue_{prof}_{retry_idx}"] = str(e)
                    node_unusable = True
                    break
                except Exception as e:
                    errors[f"rescue_{prof}_{retry_idx}"] = str(e)

            if node_unusable or not allow_ytdlp:
                continue
            if cancel_event and cancel_event.is_set():
                return ScrapeResult(success=False, error="Скрапинг отменен", error_code="CANCELLED", attempts=completed_tasks, elapsed_ms=round((time.time() - t0) * 1000))

            try:
                fb_meta = self.ytdlp_fallback.extract(url, proxy_url=rescue_px, cancel_event=cancel_event)
                if fb_meta and fb_meta.has_rich_formats:
                    elapsed = round((time.time() - t0) * 1000)
                    fb_meta.elapsed_ms = elapsed
                    fb_meta.used_proxy = True
                    fb_meta.used_proxy_url = rescue_px
                    fb_meta.proxy_region = safe_c or self._get_current_country()
                    fb_meta.proxy_node_tag = self._get_current_node_tag()
                    fb_meta.extractor = "ytdlp_fallback:rescue"
                    return ScrapeResult(
                        success=True,
                        data=fb_meta,
                        attempts=completed_tasks,
                        used_proxy=True,
                        proxy_country=fb_meta.proxy_region,
                        proxy_node_tag=fb_meta.proxy_node_tag,
                        elapsed_ms=elapsed,
                    )
                elif fb_meta and (fb_meta.formats or fb_meta.direct_url) and not fallback_meta:
                    fallback_meta = fb_meta
                    fallback_worker = "ytdlp_rescue"
            except Exception as e:
                errors[f"rescue_ytdlp_{retry_idx}"] = str(e)

        # Last-resort degraded fallback (e.g. 360p only) after all Safe-Hop rotations failed to yield rich formats
        if fallback_meta and fallback_worker:
            elapsed = round((time.time() - t0) * 1000)
            fallback_meta.elapsed_ms = elapsed
            fallback_meta.extractor = f"{fallback_meta.source}:{fallback_worker}"
            used_px = "proxy" in fallback_worker or "rescue" in fallback_worker or bool(proxy_url if (not direct_allowed or force_proxy) else None)
            fallback_meta.used_proxy = used_px
            if used_px:
                fallback_meta.proxy_region = self._get_current_country()
                fallback_meta.used_proxy_url = proxy_url
                fallback_meta.proxy_node_tag = self._get_current_node_tag()
            return ScrapeResult(
                success=True,
                data=fallback_meta,
                attempts=completed_tasks,
                used_proxy=used_px,
                proxy_country=fallback_meta.proxy_region,
                proxy_node_tag=fallback_meta.proxy_node_tag,
                elapsed_ms=elapsed,
            )

        is_age = any(
            any(tok in str(err).lower() for tok in ("confirm your age", "inappropriate for some users", "возрастное ограничение", "age-restricted"))
            for err in errors.values()
        )
        elapsed = round((time.time() - t0) * 1000)
        if is_age:
            return ScrapeResult(
                success=False,
                error="Требуется авторизация в YouTube (подтверждение возраста 18+)",
                error_code="AGE_GATE",
                attempts=completed_tasks,
                used_proxy=bool(proxy_url),
                elapsed_ms=elapsed,
            )

        err_msg = "; ".join(f"[{w}]: {err}" for w, err in errors.items())
        return ScrapeResult(
            success=False,
            error=f"Не удалось получить метаданные YouTube: {err_msg}",
            error_code="FAILED",
            attempts=completed_tasks,
            used_proxy=bool(proxy_url),
            elapsed_ms=elapsed,
        )

    def _scrape_ytdlp_only(
        self,
        url: str,
        force_proxy: bool,
        extract_flat: bool,
        t0: float,
        cancel_event: Optional[threading.Event] = None,
    ) -> ScrapeResult:
        platform = self.detect_platform(url)
        direct_allowed = self.is_direct_allowed(platform.value) and not force_proxy
        proxy_url = self._ensure_proxy_running() if (force_proxy or not direct_allowed) else None
        if not direct_allowed and not proxy_url:
            return ScrapeResult(
                success=False,
                error="Direct запрещен, а прокси недоступен.",
                error_code="PROXY_UNAVAILABLE",
                attempts=0,
                elapsed_ms=0,
            )
        try:
            meta = self.ytdlp_fallback.extract(url, proxy_url=proxy_url, extract_flat=extract_flat, cancel_event=cancel_event)
            elapsed = round((time.time() - t0) * 1000)
            meta.elapsed_ms = elapsed
            meta.used_proxy = bool(proxy_url)
            if proxy_url:
                meta.used_proxy_url = proxy_url
                meta.proxy_region = self._get_current_country()
                meta.proxy_node_tag = self._get_current_node_tag()
            return ScrapeResult(success=True, data=meta, attempts=1, used_proxy=bool(proxy_url), elapsed_ms=elapsed)
        except Exception as e:
            return ScrapeResult(success=False, error=str(e), attempts=1, elapsed_ms=round((time.time() - t0) * 1000))

    # --- Proxy provider helpers (works with ProxyManager or RemoteProxyAdapter) ---

    def _ensure_proxy_running(self) -> Optional[str]:
        if not self.proxy_manager:
            return None
        try:
            if hasattr(self.proxy_manager, "ensure_running"):
                if not self.proxy_manager.ensure_running():
                    return None
            return getattr(self.proxy_manager, "http_proxy_url", None)
        except Exception:
            return None

    def _rotate_proxy(self) -> Optional[str]:
        if self.proxy_manager and hasattr(self.proxy_manager, "rotate_next"):
            try:
                return self.proxy_manager.rotate_next()
            except Exception:
                return None
        return None

    def _rotate_safe_proxy(self) -> Optional[str]:
        if self.proxy_manager and hasattr(self.proxy_manager, "rotate_safe_region"):
            try:
                return self.proxy_manager.rotate_safe_region()
            except Exception:
                return None
        return None

    def _get_current_country(self) -> Optional[str]:
        return getattr(self.proxy_manager, "current_country", None) if self.proxy_manager else None

    def _get_current_node_tag(self) -> Optional[str]:
        return getattr(self.proxy_manager, "current_node_tag", None) if self.proxy_manager else None
