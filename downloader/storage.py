# -*- coding: utf-8 -*-
"""
downloader/storage.py
Модуль интеллектуального управления дисковым пространством и изоляции временных файлов:
- Динамический расчет требуемого дискового пространства с защитным буфером ОС.
- Проверка доступного места на системном диске (%TEMP%) и диске назначения (TargetDir).
- Отмена задачи с генерацией InsufficientDiskSpaceError, если места не хватает нигде.
- Staging-изоляция: скачивание и пост-обработка строго во временной поддиректории.
- Атомарное перемещение готового файла (0 мс на одном томе через os.replace).
- Гарантированная зачистка временных папок с обходом блокировок Windows (shutil.rmtree + retry).
"""

import os
import sys
import uuid
import stat
import time
import shutil
from pathlib import Path
from typing import Union, Optional

from .models import StorageInfo, InsufficientDiskSpaceError


# Константы резервирования дискового пространства
MIN_OS_HEADROOM_BYTES: int = 2 * 1024 * 1024 * 1024       # 2.0 ГБ буфер для стабильной работы ОС
DEFAULT_VIDEO_ESTIMATE_BYTES: int = 500 * 1024 * 1024     # 500 МБ по умолчанию для видео, если размер неизвестен
DEFAULT_AUDIO_ESTIMATE_BYTES: int = 100 * 1024 * 1024     # 100 МБ по умолчанию для аудио
SAFETY_FACTOR: float = 2.5                                # 2.5x запас на исходные фрагменты + мердж + обложки


def _resolve_existing_dir(path: Union[str, Path]) -> Path:
    """Находит ближайшую существующую родительскую директорию для проверки disk_usage."""
    p = Path(path).resolve()
    while not p.exists() and p.parent != p:
        p = p.parent
    return p if p.exists() else Path.home()


def get_disk_free_space(path: Union[str, Path]) -> int:
    """
    Возвращает количество свободных байт на томе, где расположен указанный путь.
    """
    check_dir = _resolve_existing_dir(path)
    try:
        return shutil.disk_usage(check_dir).free
    except Exception:
        # Защитный фоллбек при сбоях Win32 API
        return 0


def calculate_required_space(
    estimated_size_bytes: Optional[int] = None,
    is_audio: bool = False,
    safety_factor: float = SAFETY_FACTOR,
    min_headroom_bytes: int = MIN_OS_HEADROOM_BYTES,
) -> int:
    """
    Вычисляет необходимый объем свободного дискового пространства:
    required = (estimated_size * safety_factor) + min_headroom.
    """
    if estimated_size_bytes and estimated_size_bytes > 0:
        base_size = estimated_size_bytes
    else:
        base_size = DEFAULT_AUDIO_ESTIMATE_BYTES if is_audio else DEFAULT_VIDEO_ESTIMATE_BYTES

    return int(base_size * safety_factor) + min_headroom_bytes


def prepare_staging_area(
    target_dir: Union[str, Path],
    estimated_size_bytes: Optional[int] = None,
    is_audio: bool = False,
    task_id: Optional[str] = None,
    min_headroom_bytes: int = MIN_OS_HEADROOM_BYTES,
) -> StorageInfo:
    """
    Выбирает оптимальное место для временных файлов (Staging Area):
    1. Расчет требуемого объема.
    2. Проверка места на системном диске (%TEMP%). Если хватает -> staging в %TEMP%.
    3. Если на %TEMP% мало места, проверка целевого диска (target_dir).
       Если хватает -> staging в <target_dir>/.ytdlp_temp_<id>/
    4. Если места не хватает НИ НА ОДНОМ диске -> выброс InsufficientDiskSpaceError (загрузка отменяется).
    """
    target_path = Path(target_dir).resolve()
    target_path.mkdir(parents=True, exist_ok=True)

    required_bytes = calculate_required_space(
        estimated_size_bytes=estimated_size_bytes,
        is_audio=is_audio,
        min_headroom_bytes=min_headroom_bytes,
    )

    # 1. Проверяем свободное место
    from core.paths import get_staging_dir
    temp_root = get_staging_dir().resolve()
    temp_free = get_disk_free_space(temp_root)
    target_free = get_disk_free_space(target_path)

    unique_id = task_id or uuid.uuid4().hex[:12]
    folder_name = f"ytdlp_temp_{unique_id}"

    same_volume = bool(
        target_path.drive
        and temp_root.drive
        and target_path.drive.lower() == temp_root.drive.lower()
    )

    # Сценарий 0 (максимальная скорость): если target_dir на ДРУГОМ диске и там хватает места,
    # ставим скрытый staging прямо на целевом томе, чтобы safe_move был атомарным os.replace за 0 мс
    # вместо физического копирования сотен мегабайт между дисками.
    if not same_volume and target_free >= required_bytes:
        try:
            staging_dir = target_path / f".{folder_name}"
            staging_dir.mkdir(parents=True, exist_ok=True)
            _set_windows_hidden_attr(staging_dir)
            return StorageInfo(
                staging_dir=staging_dir,
                is_temp_fallback=False,
                target_dir=target_path,
                required_space_bytes=required_bytes,
            )
        except Exception:
            pass

    # Сценарий А: на системном staging-диске (тот же том или fallback) достаточно места
    if temp_free >= required_bytes:
        staging_dir = temp_root / folder_name
        staging_dir.mkdir(parents=True, exist_ok=True)
        return StorageInfo(
            staging_dir=staging_dir,
            is_temp_fallback=False,
            target_dir=target_path,
            required_space_bytes=required_bytes,
        )

    # Сценарий Б: на %TEMP% места мало, но на диске назначения достаточно
    if target_free >= required_bytes:
        # Создаем скрытую временную папку рядом с целевой директорией
        staging_dir = target_path / f".{folder_name}"
        staging_dir.mkdir(parents=True, exist_ok=True)
        _set_windows_hidden_attr(staging_dir)
        return StorageInfo(
            staging_dir=staging_dir,
            is_temp_fallback=True,
            target_dir=target_path,
            required_space_bytes=required_bytes,
        )

    # Сценарий В: КРИТИЧЕСКИЙ — места нет ни на одном диске
    raise InsufficientDiskSpaceError(
        required_bytes=required_bytes,
        temp_free_bytes=temp_free,
        target_free_bytes=target_free,
    )


