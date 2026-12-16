# -*- coding: utf-8 -*-
"""
downloader/engine.py
Библиотечный движок запуска yt-dlp в памяти Python-процесса:
- Работает через встроенный import yt_dlp (без внешнего yt-dlp.exe).
- Изолированное логирование без спама в stdout.
- Динамическое подключение SmartThumbnailPostProcessor (обрезка 1:1 для YTM).
- Корректная обработка исключений и мгновенная отмена через DownloadCancelledError.
"""

import logging
import threading
from typing import Dict, Any, Optional, List, Tuple

_log = logging.getLogger("downloader.engine")

from .models import DownloadCancelledError, DownloaderException
from scraper.models import clean_ytm_author

_YTDLP_LOCK = threading.RLock()
_YTDLP_READY = False
_DEFAULT_ROBUST_YDL_CLS: Any = None


def _ensure_ytdlp_loaded() -> Any:
    """Lazily imports yt_dlp, installs embedded runtime hooks, and defines RobustYoutubeDL."""
    global _YTDLP_READY, _DEFAULT_ROBUST_YDL_CLS
    if _YTDLP_READY and _DEFAULT_ROBUST_YDL_CLS is not None:
        return _DEFAULT_ROBUST_YDL_CLS

    with _YTDLP_LOCK:
        if _YTDLP_READY and _DEFAULT_ROBUST_YDL_CLS is not None:
            return _DEFAULT_ROBUST_YDL_CLS

        try:
            from core.paths import ensure_local_ytdlp_in_path
            ensure_local_ytdlp_in_path()
        except Exception:
            pass

        import yt_dlp
        from downloader.ytdlp_hooks import install_ytdlp_runtime_hooks

        install_ytdlp_runtime_hooks()

        class RobustYoutubeDL(yt_dlp.YoutubeDL):
            """
            Расширенный класс YoutubeDL с защитой от сбоев субтитров:
            1. Сохраняет авторские, автогенерируемые (ASR) и переведённые (&tlang=...) субтитры.
            2. Оборачивает запись субтитров в режим отказоустойчивости (ignoreerrors=True на время _write_subtitles),
               чтобы любые сетевые сбои субтитров (429, 404, тайм-аут) выводили предупреждение,
               но никогда не прерывали загрузку основного видео/аудио потока.
            """

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.cancel_event = self.params.get("cancel_event")

            def process_info(self, info_dict):
                if isinstance(info_dict, dict):
                    webpage_url = str(info_dict.get("webpage_url") or info_dict.get("original_url") or "").lower()
                    if self.params.get("strip_ytm_topic") or "music.youtube.com" in webpage_url:
                        for field in ("artist", "uploader", "channel", "creator", "album_artist"):
                            val = info_dict.get(field)
                            if isinstance(val, str) and val.strip():
                                info_dict[field] = clean_ytm_author(val)
                        artists = info_dict.get("artists")
                        if isinstance(artists, list):
                            info_dict["artists"] = [
                                clean_ytm_author(a) if isinstance(a, str) else a
                                for a in artists
                            ]
                return super().process_info(info_dict)

            def trouble(self, *args, **kwargs):
                if self.cancel_event and self.cancel_event.is_set():
                    raise DownloadCancelledError("Загрузка отменена")
                return super().trouble(*args, **kwargs)

            def _write_subtitles(self, info_dict, filename):
                orig_ignore = self.params.get("ignoreerrors")
                try:
                    self.params["ignoreerrors"] = True
                    return super()._write_subtitles(info_dict, filename)
                finally:
                    self.params["ignoreerrors"] = orig_ignore

        _DEFAULT_ROBUST_YDL_CLS = RobustYoutubeDL
        globals().setdefault("RobustYoutubeDL", RobustYoutubeDL)
        _YTDLP_READY = True
        return _DEFAULT_ROBUST_YDL_CLS


def __getattr__(name: str) -> Any:
    if name == "RobustYoutubeDL":
        return _ensure_ytdlp_loaded()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class DownloaderLogger:
    """Изолированный логгер для перехвата сообщений yt-dlp и FFmpeg."""

    def __init__(self):
        self.warnings: List[str] = []
        self.errors: List[str] = []
        self.debug_logs: List[str] = []

    def debug(self, msg: str) -> None:
        self.debug_logs.append(msg)

    def info(self, msg: str) -> None:
        self.debug_logs.append(msg)

    _LOGGED_WARNING_MARKERS = (
        "challenge",
        "quickjs",
        "only images",
        "skipping",
        "failed",
        "error",
        "sign in",
        "bot",
        "403",
        "429",
    )

    def warning(self, msg: str) -> None:
        self.warnings.append(msg)
        if msg:
            low = str(msg).lower()
            if any(m in low for m in self._LOGGED_WARNING_MARKERS):
                _log.warning("yt-dlp warning: %s", str(msg).splitlines()[0][:300])

    def error(self, msg: str) -> None:
        self.errors.append(msg)
        if msg:
            _log.warning("yt-dlp error: %s", str(msg).splitlines()[0][:300])


