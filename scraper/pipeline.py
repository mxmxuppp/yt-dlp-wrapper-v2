# -*- coding: utf-8 -*-
"""
scraper/pipeline.py
Hedged parallel scraping pipeline strictly for YouTube & YouTube Music.
- Supports honest cooperative cancellation via cancel_event (returns within <=100ms).
- Works with either a direct ProxyManager/CookieManager OR remote daemon proxy/cookie adapters
  (so the UI process never spawns its own _libbox or duplicate CookieManager).
"""

from __future__ import annotations

import inspect
import time
import queue
import logging
import threading
from typing import Optional, Dict, Any, List, Set, Tuple, Callable

from core.config import is_direct_allowed_for_service
from .models import MediaMetadata, ScrapeResult, Platform
from .youtube import YouTubeScraper
from .ytdlp_fallback import YtdlpFallback
from .session import GeoBlockError, RateLimitError, ScraperNetworkError
from .cache import MetadataCache, get_metadata_cache

logger = logging.getLogger("scraper.pipeline")

DEFAULT_OVERALL_SCRAPE_TIMEOUT = 28.0
INNERTUBE_INITIAL_PHASE_TIMEOUT = 7.5
INNERTUBE_RESCUE_PHASE_TIMEOUT = 4.5
YTDLP_INITIAL_PHASE_TIMEOUT = 12.0
YTDLP_RESCUE_PHASE_TIMEOUT = 9.0
MAX_CONCURRENT_YTDLP_FALLBACKS = 4


def _is_playlist_only_url(url: str) -> bool:
    low = (url or "").strip().lower()
    if "/playlist" in low:
        return True
    if "list=" in low and "v=" not in low and "youtu.be/" not in low and "/shorts/" not in low and "/live/" not in low and "/embed/" not in low:
        return True
    return False