def safe_move(
    source_file: Union[str, Path],
    destination_file: Union[str, Path],
    no_overwrites: bool = False,
) -> Path:
    """
    Безопасно перемещает файл из staging-директории в финальное место.
    - Внутри одного раздела/диска: молниеносный атомарный rename (0 мс в NTFS через os.replace).
    - Между разными дисками (например %TEMP% на C: в Downloads на D:): надежный shutil.move.
    - При no_overwrites=True: защищает существующие файлы от перезаписи, добавляя числовой суффикс (1, 2...).
    """
    src = Path(source_file).resolve()
    dst = Path(destination_file).resolve()

    if not src.exists() or not src.is_file():
        raise FileNotFoundError(f"Исходный файл для перемещения не найден: {src}")

    dst.parent.mkdir(parents=True, exist_ok=True)

    if dst.exists():
        if no_overwrites:
            base_stem = dst.stem
            ext = dst.suffix
            counter = 1
            while dst.exists():
                dst = dst.parent / f"{base_stem} ({counter}){ext}"
                counter += 1
        else:
            try:
                dst.unlink()
            except Exception:
                pass

    # Защита от кратковременных блокировок Windows (антивирус, Microsoft Defender, индексатор)
    max_move_attempts = 6
    last_exc = None
    for attempt in range(max_move_attempts):
        try:
            # Атомарный перенос (0 мс внутри одного тома)
            os.replace(src, dst)
            return dst
        except OSError as e:
            last_exc = e
            try:
                # Фоллбек на межфайловый перенос (между разными физическими/логическими дисками)
                shutil.move(str(src), str(dst))
                return dst
            except OSError as e2:
                last_exc = e2

        if attempt < max_move_attempts - 1:
            time.sleep(0.15)

    if last_exc:
        raise last_exc

    return dst


def _remove_readonly(func, path, exc_info):
    """Сбрасывает readonly флаг при ошибках удаления файлов на Windows."""
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except Exception:
        pass


def cleanup_staging_dir(staging_dir: Union[str, Path], max_retries: int = 5, retry_delay: float = 0.2) -> bool:
    """
    Гарантированно удаляет staging-директорию со всеми недокачанными или промежуточными файлами.
    Использует цикл повторов для обхода временных блокировок дескрипторов Windows (FFmpeg / антивирус).
    """
    st_path = Path(staging_dir)
    if not st_path.exists():
        return True

    for attempt in range(max_retries):
        try:
            shutil.rmtree(st_path, onerror=_remove_readonly)
            if not st_path.exists():
                return True
        except Exception:
            pass

        if attempt < max_retries - 1:
            time.sleep(retry_delay)

    # Если после ретраев папка всё ещё существует
    return not st_path.exists()


def _set_windows_hidden_attr(path: Path) -> None:
    """Устанавливает атрибут скрытой папки (FILE_ATTRIBUTE_HIDDEN) на Windows."""
    if sys.platform.startswith("win"):
        try:
            import ctypes
            FILE_ATTRIBUTE_HIDDEN = 0x02
            ctypes.windll.kernel32.SetFileAttributesW(str(path), FILE_ATTRIBUTE_HIDDEN)
        except Exception:
            pass
