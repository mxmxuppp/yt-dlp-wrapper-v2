# -*- coding: utf-8 -*-
"""
downloader/manager.py
Single reusable Downloader instance for YouTube & YouTube Music.
- Uses unified core.options.build_ydl_options and core.config.
- Uses injected proxy_provider & cookie_provider (so UI talks to Daemon instead of spawning its own _libbox).
- Proper shutdown() to avoid leaking ThreadPoolExecutor threads.
"""

from __future__ import annotations

import logging
import os
import time
import uuid
import threading
from pathlib import Path
from typing import Optional, Dict, Any, Callable, List, Set, Sequence, Tuple

logger = logging.getLogger("downloader.manager")

from core.config import load_app_config, get_video_audio_codec, is_direct_allowed_for_service, normalize_mp3_quality
from core.options import build_ydl_options, find_ffmpeg_binary
from .models import (
    DownloadStatus,
    DownloadProgress,
    DownloadResult,
    DownloadCancelledError,
    InsufficientDiskSpaceError,
    DownloaderException,
    StorageInfo,
)
from .storage import prepare_staging_area, safe_move, cleanup_staging_dir
from .engine import YtdlpDownloadEngine, DownloaderLogger
from .ffmpeg_worker import prewarm_ffmpeg_worker, prewarm_ffmpeg_pool, shutdown_persistent_worker
from .media_cutter import (
    compute_kept_intervals,
    cut_and_trim_media_file,
    has_effective_trim_or_cut,
)
from .progress_tracker import ProgressTracker


