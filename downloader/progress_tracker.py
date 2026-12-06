# -*- coding: utf-8 -*-
"""
downloader/progress_tracker.py
Потокобезопасный парсер и диспетчер событий прогресса yt-dlp:
- Расчет процентов выполнения, скорости и оставшегося времени (ETA).
- Перехват переходов между скачиванием и стадиями пост-процессинга FFmpeg.
- Монотонное отслеживание нескольких потоков (видео + аудио) без сбросов прогресса в 0%.
- Изоляция вспомогательных файлов (субтитры, обложки) от основного процента загрузки.
- Поддержка мгновенной отмены задачи по флагу cancel_event (threading.Event).
"""

import time
import threading
from typing import Optional, Callable, Dict, Any

from .models import (
    DownloadStatus,
    DownloadProgress,
    DownloadCancelledError,
)


def format_bytes_speed(bytes_per_sec: Optional[float]) -> str:
    """Форматирует скорость в понятную строку (КБ/с, МБ/с)."""
    if not bytes_per_sec or bytes_per_sec <= 0:
        return "0 КБ/с"
    speed = float(bytes_per_sec)
    units = ["Б/с", "КБ/с", "МБ/с", "ГБ/с"]
    idx = 0
    while speed >= 1024.0 and idx < len(units) - 1:
        speed /= 1024.0
        idx += 1
    return f"{speed:.1f} {units[idx]}"


def format_eta(seconds: Optional[int]) -> str:
    """Форматирует секунды в ЧЧ:ММ:СС или ММ:СС."""
    if seconds is None or seconds < 0:
        return "--:--"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