class ScraperPipeline:
    def __init__(
        self,
        proxy_manager: Optional[Any] = None,
        cookie_manager: Optional[Any] = None,
        cache: Optional[MetadataCache] = None,
        max_retries: int = 3,
        overall_timeout: float = DEFAULT_OVERALL_SCRAPE_TIMEOUT,
    ):
        self.proxy_manager = proxy_manager
        self.cookie_manager = cookie_manager
        self.cache = cache if cache is not None else get_metadata_cache()
        self.max_retries = max_retries
        self.overall_timeout = max(2.0, float(overall_timeout))
        self.youtube_scraper = YouTubeScraper(cookie_manager=self.cookie_manager)
        self.ytdlp_fallback = YtdlpFallback(cookie_manager=self.cookie_manager)
        self._ytdlp_sem = threading.Semaphore(MAX_CONCURRENT_YTDLP_FALLBACKS)
        self._closed = False

    def set_providers(self, proxy_manager: Optional[Any] = None, cookie_manager: Optional[Any] = None) -> None:
        if proxy_manager is not None:
            self.proxy_manager = proxy_manager
        if cookie_manager is not None:
            self.cookie_manager = cookie_manager
            self.youtube_scraper.cookie_manager = cookie_manager
            self.ytdlp_fallback.cookie_manager = cookie_manager

    def close(self) -> None:
        self._closed = True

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

    @staticmethod
    def _run_tasks_with_deadline(
        tasks: List[Tuple[str, Callable[[], Any]]],
        cancel_event: Optional[threading.Event],
        deadline: float,
        stop_on_rich: bool = True,
    ) -> Dict[str, Any]:
        """
        Runs tasks in isolated daemon threads (never starving a fixed ThreadPoolExecutor)
        and returns as soon as a rich result arrives, all tasks finish, cancel_event fires,
        or deadline expires.
        """
        out: Dict[str, Any] = {
            "winner_meta": None,
            "winner_worker": None,
            "fallback_meta": None,
            "fallback_worker": None,
            "errors": {},
            "exceptions": {},
            "completed": 0,
            "cancelled": False,
            "timed_out": False,
        }
        if not tasks:
            return out

        res_queue: queue.Queue = queue.Queue()
        total = len(tasks)

        for worker_name, fn in tasks:
            def _runner(wname: str = worker_name, func: Callable[[], Any] = fn) -> None:
                try:
                    val = func()
                    res_queue.put((wname, val, None))
                except BaseException as exc:  # noqa: BLE001
                    res_queue.put((wname, None, exc))

            threading.Thread(target=_runner, name=f"Scrape-{worker_name}", daemon=True).start()

        received = 0
        while received < total:
            if cancel_event and cancel_event.is_set():
                out["cancelled"] = True
                return out

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                out["timed_out"] = True
                return out

            try:
                worker_name, meta, exc = res_queue.get(timeout=min(0.05, remaining))
            except queue.Empty:
                continue

            received += 1
            out["completed"] += 1

            if exc is not None:
                out["errors"][worker_name] = str(exc)
                out["exceptions"][worker_name] = exc
                continue

            if not meta:
                continue

            has_media = bool(meta.formats or (meta.is_playlist and meta.entries) or meta.direct_url)
            if has_media:
                if meta.has_rich_formats and stop_on_rich:
                    out["winner_meta"] = meta
                    out["winner_worker"] = worker_name
                    return out
                if out["fallback_meta"] is None:
                    out["fallback_meta"] = meta
                    out["fallback_worker"] = worker_name
            else:
                out["errors"][worker_name] = "Пустой список форматов"

        return out

    def _run_ytdlp_bounded(
        self,
        url: str,
        proxy_url: Optional[str],
        extract_flat: bool,
        cancel_event: Optional[threading.Event],
        phase_deadline: float,
        worker_name: str = "ytdlp_core",
    ) -> Dict[str, Any]:
        """Runs YtdlpFallback.extract in an isolated daemon thread with semaphore & hard deadline."""
        local_cancel = threading.Event()

        def _guarded_extract() -> Any:
            acquired = False
            while not acquired:
                if local_cancel.is_set() or (cancel_event and cancel_event.is_set()):
                    raise RuntimeError("Запрос отменен")
                rem = phase_deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("Превышен таймаут ожидания слота yt-dlp")
                acquired = self._ytdlp_sem.acquire(timeout=min(0.05, rem))
            try:
                if local_cancel.is_set() or (cancel_event and cancel_event.is_set()):
                    raise RuntimeError("Запрос отменен")
                extract_fn = self.ytdlp_fallback.extract
                try:
                    sig_params = inspect.signature(extract_fn).parameters
                    accepts_deadline = "deadline" in sig_params or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
                    )
                except (TypeError, ValueError):
                    accepts_deadline = False
                if accepts_deadline:
                    return extract_fn(
                        url,
                        proxy_url,
                        extract_flat,
                        local_cancel,
                        deadline=phase_deadline,
                    )
                return extract_fn(
                    url,
                    proxy_url,
                    extract_flat,
                    local_cancel,
                )
            finally:
                self._ytdlp_sem.release()

        # Bridge external cancel_event into local_cancel during wait loop
        merged_cancel = cancel_event
        try:
            res = self._run_tasks_with_deadline(
                [(worker_name, _guarded_extract)],
                cancel_event=merged_cancel,
                deadline=phase_deadline,
                stop_on_rich=True,
            )
            return res
        finally:
            local_cancel.set()

    def scrape(
        self,
        url: str,
        force_proxy: bool = False,
        extract_flat: bool = False,
        use_cache: bool = True,
        mode: str = "auto",
        cancel_event: Optional[threading.Event] = None,
        timeout: Optional[float] = None,
    ) -> ScrapeResult:
        if cancel_event and cancel_event.is_set():
            return ScrapeResult(success=False, error="Скрапинг отменен", error_code="CANCELLED", attempts=0, elapsed_ms=0)

        if (
            self.proxy_manager
            and getattr(self.proxy_manager, "is_syncing", False) is True
            and not getattr(self.proxy_manager, "is_running", False)
        ):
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
        effective_timeout = max(1.0, float(timeout)) if timeout is not None else self.overall_timeout
        overall_deadline = time.monotonic() + effective_timeout
        platform = self.detect_platform(url)
        norm_mode = (mode or "auto").lower().replace("-", "_")
        effective_flat = bool(extract_flat or _is_playlist_only_url(url))

        if norm_mode in ("ytdlp", "only_ytdlp") or platform == Platform.OTHER:
            res = self._scrape_ytdlp_only(
                url,
                force_proxy=force_proxy,
                extract_flat=effective_flat,
                t0=t0,
                cancel_event=cancel_event,
                overall_deadline=overall_deadline,
            )
        else:
            res = self._race_scrape_youtube(
                url,
                is_music=(platform == Platform.YOUTUBE_MUSIC),
                force_proxy=force_proxy,
                extract_flat=effective_flat,
                t0=t0,
                mode=norm_mode,
                cancel_event=cancel_event,
                overall_deadline=overall_deadline,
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
        extract_flat: bool = False,
        overall_deadline: Optional[float] = None,
    ) -> ScrapeResult:
        if overall_deadline is None:
            overall_deadline = time.monotonic() + self.overall_timeout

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

        completed_tasks = 0
        errors: Dict[str, str] = {}
        winner_meta: Optional[MediaMetadata] = None
        winner_worker: Optional[str] = None
        fallback_meta: Optional[MediaMetadata] = None
        fallback_worker: Optional[str] = None
        allow_ytdlp = mode not in ("scraper", "only_scraper")
        any_timeout = False

        # Phase 1: Fast InnerTube-only parallel race (avoids spawning zombie yt-dlp threads on normal scrapes)
        profiles = ("VISIONOS", "WEB_REMIX") if is_music else ("VISIONOS", "WEB")
        innertube_tasks: List[Tuple[str, Callable[[], Any]]] = []
        if direct_allowed:
            # When direct is allowed, try direct first so a proxy response never hijacks
            # direct downloads; Safe-Hop proxy rescue below still triggers if direct fails.
            for prof in profiles:
                innertube_tasks.append((
                    f"innertube:direct_{prof.lower()}",
                    lambda p=prof: self.youtube_scraper.scrape(url, None, None, 4.5, p),
                ))
        elif proxy_url:
            for prof in profiles:
                innertube_tasks.append((
                    f"innertube:proxy_{prof.lower()}",
                    lambda p=prof: self.youtube_scraper.scrape(url, None, proxy_url, 4.8, p),
                ))

        phase1_deadline = min(overall_deadline, time.monotonic() + INNERTUBE_INITIAL_PHASE_TIMEOUT)
        p1 = self._run_tasks_with_deadline(
            innertube_tasks,
            cancel_event=cancel_event,
            deadline=phase1_deadline,
            stop_on_rich=True,
        )
        completed_tasks += p1["completed"]
        errors.update(p1["errors"])
        if p1["cancelled"]:
            return ScrapeResult(
                success=False,
                error="Скрапинг отменен",
                error_code="CANCELLED",
                attempts=completed_tasks,
                elapsed_ms=round((time.time() - t0) * 1000),
            )
        if p1["timed_out"]:
            any_timeout = True
            errors["innertube_initial"] = "Превышен таймаут InnerTube"

        if p1["winner_meta"] and p1["winner_worker"]:
            winner_meta = p1["winner_meta"]
            winner_worker = p1["winner_worker"]
        elif p1["fallback_meta"] and p1["fallback_worker"]:
            fallback_meta = p1["fallback_meta"]
            fallback_worker = p1["fallback_worker"]

        # Phase 2: Run yt-dlp on the initial route ONLY if InnerTube didn't yield rich formats
        # and the route isn't obviously dead/rate-limited/geo-blocked.
        initial_route_unusable = p1["timed_out"] or (
            bool(p1["exceptions"])
            and all(isinstance(exc, (ScraperNetworkError, RateLimitError, GeoBlockError)) for exc in p1["exceptions"].values())
            and fallback_meta is None
        )
        if (
            winner_meta is None
            and allow_ytdlp
            and not initial_route_unusable
            and (overall_deadline - time.monotonic()) >= 2.0
        ):
            ydl_px = proxy_url if (not direct_allowed or force_proxy) else None
            if direct_allowed or ydl_px:
                p2_deadline = min(overall_deadline, time.monotonic() + YTDLP_INITIAL_PHASE_TIMEOUT)
                p2 = self._run_ytdlp_bounded(
                    url=url,
                    proxy_url=ydl_px,
                    extract_flat=extract_flat,
                    cancel_event=cancel_event,
                    phase_deadline=p2_deadline,
                    worker_name="ytdlp_core",
                )
                completed_tasks += p2["completed"]
                errors.update(p2["errors"])
                if p2["cancelled"]:
                    return ScrapeResult(
                        success=False,
                        error="Скрапинг отменен",
                        error_code="CANCELLED",
                        attempts=completed_tasks,
                        elapsed_ms=round((time.time() - t0) * 1000),
                    )
                if p2["timed_out"]:
                    any_timeout = True
                    errors["ytdlp_core"] = "Превышен таймаут yt-dlp"
                if p2["winner_meta"] and p2["winner_worker"]:
                    winner_meta = p2["winner_meta"]
                    winner_worker = p2["winner_worker"]
                elif p2["fallback_meta"] and not fallback_meta:
                    fallback_meta = p2["fallback_meta"]
                    fallback_worker = p2["fallback_worker"]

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

        # Phase 3: Safe-Hop proxy rotation retries (also runs if initial race only got 360p SABR fallback)
        tried_tags: Set[str] = set()
        init_tag = self._get_current_node_tag()
        if init_tag:
            tried_tags.add(init_tag)

        for retry_idx in range(max(1, self.max_retries)):
            if cancel_event and cancel_event.is_set():
                return ScrapeResult(success=False, error="Скрапинг отменен", error_code="CANCELLED", attempts=completed_tasks, elapsed_ms=round((time.time() - t0) * 1000))
            if time.monotonic() >= overall_deadline:
                any_timeout = True
                break

            safe_c = self._rotate_safe_proxy(exclude_tags=tried_tags) or self._rotate_proxy(exclude_tags=tried_tags)
            if hasattr(self.youtube_scraper, "invalidate_visitor_data"):
                self.youtube_scraper.invalidate_visitor_data()
            completed_tasks += 1
            rotated_tag = self._get_current_node_tag()
            if rotated_tag:
                tried_tags.add(rotated_tag)
            rescue_px = self._ensure_proxy_running()
            if not rescue_px:
                break

            if cancel_event and cancel_event.is_set():
                return ScrapeResult(success=False, error="Скрапинг отменен", error_code="CANCELLED", attempts=completed_tasks, elapsed_ms=round((time.time() - t0) * 1000))
            if time.monotonic() >= overall_deadline:
                any_timeout = True
                break

            profiles_to_try = ("VISIONOS", "WEB_REMIX", "WEB") if is_music else ("VISIONOS", "WEB")
            rescue_tasks: List[Tuple[str, Callable[[], Any]]] = [
                (
                    f"rescue_{prof.lower()}_{retry_idx}",
                    lambda p=prof, px=rescue_px: self.youtube_scraper.scrape(url, proxy_url=px, timeout=3.5, client_profile=p),
                )
                for prof in profiles_to_try
            ]
            r_deadline = min(overall_deadline, time.monotonic() + INNERTUBE_RESCUE_PHASE_TIMEOUT)
            rr = self._run_tasks_with_deadline(
                rescue_tasks,
                cancel_event=cancel_event,
                deadline=r_deadline,
                stop_on_rich=True,
            )
            completed_tasks += rr["completed"]
            errors.update(rr["errors"])
            if rr["cancelled"]:
                return ScrapeResult(success=False, error="Скрапинг отменен", error_code="CANCELLED", attempts=completed_tasks, elapsed_ms=round((time.time() - t0) * 1000))
            if rr["timed_out"]:
                any_timeout = True
                errors[f"rescue_timeout_{retry_idx}"] = "Таймаут Safe-Hop InnerTube"

            if rr["winner_meta"] and rr["winner_worker"]:
                rescue_meta = rr["winner_meta"]
                elapsed = round((time.time() - t0) * 1000)
                rescue_meta.elapsed_ms = elapsed
                rescue_meta.extractor = f"innertube:{rr['winner_worker']}"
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

            if rr["fallback_meta"] and not fallback_meta:
                fallback_meta = rr["fallback_meta"]
                fallback_worker = rr["fallback_worker"]

            node_unusable = rr["timed_out"] or any(
                isinstance(exc, (ScraperNetworkError, RateLimitError, GeoBlockError))
                for exc in rr["exceptions"].values()
            )
            if node_unusable or not allow_ytdlp:
                continue
            if cancel_event and cancel_event.is_set():
                return ScrapeResult(success=False, error="Скрапинг отменен", error_code="CANCELLED", attempts=completed_tasks, elapsed_ms=round((time.time() - t0) * 1000))
            if (overall_deadline - time.monotonic()) < 3.0:
                any_timeout = True
                break

            yr_deadline = min(overall_deadline, time.monotonic() + YTDLP_RESCUE_PHASE_TIMEOUT)
            yr = self._run_ytdlp_bounded(
                url=url,
                proxy_url=rescue_px,
                extract_flat=extract_flat,
                cancel_event=cancel_event,
                phase_deadline=yr_deadline,
                worker_name=f"rescue_ytdlp_{retry_idx}",
            )
            completed_tasks += yr["completed"]
            errors.update(yr["errors"])
            if yr["cancelled"]:
                return ScrapeResult(success=False, error="Скрапинг отменен", error_code="CANCELLED", attempts=completed_tasks, elapsed_ms=round((time.time() - t0) * 1000))
            if yr["timed_out"]:
                any_timeout = True
                errors[f"rescue_ytdlp_{retry_idx}"] = "Таймаут Safe-Hop yt-dlp"
                continue

            if yr["winner_meta"]:
                fb_meta = yr["winner_meta"]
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
            if yr["fallback_meta"] and not fallback_meta:
                fallback_meta = yr["fallback_meta"]
                fallback_worker = "ytdlp_rescue"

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

        if any_timeout and time.monotonic() >= overall_deadline:
            return ScrapeResult(
                success=False,
                error="Превышено время ожидания получения информации о медиа. Попробуйте сменить прокси-ноду или повторить.",
                error_code="TIMEOUT",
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
        overall_deadline: Optional[float] = None,
    ) -> ScrapeResult:
        if overall_deadline is None:
            overall_deadline = time.monotonic() + self.overall_timeout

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

        res = self._run_ytdlp_bounded(
            url=url,
            proxy_url=proxy_url,
            extract_flat=extract_flat,
            cancel_event=cancel_event,
            phase_deadline=overall_deadline,
            worker_name="ytdlp_only",
        )
        if res["cancelled"]:
            return ScrapeResult(success=False, error="Скрапинг отменен", error_code="CANCELLED", attempts=1, elapsed_ms=round((time.time() - t0) * 1000))
        if res["timed_out"]:
            return ScrapeResult(
                success=False,
                error="Превышено время ожидания получения информации о медиа (yt-dlp).",
                error_code="TIMEOUT",
                attempts=1,
                used_proxy=bool(proxy_url),
                elapsed_ms=round((time.time() - t0) * 1000),
            )
        meta = res["winner_meta"] or res["fallback_meta"]
        if meta:
            elapsed = round((time.time() - t0) * 1000)
            meta.elapsed_ms = elapsed
            meta.used_proxy = bool(proxy_url)
            if proxy_url:
                meta.used_proxy_url = proxy_url
                meta.proxy_region = self._get_current_country()
                meta.proxy_node_tag = self._get_current_node_tag()
            return ScrapeResult(success=True, data=meta, attempts=1, used_proxy=bool(proxy_url), elapsed_ms=elapsed)

        err = next(iter(res["errors"].values()), "Не удалось получить метаданные через yt-dlp")
        return ScrapeResult(success=False, error=err, attempts=1, elapsed_ms=round((time.time() - t0) * 1000))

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

    def _rotate_proxy(self, exclude_tags: Optional[Set[str]] = None) -> Optional[str]:
        if self.proxy_manager and hasattr(self.proxy_manager, "rotate_next"):
            try:
                if exclude_tags:
                    try:
                        return self.proxy_manager.rotate_next(exclude_tags=exclude_tags)
                    except TypeError:
                        pass
                return self.proxy_manager.rotate_next()
            except Exception:
                return None
        return None

    def _rotate_safe_proxy(self, exclude_tags: Optional[Set[str]] = None) -> Optional[str]:
        if self.proxy_manager and hasattr(self.proxy_manager, "rotate_safe_region"):
            try:
                if exclude_tags:
                    try:
                        return self.proxy_manager.rotate_safe_region(exclude_tags=exclude_tags)
                    except TypeError:
                        pass
                return self.proxy_manager.rotate_safe_region()
            except Exception:
                return None
        return None

    def _get_current_country(self) -> Optional[str]:
        return getattr(self.proxy_manager, "current_country", None) if self.proxy_manager else None

    def _get_current_node_tag(self) -> Optional[str]:
        return getattr(self.proxy_manager, "current_node_tag", None) if self.proxy_manager else None