class Downloader:
    """Reusable downloader facade with escalation ladder and staging safety."""

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        proxy_provider: Optional[Any] = None,
        cookie_provider: Optional[Any] = None,
    ):
        self.config = dict(config) if config is not None else load_app_config()
        self.proxy_provider = proxy_provider
        self.cookie_provider = cookie_provider
        self._lock = threading.RLock()

    def update_config(self, config: Dict[str, Any]) -> None:
        with self._lock:
            self.config = dict(config)

    def set_providers(
        self,
        proxy_provider: Optional[Any] = None,
        cookie_provider: Optional[Any] = None,
    ) -> None:
        if proxy_provider is not None:
            self.proxy_provider = proxy_provider
        if cookie_provider is not None:
            self.cookie_provider = cookie_provider

    def shutdown(self) -> None:
        """Hook for clean teardown on UI exit."""
        shutdown_persistent_worker()

    def download(
        self,
        url: str,
        output_dir: Optional[str] = None,
        format_id: Optional[str] = None,
        audio_only: bool = False,
        audio_format: Optional[str] = None,
        audio_quality: Optional[str] = None,
        video_format: Optional[str] = None,
        video_audio_codec: Optional[str] = None,
        output_template: Optional[str] = None,
        proxy_url: Optional[str] = None,
        proxy_node_tag: Optional[str] = None,
        progress_callback: Optional[Callable[[DownloadProgress], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        available_sub_langs: Optional[List[str]] = None,
        metadata: Optional[Any] = None,
        config_override: Optional[Dict[str, Any]] = None,
        trim_start: Optional[float] = None,
        trim_end: Optional[float] = None,
        cut_segments: Optional[Sequence[Tuple[float, float]]] = None,
    ) -> DownloadResult:
        t0 = time.time()
        # Pre-warm isolated FFmpeg worker in parallel with network download
        prewarm_ffmpeg_worker()
        cfg = dict(config_override) if config_override is not None else dict(self.config)
        c_event = cancel_event or threading.Event()
        tracker = ProgressTracker(callback=progress_callback, cancel_event=c_event)
        tracker.emit(DownloadProgress(status=DownloadStatus.PREPARING, step_description="Инициализация загрузки"))

        pm = self.proxy_provider
        if pm and getattr(pm, "is_syncing", False) is True and not getattr(pm, "is_running", False):
            return DownloadResult(
                success=False,
                error_message="Загрузка временно недоступна: выполняется обновление пула прокси...",
                elapsed_seconds=0.0,
            )

        scraper_used_proxy = bool(getattr(metadata, "used_proxy", False)) if metadata else False
        inherited_node_tag = proxy_node_tag or (getattr(metadata, "proxy_node_tag", None) if metadata else None)

        if pm and inherited_node_tag and hasattr(pm, "switch_to_node"):
            try:
                if getattr(pm, "current_node_tag", None) != inherited_node_tag:
                    pm.switch_to_node(inherited_node_tag)
            except Exception:
                pass

        active_node_tag: Optional[str] = inherited_node_tag or (
            getattr(pm, "current_node_tag", None) if pm else None
        )

        target_dir = Path(output_dir or cfg.get("last_directory") or (Path.home() / "Downloads")).resolve()
        task_id = uuid.uuid4().hex[:10]

        estimated_size = None
        meta_duration: Optional[float] = None
        if isinstance(metadata, dict):
            estimated_size = metadata.get("filesize") or metadata.get("filesize_approx")
            if metadata.get("duration"):
                meta_duration = float(metadata.get("duration") or 0)
        elif metadata is not None:
            estimated_size = getattr(metadata, "filesize", None) or getattr(metadata, "filesize_approx", None)
            if getattr(metadata, "duration", None):
                meta_duration = float(getattr(metadata, "duration") or 0)

        needs_cut = has_effective_trim_or_cut(meta_duration, trim_start, trim_end, cut_segments)
        kept_intervals: Optional[List[Tuple[float, float]]] = None
        if needs_cut and (meta_duration or trim_end is not None):
            try:
                kept_intervals = compute_kept_intervals(meta_duration, trim_start, trim_end, cut_segments)
            except ValueError as e:
                tracker.emit(DownloadProgress(status=DownloadStatus.ERROR, step_description=str(e)))
                return DownloadResult(success=False, error_message=str(e), elapsed_seconds=0.0)

        staging_info: Optional[StorageInfo] = None
        try:
            tracker.emit(DownloadProgress(status=DownloadStatus.PREPARING, step_description="Проверка свободного места"))
            staging_info = prepare_staging_area(
                target_dir=target_dir,
                estimated_size_bytes=estimated_size,
                is_audio=audio_only,
                task_id=task_id,
            )
        except InsufficientDiskSpaceError as e:
            logger.error("Загрузка [%s] прервана (недостаточно места): %s", task_id, e)
            tracker.emit(DownloadProgress(status=DownloadStatus.ERROR, step_description=str(e)))
            return DownloadResult(success=False, error_message=str(e), elapsed_seconds=round(time.time() - t0, 1))
        except Exception as e:
            logger.error("Загрузка [%s] прервана (ошибка хранилища): %s", task_id, e)
            tracker.emit(DownloadProgress(status=DownloadStatus.ERROR, step_description=f"Ошибка хранилища: {e}"))
            return DownloadResult(success=False, error_message=f"Ошибка хранилища: {e}", elapsed_seconds=round(time.time() - t0, 1))

        staging_dir = staging_info.staging_dir
        dl_logger = DownloaderLogger()

        try:
            embed_thumb = bool(cfg.get("embed_thumbnail", True))
            crop_cover = bool(cfg.get("crop_music_cover", True))
            embed_meta = bool(cfg.get("embed_metadata", True))
            download_subs = False if audio_only else bool(cfg.get("download_subs", False))
            sub_langs = list(cfg.get("sub_langs", ["ru", "en"]))
            if available_sub_langs is None and metadata is not None and hasattr(metadata, "get_available_subtitle_languages"):
                available_sub_langs = metadata.get_available_subtitle_languages()

            merge_fmt = (video_format or cfg.get("default_video_format") or "mp4").lower()
            v_audio_codec = video_audio_codec or get_video_audio_codec(cfg, merge_fmt)
            mp3_q = normalize_mp3_quality(cfg.get("mp3_quality", "best"))
            cont_dl = bool(cfg.get("continue_download", True))
            no_ow = bool(cfg.get("no_overwrites", True))
            conc_frags = int(cfg.get("concurrent_fragments", 5))
            chunk_mb = int(cfg.get("http_chunk_size_mb", 10))
            target_audio_fmt = (audio_format or cfg.get("default_audio_format") or "opus").lower()
            if (audio_only and target_audio_fmt == "mp3") or (not audio_only and v_audio_codec == "mp3"):
                prewarm_ffmpeg_pool()

            # Direct policy strictly for YouTube / YouTube Music
            target_low = url.lower()
            service_name = "youtube_music" if "music.youtube" in target_low else ("youtube" if ("youtube.com" in target_low or "youtu.be" in target_low) else "other")
            direct_allowed = (
                pm.is_direct_allowed(service_name)
                if (pm and hasattr(pm, "is_direct_allowed"))
                else is_direct_allowed_for_service(service_name, cfg)
            )

            fallback_proxy = proxy_url
            if not fallback_proxy and pm:
                if hasattr(pm, "ensure_running") and getattr(pm, "enabled", True):
                    try:
                        pm.ensure_running()
                    except Exception:
                        pass
                fallback_proxy = getattr(pm, "http_proxy_url", None)

            if not direct_allowed:
                if not fallback_proxy:
                    raise RuntimeError(
                        f"Прямое соединение запрещено для '{service_name}', а рабочий прокси недоступен."
                    )
                initial_proxy = fallback_proxy
            else:
                initial_proxy = fallback_proxy if scraper_used_proxy else None

            def_tmpl = (
                cfg.get("filename_template_audio") if audio_only else cfg.get("filename_template_video")
            ) or cfg.get("filename_template")

            ffmpeg_path = find_ffmpeg_binary()
            ydl_opts = build_ydl_options(
                staging_dir=staging_dir,
                format_id=format_id or ("bestaudio/best" if audio_only else "bestvideo+bestaudio/best"),
                is_audio=audio_only,
                audio_format=target_audio_fmt,
                audio_quality=audio_quality,
                output_template=output_template or def_tmpl,
                ffmpeg_path=ffmpeg_path,
                proxy_url=initial_proxy,
                embed_thumbnail=embed_thumb,
                crop_music_cover=crop_cover,
                embed_metadata=embed_meta,
                download_subs=download_subs,
                sub_langs=sub_langs,
                available_sub_langs=available_sub_langs,
                mp3_quality=mp3_q,
                merge_output_format=merge_fmt,
                video_audio_codec=v_audio_codec,
                continue_download=cont_dl,
                no_overwrites=no_ow,
                concurrent_fragments=conc_frags,
                http_chunk_size_mb=chunk_mb,
                progress_hook=tracker.on_progress_hook,
                postprocessor_hook=tracker.on_postprocessor_hook,
                logger=dl_logger,
                config=cfg,
                extra_opts={
                    **({"strip_ytm_topic": True} if service_name == "youtube_music" else {}),
                    "progress_tracker": tracker,
                    "defer_faststart": needs_cut,
                    **(
                        {
                            "range_kept_intervals": list(kept_intervals),
                            "range_sliced_files": set(),
                            "range_cut_applied_files": set(),
                        }
                        if kept_intervals
                        else {}
                    ),
                },
                cancel_event=c_event,
            )

            if fallback_proxy and initial_proxy is None:
                ydl_opts["retries"] = 2
                ydl_opts["socket_timeout"] = 10.0

            active_cookies_cm = self.cookie_provider if (self.cookie_provider and getattr(self.cookie_provider, "is_ready", False)) else None

            pre_extracted_dict = None
            if metadata is not None and hasattr(metadata, "to_ytdlp_dict"):
                try:
                    pre_extracted_dict = metadata.to_ytdlp_dict()
                except Exception:
                    pre_extracted_dict = None
            elif isinstance(metadata, dict) and "formats" in metadata:
                pre_extracted_dict = metadata

            logger.info(
                "Загрузка [%s]: service=%s audio=%s fmt=%s route=%s cookies=%s pre_extracted=%s",
                task_id,
                service_name,
                audio_only,
                ydl_opts.get("format"),
                f"proxy({active_node_tag or initial_proxy})" if initial_proxy else "direct",
                bool(active_cookies_cm),
                pre_extracted_dict is not None,
            )

            # Fast RAM-first streaming / multi-core audio pipeline (falls back to yt-dlp cleanly)
            if (
                audio_only
                and not download_subs
                and not needs_cut
                and pre_extracted_dict is not None
                and target_audio_fmt in ("mp3", "opus")
            ):
                from .audio_pipeline import try_fast_ram_audio_pipeline

                effective_mp3_q = normalize_mp3_quality(audio_quality or mp3_q)
                ram_res = None
                if active_cookies_cm:
                    with active_cookies_cm.netscape_temp_file() as cookie_tmp:
                        ram_res = try_fast_ram_audio_pipeline(
                            pre_extracted_info=pre_extracted_dict,
                            format_id=format_id or "bestaudio/best",
                            target_format=target_audio_fmt,
                            mp3_quality=effective_mp3_q,
                            output_dir=target_dir,
                            filename_template=output_template or def_tmpl or "%(artist,uploader)s - %(title)s.%(ext)s",
                            no_overwrites=no_ow,
                            embed_metadata=embed_meta,
                            embed_thumbnail=embed_thumb,
                            crop_music_cover=crop_cover,
                            proxy_url=initial_proxy,
                            cookie_file=str(cookie_tmp),
                            progress_tracker=tracker,
                            cancel_event=c_event,
                        )
                else:
                    ram_res = try_fast_ram_audio_pipeline(
                        pre_extracted_info=pre_extracted_dict,
                        format_id=format_id or "bestaudio/best",
                        target_format=target_audio_fmt,
                        mp3_quality=effective_mp3_q,
                        output_dir=target_dir,
                        filename_template=output_template or def_tmpl or "%(artist,uploader)s - %(title)s.%(ext)s",
                        no_overwrites=no_ow,
                        embed_metadata=embed_meta,
                        embed_thumbnail=embed_thumb,
                        crop_music_cover=crop_cover,
                        proxy_url=initial_proxy,
                        cookie_file=None,
                        progress_tracker=tracker,
                        cancel_event=c_event,
                    )

                if ram_res is not None:
                    final_p, total_sz, ram_info = ram_res
                    elapsed_raw = max(0.2, time.time() - t0)
                    elapsed = round(elapsed_raw, 1)
                    logger.info(
                        "Загрузка [%s] завершена через RAM-пайплайн OK (%.1fs, %.2f MB): %s",
                        task_id,
                        elapsed,
                        total_sz / (1024 * 1024),
                        final_p.name,
                    )
                    if initial_proxy and total_sz >= 64 * 1024:
                        sp_kbps = max(1, min(2_000_000, int((total_sz / 1024.0) / elapsed_raw)))
                        self._report_proxy_feedback(pm, active_node_tag, speed_kbps=sp_kbps, ok=True)
                    tracker.emit(DownloadProgress(
                        status=DownloadStatus.COMPLETED,
                        percentage=100.0,
                        downloaded_bytes=total_sz,
                        total_bytes=total_sz,
                        current_filename=final_p.name,
                        step_description=f"Готово ({final_p.name})",
                        elapsed_seconds=elapsed,
                    ))
                    return DownloadResult(
                        success=True,
                        final_filepath=str(final_p),
                        file_size_bytes=total_sz,
                        duration_seconds=int(ram_info.get("duration") or 0),
                        elapsed_seconds=elapsed,
                        warnings=[],
                        metadata=ram_info,
                    )
                logger.info("Загрузка [%s]: RAM-пайплайн не подошёл, переход к yt-dlp", task_id)

            def _execute_with_opts(opts_to_run: Dict[str, Any], use_pre_extracted: bool = True):
                info_to_pass = pre_extracted_dict if use_pre_extracted else None
                if active_cookies_cm:
                    with active_cookies_cm.netscape_temp_file() as cookie_tmp:
                        run_opts = dict(opts_to_run)
                        run_opts["cookiefile"] = str(cookie_tmp)
                        return YtdlpDownloadEngine.execute(
                            url=url,
                            ydl_opts=run_opts,
                            is_audio=audio_only,
                            crop_music_cover=crop_cover,
                            ffmpeg_path=ffmpeg_path,
                            cancel_event=c_event,
                            pre_extracted_info=info_to_pass,
                        )
                return YtdlpDownloadEngine.execute(
                    url=url,
                    ydl_opts=opts_to_run,
                    is_audio=audio_only,
                    crop_music_cover=crop_cover,
                    ffmpeg_path=ffmpeg_path,
                    cancel_event=c_event,
                    pre_extracted_info=info_to_pass,
                )

            # Escalation ladder (alternates client step + DOWNLOAD-lane proxy rotation on 403/network errors)
            max_attempts = 6
            last_err: Optional[Exception] = None
            tried_tags: Set[str] = set()
            if active_node_tag:
                tried_tags.add(active_node_tag)

            current_opts = dict(ydl_opts)
            fallback_formats = (
                [current_opts.get("format"), "bestaudio/best", "ba/b", "best"]
                if audio_only
                else [current_opts.get("format"), "bestvideo+bestaudio/best", "b*+a/b", "best"]
            )
            format_idx = 0
            client_ladder = [
                ["web_music", "tv_samsung", "web", "visionos"] if (audio_only or "music.youtube" in target_low) else ["tv_samsung", "visionos", "web"],
                ["visionos", "tv_samsung"],
                ["web_embedded", "web"],
                ["web"],
            ]
            client_idx = 0
            client_steps_on_ip = 0
            cookies_stripped = False
            info: Dict[str, Any] = {}
            warnings: List[str] = []
            dl_attempt_t0 = time.time()

            tracker.emit(DownloadProgress(status=DownloadStatus.PREPARING, step_description="Согласование медиапотоков"))
            for attempt in range(1, max_attempts + 1):
                if c_event.is_set():
                    raise DownloadCancelledError("Загрузка отменена")
                if isinstance(current_opts.get("range_sliced_files"), set):
                    current_opts["range_sliced_files"].clear()
                if isinstance(current_opts.get("range_cut_applied_files"), set):
                    current_opts["range_cut_applied_files"].clear()
                dl_attempt_t0 = time.time()
                cur_clients = (current_opts.get("extractor_args") or {}).get("youtube", {}).get("player_client")
                logger.info(
                    "Попытка [%d/%d] [%s]: fmt=%s route=%s clients=%s cookies=%s pre_extracted=%s",
                    attempt,
                    max_attempts,
                    task_id,
                    current_opts.get("format"),
                    f"proxy({active_node_tag or current_opts.get('proxy')})" if current_opts.get("proxy") else "direct",
                    cur_clients or "default",
                    bool(active_cookies_cm),
                    attempt == 1 and pre_extracted_dict is not None,
                )
                try:
                    info, warnings = _execute_with_opts(current_opts, use_pre_extracted=(attempt == 1))
                    last_err = None
                    break
                except DownloadCancelledError:
                    raise
                except Exception as err:
                    if c_event.is_set():
                        raise DownloadCancelledError("Загрузка отменена") from err
                    last_err = err
                    err_msg = str(err).lower()
                    first_line = str(err).splitlines()[0] if str(err) else type(err).__name__
                    logger.warning(
                        "Ошибка попытки [%d/%d] [%s]: %s",
                        attempt,
                        max_attempts,
                        task_id,
                        first_line[:300],
                    )
                    if attempt == max_attempts:
                        if current_opts.get("proxy"):
                            self._report_proxy_feedback(pm, active_node_tag, ok=False, error_kind=err_msg[:80])
                        break
                    # Deterministic post-processing / FFmpeg errors will not be fixed by rotating proxies or clients
                    if any(k in err_msg for k in ("postprocessing:", "ffmpeg worker")):
                        break

                    ui_err = (
                        "Сбой HTTP-загрузчика yt-dlp (смена прокси)"
                        if "cannot access local variable" in err_msg
                        else first_line[:60]
                    )
                    tracker.emit(DownloadProgress(
                        status=DownloadStatus.DOWNLOADING,
                        step_description=f"Повтор [{attempt}/{max_attempts}]: {ui_err}",
                    ))

                    if fallback_proxy and current_opts.get("proxy") is None:
                        current_opts["proxy"] = fallback_proxy
                        current_opts["retries"] = 10
                        current_opts["socket_timeout"] = 15.0
                        active_node_tag = getattr(pm, "current_node_tag", None) if pm else active_node_tag
                        if active_node_tag:
                            tried_tags.add(active_node_tag)
                        logger.info("Эскалация [%s]: переключение direct -> proxy (%s)", task_id, active_node_tag or fallback_proxy)
                        continue

                    if not cookies_stripped and any(k in err_msg for k in ("no longer valid", "confirm your age", "bot", "sign in", "cookie")):
                        active_cookies_cm = None
                        current_opts.pop("cookiefile", None)
                        cookies_stripped = True
                        logger.info("Эскалация [%s]: отключение кук", task_id)
                        if c_event.wait(0.4):
                            raise DownloadCancelledError("Загрузка отменена")
                        continue

                    if any(k in err_msg for k in ("403", "reload", "n-sig", "player", "signature")):
                        # Try at most 1 client fallback on the current IP; then rotate DOWNLOAD-lane proxy
                        # immediately so an IP-banned node does not burn all attempts.
                        if client_steps_on_ip < 1 and (client_idx + 1) < len(client_ladder):
                            client_idx += 1
                            client_steps_on_ip += 1
                            current_opts.setdefault("extractor_args", {}).setdefault("youtube", {})["player_client"] = list(client_ladder[client_idx])
                            logger.info("Эскалация [%s]: смена player_client -> %s", task_id, client_ladder[client_idx])
                            if c_event.wait(0.35):
                                raise DownloadCancelledError("Загрузка отменена")
                            continue

                        if pm and hasattr(pm, "rotate_same_location_or_next"):
                            if current_opts.get("proxy"):
                                self._report_proxy_feedback(pm, active_node_tag, ok=False, error_kind="403")
                            new_tag, _ = pm.rotate_same_location_or_next(exclude_tags=tried_tags)
                            if new_tag:
                                tried_tags.add(new_tag)
                                active_node_tag = new_tag
                                px = getattr(pm, "http_proxy_url", None) or fallback_proxy
                                if px:
                                    current_opts["proxy"] = px
                                client_idx = 0
                                client_steps_on_ip = 0
                                current_opts.setdefault("extractor_args", {}).setdefault("youtube", {})["player_client"] = list(client_ladder[0])
                                current_opts["retries"] = 10
                                current_opts["socket_timeout"] = 15.0
                                logger.info("Эскалация [%s]: ротация прокси (403) -> %s", task_id, new_tag)
                                if c_event.wait(0.35):
                                    raise DownloadCancelledError("Загрузка отменена")
                                continue

                        if (client_idx + 1) < len(client_ladder):
                            client_idx += 1
                            current_opts.setdefault("extractor_args", {}).setdefault("youtube", {})["player_client"] = list(client_ladder[client_idx])
                            logger.info("Эскалация [%s]: смена player_client -> %s", task_id, client_ladder[client_idx])
                            if c_event.wait(0.35):
                                raise DownloadCancelledError("Загрузка отменена")
                            continue

                    if "requested format is not available" in err_msg or "format" in err_msg:
                        format_idx += 1
                        if format_idx < len(fallback_formats):
                            current_opts["format"] = fallback_formats[format_idx]
                            logger.info("Эскалация [%s]: смена формата -> %s", task_id, fallback_formats[format_idx])
                            if c_event.wait(0.4):
                                raise DownloadCancelledError("Загрузка отменена")
                            continue

                    if pm and hasattr(pm, "rotate_same_location_or_next"):
                        if current_opts.get("proxy"):
                            self._report_proxy_feedback(pm, active_node_tag, ok=False, error_kind="timeout")
                        new_tag, _ = pm.rotate_same_location_or_next(exclude_tags=tried_tags)
                        if new_tag:
                            tried_tags.add(new_tag)
                            active_node_tag = new_tag
                            px = getattr(pm, "http_proxy_url", None) or fallback_proxy
                            if px:
                                current_opts["proxy"] = px
                            client_steps_on_ip = 0
                            current_opts["retries"] = 10
                            current_opts["socket_timeout"] = 15.0
                            logger.info("Эскалация [%s]: ротация прокси -> %s", task_id, new_tag)
                            if c_event.wait(0.35):
                                raise DownloadCancelledError("Загрузка отменена")
                            continue

                    current_opts["concurrent_fragment_downloads"] = 1
                    current_opts["socket_timeout"] = 15.0
                    current_opts["fragment_retries"] = 10
                    logger.info("Эскалация [%s]: повтор в 1 поток (socket_timeout=15s)", task_id)
                    if c_event.wait(0.4):
                        raise DownloadCancelledError("Загрузка отменена")

            if c_event.is_set():
                raise DownloadCancelledError("Загрузка отменена")
            if last_err:
                raise last_err

            produced = self._find_final_media_files(staging_dir)
            if not produced:
                raise DownloaderException("Итоговый медиафайл не найден после обработки FFmpeg")

            eff_duration = meta_duration or (float(info.get("duration") or 0) or None)
            if has_effective_trim_or_cut(eff_duration, trim_start, trim_end, cut_segments):
                range_cut_done = current_opts.get("range_cut_applied_files") or set()
                range_sliced_set = current_opts.get("range_sliced_files") or set()
                pending_cut = [mf for mf in produced if os.path.abspath(str(mf)) not in range_cut_done]
                if pending_cut:
                    cut_label = (
                        "Обрезка отрезка и вырезка SponsorBlock"
                        if cut_segments
                        else "Обрезка медиафайла по таймкодам"
                    )
                    tracker.emit(DownloadProgress(status=DownloadStatus.PROCESSING, percentage=96.5, step_description=cut_label))
                    for mf in pending_cut:
                        cut_and_trim_media_file(
                            input_path=mf,
                            trim_start=trim_start,
                            trim_end=trim_end,
                            cut_segments=cut_segments,
                            duration=eff_duration,
                            staging_dir=staging_dir,
                            cancel_event=c_event,
                            seek_timestamp=(os.path.abspath(str(mf)) in range_sliced_set),
                        )

            tracker.emit(DownloadProgress(status=DownloadStatus.FINALIZING, percentage=98.5, step_description="Перенос файлов"))

            moved_files = []
            for mf in produced:
                try:
                    rel_p = mf.relative_to(staging_dir)
                except ValueError:
                    rel_p = Path(mf.name)
                dest = target_dir / rel_p
                dest.parent.mkdir(parents=True, exist_ok=True)
                moved_files.append(safe_move(mf, dest, no_overwrites=no_ow))

            # If subtitles could not be embedded (e.g. slim _ffmpeg.pyd without external ffmpeg.exe),
            # preserve any remaining sidecar subtitle files alongside the downloaded video.
            if download_subs and not audio_only:
                for sf in self._find_sidecar_subtitle_files(staging_dir):
                    try:
                        rel_s = sf.relative_to(staging_dir)
                    except ValueError:
                        rel_s = Path(sf.name)
                    dest_s = target_dir / rel_s
                    dest_s.parent.mkdir(parents=True, exist_ok=True)
                    safe_move(sf, dest_s, no_overwrites=no_ow)

            total_sz = sum(f.stat().st_size for f in moved_files if f.exists())
            elapsed = round(time.time() - t0, 1)
            if current_opts.get("proxy") and total_sz >= 64 * 1024:
                dl_elapsed = max(0.25, time.time() - dl_attempt_t0)
                sp_kbps = max(1, min(2_000_000, int((total_sz / 1024.0) / dl_elapsed)))
                self._report_proxy_feedback(pm, active_node_tag, speed_kbps=sp_kbps, ok=True)
            final_path = str(moved_files[0]) if len(moved_files) == 1 else str(target_dir)
            disp_name = moved_files[0].name if len(moved_files) == 1 else f"{len(moved_files)} файлов"

            tracker.emit(DownloadProgress(
                status=DownloadStatus.COMPLETED,
                percentage=100.0,
                downloaded_bytes=total_sz,
                total_bytes=total_sz,
                current_filename=disp_name,
                step_description=f"Готово ({disp_name})",
                elapsed_seconds=elapsed,
            ))

            logger.info(
                "Загрузка [%s] завершена OK (%.1fs, %.2f MB): %s",
                task_id,
                elapsed,
                total_sz / (1024 * 1024),
                disp_name,
            )

            return DownloadResult(
                success=True,
                final_filepath=final_path,
                file_size_bytes=total_sz,
                duration_seconds=int(info.get("duration") or 0),
                elapsed_seconds=elapsed,
                warnings=warnings,
                metadata=info,
            )

        except DownloadCancelledError:
            elapsed = round(time.time() - t0, 1)
            logger.info("Загрузка [%s] отменена (%.1fs)", task_id, elapsed)
            tracker.emit(DownloadProgress(status=DownloadStatus.CANCELLED, step_description="Отменено", elapsed_seconds=elapsed))
            return DownloadResult(success=False, error_message="Загрузка отменена пользователем", elapsed_seconds=elapsed)
        except Exception as e:
            elapsed = round(time.time() - t0, 1)
            err_details = str(e)
            if dl_logger.errors:
                err_details += " | " + " | ".join(dl_logger.errors[-4:])
            logger.error("Загрузка [%s] завершена с ОШИБКОЙ (%.1fs): %s", task_id, elapsed, err_details[:600])
            tracker.emit(DownloadProgress(status=DownloadStatus.ERROR, step_description=err_details, elapsed_seconds=elapsed))
            return DownloadResult(success=False, error_message=err_details, elapsed_seconds=elapsed, warnings=dl_logger.warnings)
        finally:
            tracker.stop_heartbeat()
            if staging_info and staging_info.staging_dir.exists():
                cleanup_staging_dir(staging_info.staging_dir)

    @staticmethod
    def _report_proxy_feedback(
        pm: Optional[Any],
        node_tag: Optional[str],
        speed_kbps: Optional[int] = None,
        ok: bool = True,
        error_kind: str = "",
    ) -> None:
        if not pm:
            return
        fn = getattr(pm, "report_download_feedback", None) or getattr(pm, "record_download_feedback", None)
        if not callable(fn):
            return
        try:
            fn(node_tag=node_tag, speed_kbps=speed_kbps, ok=ok, error_kind=error_kind)
        except Exception:
            pass

    @staticmethod
    def _find_final_media_files(directory: Path) -> List[Path]:
        media_exts = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".ts", ".flv", ".mp3", ".opus", ".m4a", ".flac", ".ogg", ".wav", ".aac"}
        found: List[Path] = []
        if directory.exists():
            for p in directory.glob("**/*"):
                if p.is_file() and p.suffix.lower() in media_exts and not p.name.endswith((".part", ".ytdl")):
                    try:
                        if p.stat().st_size > 0:
                            found.append(p)
                    except Exception:
                        pass
        return found

    @staticmethod
    def _find_sidecar_subtitle_files(directory: Path) -> List[Path]:
        sub_exts = {".vtt", ".srt", ".ass", ".ssa"}
        found: List[Path] = []
        if directory.exists():
            for p in directory.glob("**/*"):
                if p.is_file() and p.suffix.lower() in sub_exts and not p.name.endswith((".part", ".ytdl")):
                    try:
                        if p.stat().st_size > 0:
                            found.append(p)
                    except Exception:
                        pass
        return found
