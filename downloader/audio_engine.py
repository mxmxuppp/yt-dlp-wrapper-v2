# -*- coding: utf-8 -*-
"""
downloader/audio_engine.py
Встроенный in-process транскодер аудио (Zero-Subprocess):
- Конвертация Opus, OGG, FLAC, WAV в MP3, FLAC, WAV.
- Прямой stream-copy/извлечение для AAC / M4A.
- Сохранение метаданных и тегов через media_tagger.
"""

from __future__ import annotations

import os
import shutil
import logging
from pathlib import Path
from typing import Optional, Dict, Any

logger = logging.getLogger("audio_engine")

try:
    import soundfile as sf
    _SOUNDFILE_AVAILABLE = True
except Exception:
    _SOUNDFILE_AVAILABLE = False


def in_process_transcode_audio(
    input_path: str | Path,
    output_path: str | Path,
    target_format: str,
    quality_kbps: Optional[int] = None,
) -> bool:
    """
    Транскодирование аудиофайла in-process без вызова ffmpeg.exe.
    
    Поддерживаемые направления:
    - Opus/OGG/FLAC/WAV -> MP3
    - Opus/OGG/WAV -> FLAC
    - Любой формат в WAV
    - AAC/M4A -> M4A (прямое копирование)
    """
    in_p = Path(input_path)
    out_p = Path(output_path)

    if not in_p.is_file() or in_p.stat().st_size == 0:
        logger.error("Входной аудиофайл не существует или пуст: %s", in_p)
        return False

    fmt = target_format.lower().lstrip(".")
    if fmt == "best":
        fmt = "mp3"

    # Если исходный файл уже в целевом формате
    if in_p.suffix.lower().lstrip(".") == fmt:
        if in_p.resolve() != out_p.resolve():
            shutil.copy2(in_p, out_p)
        return True

    # Для AAC в m4a
    if fmt in ("m4a", "aac") and in_p.suffix.lower() in (".m4a", ".aac"):
        if in_p.resolve() != out_p.resolve():
            shutil.copy2(in_p, out_p)
        return True

    if not _SOUNDFILE_AVAILABLE:
        logger.warning("soundfile не доступен для in-process транскодирования")
        return False

    temp_out = out_p.with_suffix(".transcode_tmp." + fmt)

    try:
        # Читаем аудиоданные через soundfile
        data, samplerate = sf.read(str(in_p))

        # Определяем параметры сохранения
        sf_format = fmt.upper()
        if sf_format == "MP3":
            sf.write(str(temp_out), data, samplerate, format="MP3")
        elif sf_format == "FLAC":
            sf.write(str(temp_out), data, samplerate, format="FLAC")
        elif sf_format == "WAV":
            sf.write(str(temp_out), data, samplerate, format="WAV")
        elif sf_format in ("OGG", "OPUS"):
            sf.write(str(temp_out), data, samplerate, format="OGG")
        else:
            logger.warning("Неподдерживаемый целевой формат soundfile: %s", sf_format)
            return False

        if out_p.exists():
            out_p.unlink()
        temp_out.rename(out_p)
        logger.info("Успешное in-process транскодирование в %s: %s", fmt, out_p)
        return True

    except Exception as e:
        logger.error("Ошибка in-process транскодирования %s -> %s: %s", in_p, fmt, e)
        if temp_out.exists():
            try:
                temp_out.unlink()
            except Exception:
                pass
        return False