class YtdlpDownloadEngine:
    """
    Исполнитель загрузки и пост-процессинга через библиотеку yt_dlp.
    """

    @staticmethod
    def execute(
        url: str,
        ydl_opts: Dict[str, Any],
        is_audio: bool = False,
        crop_music_cover: bool = True,
        ffmpeg_path: Optional[str] = None,
        cancel_event: Optional[threading.Event] = None,
        pre_extracted_info: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Dict[str, Any], List[str]]:
        """
        Запускает загрузку в памяти текущего потока.
        Возвращает (info_dict, warnings).
        """
        if cancel_event and cancel_event.is_set():
            raise DownloadCancelledError("Загрузка отменена до начала исполнения")

        ydl_cls = globals().get("RobustYoutubeDL")
        if ydl_cls is None:
            ydl_cls = _ensure_ytdlp_loaded()
        else:
            _ensure_ytdlp_loaded()

        from yt_dlp.utils import DownloadError, GeoRestrictedError
        from .thumbnail_processor import SmartThumbnailPostProcessor

        logger = ydl_opts.get("logger")
        if not logger:
            logger = DownloaderLogger()
            ydl_opts["logger"] = logger

        if cancel_event is not None:
            ydl_opts["cancel_event"] = cancel_event

        try:
            with ydl_cls(ydl_opts) as ydl:
                # Добавляем наш умный обработчик обложек (обрезка полос для музыки 1:1)
                smart_thumb_pp = SmartThumbnailPostProcessor(
                    downloader=ydl,
                    is_audio=is_audio,
                    crop_music_cover=crop_music_cover,
                    ffmpeg_path=ffmpeg_path,
                )
                inserted = False
                pps = getattr(ydl, "_pps", {}).get("post_process", [])
                for i, pp in enumerate(pps):
                    cls_name = pp.__class__.__name__.lower()
                    if "embed" in cls_name and "thumbnail" in cls_name:
                        smart_thumb_pp.set_downloader(ydl)
                        pps.insert(i, smart_thumb_pp)
                        inserted = True
                        break
                if not inserted:
                    ydl.add_post_processor(smart_thumb_pp)

                # Make subtitle embedding resilient: if FFmpeg fails to mux .vtt/auto-captions
                # into MP4 (mov_text), keep the downloaded video instead of failing at 99%.
                for pp in list(pps):
                    if pp.__class__.__name__ == "FFmpegEmbedSubtitlePP":
                        _orig_sub_run = pp.run

                        def _safe_sub_run(info_dict, _orig=_orig_sub_run, _ydl=ydl, _cancel=cancel_event):
                            if _cancel and _cancel.is_set():
                                raise DownloadCancelledError("Загрузка отменена")
                            try:
                                return _orig(info_dict)
                            except DownloadCancelledError:
                                raise
                            except Exception as sub_err:
                                if _cancel and _cancel.is_set():
                                    raise DownloadCancelledError("Загрузка отменена") from sub_err
                                # Clean up partial temp file left by failed subtitle muxing
                                try:
                                    from pathlib import Path
                                    fp = info_dict.get("filepath") or info_dict.get("_filename")
                                    if fp:
                                        p = Path(fp)
                                        temp_p = p.with_name(f"{p.stem}.temp{p.suffix}")
                                        if temp_p.is_file():
                                            temp_p.unlink()
                                except Exception:
                                    pass
                                _ydl.report_warning(
                                    f"Не удалось вшить субтитры (видео сохранено без них): {sub_err}"
                                )
                                return [], info_dict

                        pp.run = _safe_sub_run

                # Запуск скачивания и пост-процессинга с получением info_dict в один проход
                info = None
                if pre_extracted_info and isinstance(pre_extracted_info, dict):
                    try:
                        info = ydl.process_ie_result(dict(pre_extracted_info), download=True) or {}
                    except DownloadCancelledError:
                        raise
                    except Exception as pre_err:
                        if cancel_event and cancel_event.is_set():
                            raise DownloadCancelledError("Загрузка отменена") from pre_err
                        err_low = str(pre_err).lower()
                        if any(k in err_low for k in ("postprocessing", "ffmpeg", "embed", "subtitle", "remux", "merge", "mutagen")):
                            raise
                        _log.info(
                            "pre_extracted_info не сработал (%s: %s) — переход к extract_info",
                            type(pre_err).__name__,
                            pre_err,
                        )
                        info = None

                if not info:
                    info = ydl.extract_info(url, download=True) or {}
                if cancel_event and cancel_event.is_set():
                    raise DownloadCancelledError("Загрузка отменена")
                warnings = getattr(logger, "warnings", [])
                return info, warnings

        except DownloadCancelledError:
            raise
        except GeoRestrictedError as e:
            raise DownloaderException(f"Контент недоступен в регионе прокси: {e}") from e
        except DownloadError as e:
            if cancel_event and cancel_event.is_set():
                raise DownloadCancelledError("Загрузка отменена") from e
            recent_logs = "\n".join(logger.debug_logs[-8:]) if hasattr(logger, "debug_logs") and logger.debug_logs else ""
            raise DownloaderException(f"Ошибка загрузки yt-dlp: {e}\nЛоги FFmpeg:\n{recent_logs}") from e
        except Exception as e:
            if cancel_event and cancel_event.is_set():
                raise DownloadCancelledError("Загрузка отменена") from e
            _log.exception("Непредвиденный сбой загрузчика для %s: %s", url, e)
            recent_logs = "\n".join(logger.debug_logs[-8:]) if hasattr(logger, "debug_logs") and logger.debug_logs else ""
            raise DownloaderException(f"Непредвиденный сбой загрузчика: {e}\nЛоги FFmpeg:\n{recent_logs}") from e