class ProgressTracker:
    """
    Потокобезопасный обработчик событий загрузки и работы FFmpeg.
    """

    SUBTITLE_EXTENSIONS = (
        ".vtt", ".srt", ".ttml", ".srv1", ".srv2", ".srv3",
        ".json3", ".ass", ".sub", ".lrc",
    )

    AUXILIARY_EXTENSIONS = (
        ".vtt", ".srt", ".ttml", ".srv1", ".srv2", ".srv3",
        ".json3", ".ass", ".sub", ".lrc", ".info.json",
        ".jpg", ".jpeg", ".png", ".webp",
    )

    DOWNLOAD_PHASE_WEIGHT: float = 80.0
    VIDEO_STREAM_WEIGHT: float = 70.0
    TRANSCODE_START_PCT: float = 80.0
    TRANSCODE_END_PCT: float = 94.0

    def __init__(
        self,
        callback: Optional[Callable[[DownloadProgress], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ):
        self.callback = callback
        self.cancel_event = cancel_event
        self.start_time = time.time()
        self._current_progress = DownloadProgress(status=DownloadStatus.PREPARING)
        self._stream_progress: Dict[str, Dict[str, Any]] = {}
        self._max_percentage: float = 0.0
        self._lock = threading.Lock()
        self._hb_stop = threading.Event()
        self._hb_thread: Optional[threading.Thread] = None
        self._hb_ceiling: float = 80.0
        self._hb_step_desc: str = ""
        self._hb_is_processing: bool = True
        self._hb_active: bool = False

    @classmethod
    def _is_subtitle_file(cls, d: Dict[str, Any]) -> bool:
        fn = str(d.get("filename") or "").lower()
        if any(fn.endswith(ext) for ext in cls.SUBTITLE_EXTENSIONS):
            return True
        info = d.get("info_dict") or {}
        ext = str(info.get("ext") or "").lower().strip(".")
        return ext in ("vtt", "srt", "ttml", "srv1", "srv2", "srv3", "json3", "ass", "sub", "lrc")

    @classmethod
    def _is_auxiliary_file(cls, d: Dict[str, Any]) -> bool:
        if cls._is_subtitle_file(d):
            return True
        fn = str(d.get("filename") or "").lower()
        if any(fn.endswith(ext) for ext in cls.AUXILIARY_EXTENSIONS):
            return True
        info = d.get("info_dict") or {}
        ext = str(info.get("ext") or "").lower().strip(".")
        return ext in ("json", "jpg", "jpeg", "png", "webp", "thumb")

    def emit(self, progress: DownloadProgress) -> None:
        """Обновляет состояние и вызывает внешний колбэк."""
        with self._lock:
            if progress.status == DownloadStatus.PREPARING:
                self._max_percentage = 0.0
                self._stream_progress.clear()
                self._hb_active = False
            elif progress.status in (DownloadStatus.COMPLETED, DownloadStatus.ERROR, DownloadStatus.CANCELLED):
                self._hb_active = False
            self._current_progress = progress

        if progress.status in (DownloadStatus.COMPLETED, DownloadStatus.ERROR, DownloadStatus.CANCELLED):
            self.stop_heartbeat()

        if self.callback:
            try:
                self.callback(progress)
            except Exception:
                pass

    def _ensure_heartbeat_thread(self) -> None:
        if self._hb_thread is not None and self._hb_thread.is_alive():
            return
        self._hb_stop.clear()

        def _ticker() -> None:
            while not self._hb_stop.wait(0.25):
                if self.cancel_event and self.cancel_event.is_set():
                    break
                with self._lock:
                    if not self._hb_active:
                        continue
                    cur = self._max_percentage
                    ceil_pct = self._hb_ceiling
                    desc = self._hb_step_desc
                    is_proc = self._hb_is_processing
                    if cur >= ceil_pct - 0.15:
                        continue
                    # Smooth continuous creep toward current stage ceiling (always visibly advancing)
                    gap = ceil_pct - cur
                    step = max(0.25, min(gap * 0.14, 1.2))
                    nxt = round(min(ceil_pct, cur + step), 1)
                    if nxt <= cur:
                        continue
                    self._max_percentage = nxt
                    cur_dl = self._current_progress.downloaded_bytes
                    cur_tot = self._current_progress.total_bytes

                elapsed = round(time.time() - self.start_time, 1)
                prog = DownloadProgress(
                    status=DownloadStatus.PROCESSING if is_proc else DownloadStatus.DOWNLOADING,
                    percentage=nxt,
                    downloaded_bytes=cur_dl,
                    total_bytes=cur_tot,
                    speed_str="Обработка" if is_proc else "",
                    eta_str=f"{int(elapsed)}с" if is_proc else "--:--",
                    step_description=desc,
                    elapsed_seconds=elapsed,
                )
                self.emit(prog)

        self._hb_thread = threading.Thread(target=_ticker, name="ProgressHeartbeat", daemon=True)
        self._hb_thread.start()

    def set_stage_heartbeat(self, ceiling_pct: float, step_description: str, is_processing: bool = True) -> None:
        """Keeps progress smoothly creeping toward ceiling_pct while a synchronous stage runs."""
        with self._lock:
            self._hb_ceiling = min(99.5, max(self._max_percentage, float(ceiling_pct)))
            self._hb_step_desc = step_description
            self._hb_is_processing = is_processing
            self._hb_active = True
        self._ensure_heartbeat_thread()

    def stop_heartbeat(self) -> None:
        """Stops the background progress heartbeat thread cleanly."""
        with self._lock:
            self._hb_active = False
        self._hb_stop.set()

    def emit_custom(
        self,
        percentage: float,
        step_description: str,
        is_processing: bool = False,
        downloaded_bytes: int = 0,
        total_bytes: int = 0,
        speed_bytes_sec: float = 0.0,
        eta_seconds: Optional[int] = None,
        heartbeat_ceiling: Optional[float] = None,
    ) -> None:
        """Emits a monotonic progress update from the RAM streaming/parallel audio pipeline."""
        if self.cancel_event and self.cancel_event.is_set():
            raise DownloadCancelledError("Загрузка отменена пользователем")
        elapsed = round(time.time() - self.start_time, 1)
        with self._lock:
            final_pct = round(min(max(self._max_percentage, float(percentage)), 99.5), 1)
            self._max_percentage = final_pct
            if is_processing:
                self._hb_step_desc = step_description
                self._hb_is_processing = True
                if heartbeat_ceiling is not None:
                    self._hb_ceiling = min(99.5, max(final_pct, float(heartbeat_ceiling)))
                    self._hb_active = True
            else:
                self._hb_active = False
        if is_processing and heartbeat_ceiling is not None:
            self._ensure_heartbeat_thread()
        prog = DownloadProgress(
            status=DownloadStatus.PROCESSING if is_processing else DownloadStatus.DOWNLOADING,
            percentage=final_pct,
            downloaded_bytes=downloaded_bytes or self._current_progress.downloaded_bytes,
            total_bytes=total_bytes or self._current_progress.total_bytes,
            speed_bytes_sec=speed_bytes_sec,
            speed_str=format_bytes_speed(speed_bytes_sec) if speed_bytes_sec > 0 else ("Обработка" if is_processing else ""),
            eta_seconds=eta_seconds,
            eta_str=format_eta(eta_seconds) if eta_seconds is not None else (f"{int(elapsed)}с" if is_processing else "--:--"),
            step_description=step_description,
            elapsed_seconds=elapsed,
        )
        self.emit(prog)

    def emit_processing_subprogress(self, fraction: float, step_description: str) -> None:
        """Maps 0.0..1.0 transcoding sub-progress cleanly onto the 80%..94% bar range."""
        clamped = max(0.0, min(1.0, float(fraction)))
        pct = self.TRANSCODE_START_PCT + clamped * (self.TRANSCODE_END_PCT - self.TRANSCODE_START_PCT)
        ceil = self.TRANSCODE_END_PCT if clamped < 0.99 else 95.0
        self.emit_custom(
            percentage=pct,
            step_description=step_description,
            is_processing=True,
            heartbeat_ceiling=ceil,
        )

    def on_progress_hook(self, d: Dict[str, Any]) -> None:
        """Хук прогресса загрузки из библиотеки yt-dlp."""
        if self.cancel_event and self.cancel_event.is_set():
            raise DownloadCancelledError("Загрузка отменена пользователем")

        status_str = d.get("status")
        now = time.time()
        elapsed = round(now - self.start_time, 1)

        # 1. Вспомогательные файлы (субтитры, обложка, info.json) не должны влиять на процент медиа
        if self._is_auxiliary_file(d):
            is_sub = self._is_subtitle_file(d)
            if status_str == "downloading":
                step_desc = "Загрузка дорожек субтитров" if is_sub else "Загрузка служебных данных"
                speed = d.get("speed") or 0.0
                prog = DownloadProgress(
                    status=DownloadStatus.DOWNLOADING,
                    percentage=self._max_percentage,
                    downloaded_bytes=self._current_progress.downloaded_bytes,
                    total_bytes=self._current_progress.total_bytes,
                    speed_bytes_sec=speed,
                    speed_str=format_bytes_speed(speed),
                    eta_seconds=d.get("eta"),
                    eta_str=format_eta(d.get("eta")),
                    current_filename=d.get("filename", ""),
                    step_description=step_desc,
                    elapsed_seconds=elapsed,
                )
                self.emit(prog)
            elif status_str == "finished":
                step_desc = "Субтитры успешно загружены" if is_sub else "Служебные данные загружены"
                prog = DownloadProgress(
                    status=DownloadStatus.DOWNLOADING,
                    percentage=self._max_percentage,
                    downloaded_bytes=self._current_progress.downloaded_bytes,
                    total_bytes=self._current_progress.total_bytes,
                    current_filename=d.get("filename", ""),
                    step_description=step_desc,
                    elapsed_seconds=elapsed,
                )
                self.emit(prog)
            return

        # 2. Основные медиапотоки (видео / аудио)
        info_dict = d.get("info_dict") or {}
        vcodec = info_dict.get("vcodec")
        acodec = info_dict.get("acodec")
        is_video_only_stream = (vcodec not in (None, "none")) and (acodec in (None, "none"))
        is_audio_only_stream = (vcodec in (None, "none")) and (acodec not in (None, "none"))

        if status_str == "downloading":
            with self._lock:
                self._hb_active = False
            filename = d.get("filename", "")
            downloaded = d.get("downloaded_bytes", 0)
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            speed = d.get("speed") or 0.0
            eta = d.get("eta")

            stream_key = filename or str(info_dict.get("format_id") or "main")
            self._stream_progress[stream_key] = {
                "downloaded": downloaded,
                "total": total,
                "video_only": is_video_only_stream,
            }

            if is_video_only_stream and len(self._stream_progress) == 1:
                # DASH video track downloads first -> reserve 70%..80% for following audio track
                raw_pct = (downloaded / total * 100.0) if total > 0 else 0.0
                scaled_percent = round(raw_pct * (self.VIDEO_STREAM_WEIGHT / 100.0), 1)
                cap_pct = self.VIDEO_STREAM_WEIGHT
                step_desc = "Загрузка видеопотока"
            elif is_audio_only_stream and any(s.get("video_only") for s in self._stream_progress.values()):
                # DASH audio track after video -> smoothly fill 70%..80%
                raw_pct = (downloaded / total * 100.0) if total > 0 else 0.0
                scaled_percent = round(self.VIDEO_STREAM_WEIGHT + raw_pct * ((self.DOWNLOAD_PHASE_WEIGHT - self.VIDEO_STREAM_WEIGHT) / 100.0), 1)
                cap_pct = self.DOWNLOAD_PHASE_WEIGHT
                step_desc = "Загрузка аудиопотока"
            else:
                total_downloaded = sum(s["downloaded"] for s in self._stream_progress.values())
                total_size = sum(s["total"] for s in self._stream_progress.values())
                percent = 0.0
                if total_size > 0:
                    percent = round((total_downloaded / total_size) * 100.0, 1)
                elif total > 0:
                    percent = round((downloaded / total) * 100.0, 1)
                elif "_percent_str" in d:
                    try:
                        percent = float(d["_percent_str"].replace("%", "").strip())
                    except Exception:
                        pass
                scaled_percent = round(percent * (self.DOWNLOAD_PHASE_WEIGHT / 100.0), 1)
                cap_pct = self.DOWNLOAD_PHASE_WEIGHT
                step_desc = "Загрузка аудиопотока" if is_audio_only_stream else "Загрузка медиапотока"

            total_downloaded = sum(s["downloaded"] for s in self._stream_progress.values())
            total_size = sum(s["total"] for s in self._stream_progress.values())
            final_percent = min(max(self._max_percentage, scaled_percent), cap_pct)
            self._max_percentage = final_percent

            prog = DownloadProgress(
                status=DownloadStatus.DOWNLOADING,
                percentage=final_percent,
                downloaded_bytes=total_downloaded or downloaded,
                total_bytes=total_size or total,
                speed_bytes_sec=speed,
                speed_str=format_bytes_speed(speed),
                eta_seconds=eta,
                eta_str=format_eta(eta),
                current_filename=filename,
                step_description=step_desc,
                elapsed_seconds=elapsed,
            )
            self.emit(prog)

        elif status_str == "finished":
            filename = d.get("filename", "")
            total_file_bytes = d.get("total_bytes") or d.get("downloaded_bytes") or 0
            stream_key = filename or str(info_dict.get("format_id") or "main")

            if stream_key in self._stream_progress:
                self._stream_progress[stream_key]["downloaded"] = total_file_bytes or self._stream_progress[stream_key]["downloaded"]
                if total_file_bytes:
                    self._stream_progress[stream_key]["total"] = total_file_bytes
            else:
                self._stream_progress[stream_key] = {
                    "downloaded": total_file_bytes,
                    "total": total_file_bytes,
                    "video_only": is_video_only_stream,
                }

            total_downloaded = sum(s["downloaded"] for s in self._stream_progress.values())
            total_size = sum(s["total"] for s in self._stream_progress.values())

            if is_video_only_stream and len(self._stream_progress) == 1:
                final_percent = min(max(self._max_percentage, self.VIDEO_STREAM_WEIGHT), self.VIDEO_STREAM_WEIGHT)
                self._max_percentage = final_percent
                step_desc = "Видеопоток загружен, переход к аудиопотоку..."
            else:
                percent = 0.0
                if total_size > 0:
                    percent = round((total_downloaded / total_size) * 100.0, 1)
                elif total_file_bytes > 0:
                    percent = 100.0
                scaled_percent = round(percent * (self.DOWNLOAD_PHASE_WEIGHT / 100.0), 1)
                final_percent = min(max(self._max_percentage, scaled_percent), self.DOWNLOAD_PHASE_WEIGHT)
                self._max_percentage = final_percent
                step_desc = "Подготовка к обработке медиа..."
                # Keep progress gently moving into 80..83% while yt-dlp hands off to FFmpeg
                self.set_stage_heartbeat(83.0, step_desc, is_processing=True)

            prog = DownloadProgress(
                status=DownloadStatus.DOWNLOADING,
                percentage=final_percent,
                downloaded_bytes=total_downloaded or total_file_bytes,
                total_bytes=total_size or total_file_bytes,
                current_filename=filename,
                step_description=step_desc,
                elapsed_seconds=elapsed,
            )
            self.emit(prog)

    def on_postprocessor_hook(self, d: Dict[str, Any]) -> None:
        """Хук фаз пост-процессинга (FFmpegExtractAudio, FFmpegEmbedThumbnail и др.)."""
        if self.cancel_event and self.cancel_event.is_set():
            raise DownloadCancelledError("Загрузка отменена пользователем")

        pp_name = d.get("postprocessor", "")
        pp_status = str(d.get("status") or "").lower()
        now = time.time()
        elapsed = round(now - self.start_time, 1)

        desc = f"Обработка: {pp_name}"
        target_pct = 82.0
        hb_ceiling = 93.0
        if "ExtractAudio" in pp_name:
            desc = "Конвертация аудиопотока"
            target_pct = self.TRANSCODE_END_PCT if pp_status == "finished" else 81.0
            hb_ceiling = 93.5 if pp_status != "finished" else 95.0
        elif "Merger" in pp_name:
            desc = "Объединение видео и аудио (FFmpeg)"
            target_pct = self.TRANSCODE_END_PCT if pp_status == "finished" else 82.0
            hb_ceiling = 93.5 if pp_status != "finished" else 95.0
        elif "VideoRemuxer" in pp_name or "VideoConvertor" in pp_name:
            desc = "Ремуксинг и финализация контейнера"
            target_pct = self.TRANSCODE_END_PCT if pp_status == "finished" else 84.0
            hb_ceiling = 94.0 if pp_status != "finished" else 95.5
        elif "Subtitle" in pp_name:
            desc = "Вшивание дорожек субтитров"
            target_pct = 95.0 if pp_status == "finished" else 94.0
            hb_ceiling = 95.5
        elif "Metadata" in pp_name:
            desc = "Вшивание глав и тегов метаданных"
            target_pct = 96.5 if pp_status == "finished" else 95.5
            hb_ceiling = 97.0
        elif "Thumbnail" in pp_name or "SmartThumbnail" in pp_name:
            desc = "Обработка и вшивание обложки"
            target_pct = 98.0 if pp_status == "finished" else 97.0
            hb_ceiling = 98.5
        elif "MoveFiles" in pp_name:
            desc = "Сохранение готового файла"
            target_pct = 98.5
            hb_ceiling = 99.2

        final_pct = round(min(max(self._max_percentage, target_pct), 98.8), 1)
        self._max_percentage = final_pct
        self.set_stage_heartbeat(hb_ceiling, desc, is_processing=True)

        prog = DownloadProgress(
            status=DownloadStatus.PROCESSING,
            percentage=final_pct,
            speed_str="Обработка",
            eta_str=f"{int(elapsed)}с",
            step_description=desc,
            elapsed_seconds=elapsed,
        )
        self.emit(prog)
