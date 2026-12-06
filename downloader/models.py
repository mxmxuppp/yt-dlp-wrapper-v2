# -*- coding: utf-8 -*-
"""
downloader/models.py
Типизированные модели данных, перечисления состояний и исключения модуля Downloader.
"""

from enum import Enum
from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional, List, Dict, Any


class DownloadStatus(str, Enum):
    """Жизненный цикл задачи загрузки."""
    QUEUED = "queued"                  # В очереди на скачивание
    PREPARING = "preparing"            # Проверка дисков, подготовка staging-директории
    DOWNLOADING = "downloading"        # Активная загрузка видео/аудио потоков из сети
    PROCESSING = "processing"          # Пост-обработка FFmpeg (мерджинг, конвертация, обложки)
    FINALIZING = "finalizing"          # Перемещение готового файла в целевую директорию
    COMPLETED = "completed"            # Загрузка и обработка успешно завершены
    CANCELLED = "cancelled"            # Задача отменена пользователем
    ERROR = "error"                    # Ошибка в процессе загрузки или обработки


class DownloaderException(Exception):
    """Базовое исключение подсистемы загрузки."""
    pass


class InsufficientDiskSpaceError(DownloaderException):
    """Исключение при нехватке места на всех доступных накопителях (%TEMP% и TargetDir)."""
    def __init__(self, required_bytes: int, temp_free_bytes: int, target_free_bytes: int):
        self.required_bytes = required_bytes
        self.temp_free_bytes = temp_free_bytes
        self.target_free_bytes = target_free_bytes
        req_mb = required_bytes / (1024 * 1024)
        t_mb = temp_free_bytes / (1024 * 1024)
        tgt_mb = target_free_bytes / (1024 * 1024)
        super().__init__(
            f"Недостаточно свободного места на дисках! Требуется: {req_mb:.1f} МБ. "
            f"Свободно на %TEMP%: {t_mb:.1f} МБ, на целевом диске: {tgt_mb:.1f} МБ."
        )


class DownloadCancelledError(DownloaderException):
    """Исключение при принудительной отмене загрузки пользователем."""
    pass


@dataclass
class StorageInfo:
    """Информация о выбранной рабочей области временных файлов."""
    staging_dir: Path                           # Путь к рабочей временной папке
    is_temp_fallback: bool                      # True, если использован целевой диск из-за нехватки места на %TEMP%
    target_dir: Path                            # Итоговая папка назначения
    required_space_bytes: int                   # Расчетное требуемое место


@dataclass
class DownloadProgress:
    """Структурированные данные о текущем прогрессе загрузки и пост-обработки."""
    status: DownloadStatus                      # Текущий статус
    percentage: float = 0.0                     # Процент выполнения (0.0 - 100.0)
    downloaded_bytes: int = 0                   # Скачано байт
    total_bytes: int = 0                        # Общий размер в байтах (или расчетный)
    speed_bytes_sec: float = 0.0                # Скорость (байт/сек)
    speed_str: str = ""                         # Человекочитаемая скорость (например "4.2 МБ/с")
    eta_seconds: Optional[int] = None           # Оставшееся время (сек)
    eta_str: str = ""                           # Человекочитаемое ETA (например "01:25")
    current_filename: str = ""                  # Текущий обрабатываемый файл
    step_description: str = ""                  # Описание текущего действия (скачивание, мерджинг, обложка)
    elapsed_seconds: float = 0.0                # Прошло секунд с момента запуска


@dataclass
class DownloadResult:
    """Итоговый отчет о завершении задачи загрузки."""
    success: bool                               # Успешность операции
    final_filepath: Optional[str] = None        # Абсолютный путь к созданному файлу
    file_size_bytes: int = 0                    # Итоговый размер файла на диске
    duration_seconds: int = 0                   # Длительность трека/видео в секундах
    elapsed_seconds: float = 0.0                # Затраченное суммарное время
    error_message: Optional[str] = None         # Текст ошибки, если success=False
    warnings: List[str] = field(default_factory=list) # Предупреждения в процессе выполнения
    metadata: Dict[str, Any] = field(default_factory=dict) # Метаданные скачанного медиа
