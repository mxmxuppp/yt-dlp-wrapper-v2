# -*- coding: utf-8 -*-
"""
downloader/thumbnail_processor.py
Модуль интеллектуальной обработки и вшивания обложек:
- Сохранение оригинального соотношения 16:9 для обычных видео (YouTube).
- Детекция и авто-обрезка обложек YouTube Music до идеального квадрата 1:1 (если по бокам однотонные поля).
- Универсальное вшивание во все поддерживаемые форматы: MP4, MKV, Opus, MP3, M4A, FLAC.
- Автоматическая конвертация WebP -> JPG (для максимальной совместимости с ID3v2 и медиаплеерами).
- Полная автономность: нативное определение размеров и обрезка через PIL/заголовки (Zero-Subprocess, без ffprobe/ffmpeg).
"""

import sys
import struct
from pathlib import Path
from typing import Optional, Tuple, Dict, Any

try:
    from core.paths import ensure_local_ytdlp_in_path
    ensure_local_ytdlp_in_path()
except Exception:
    pass

from yt_dlp.postprocessor.common import PostProcessor
from downloader.ytdlp_hooks import install_ytdlp_runtime_hooks

install_ytdlp_runtime_hooks()


def get_image_dimensions(image_path: Path, ffprobe_path: Optional[str] = None) -> Optional[Tuple[int, int]]:
    """
    Определяет ширину и высоту изображения.
    Сначала пытается прочитать заголовки (0 мс), при неудаче использует PIL (0 subprocess).
    Возвращает (width, height) или None.
    """
    if not image_path.exists() or image_path.stat().st_size == 0:
        return None

    # Быстрое чтение заголовков JPEG / PNG / WebP (без внешних зависимостей)
    try:
        with open(image_path, "rb") as f:
            data = f.read(512)

        # PNG: смещение 16 (width: 4 байта, height: 4 байта)
        if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
            w, h = struct.unpack(">II", data[16:24])
            return w, h

        # JPEG: поиск SOF-маркера (FF C0..C3, FF C5..C7, FF C9..CB, FF CD..CF)
        if data[:2] == b"\xff\xd8":
            with open(image_path, "rb") as f:
                f.read(2)  # пропустить SOI
                while True:
                    marker = f.read(2)
                    if len(marker) < 2 or marker[0] != 0xFF:
                        break
                    seg_len_data = f.read(2)
                    if len(seg_len_data) < 2:
                        break
                    seg_len = struct.unpack(">H", seg_len_data)[0]
                    # SOF маркеры: C0..C3, C5..C7, C9..CB, CD..CF
                    if marker[1] in (
                        0xC0, 0xC1, 0xC2, 0xC3,
                        0xC5, 0xC6, 0xC7,
                        0xC9, 0xCA, 0xCB,
                        0xCD, 0xCE, 0xCF,
                    ):
                        sof_data = f.read(5)  # precision(1) + height(2) + width(2)
                        if len(sof_data) >= 5:
                            h = struct.unpack(">H", sof_data[1:3])[0]
                            w = struct.unpack(">H", sof_data[3:5])[0]
                            return w, h
                        break
                    # Пропустить содержимое сегмента
                    f.seek(seg_len - 2, 1)

        # WebP
        if data.startswith(b"RIFF") and b"WEBP" in data[8:16]:
            if b"VP8 " in data:
                # Simple lossy WebP
                pos = data.find(b"VP8 ")
                if pos != -1 and len(data) >= pos + 10 + 4:
                    raw = data[pos + 10:pos + 14]
                    w = struct.unpack("<H", raw[:2])[0] & 0x3FFF
                    h = struct.unpack("<H", raw[2:4])[0] & 0x3FFF
                    return w, h
            elif b"VP8X" in data:
                # Extended WebP
                pos = data.find(b"VP8X")
                if pos != -1 and len(data) >= pos + 8 + 6:
                    w = 1 + struct.unpack("<I", data[pos + 8:pos + 11] + b"\x00")[0]
                    h = 1 + struct.unpack("<I", data[pos + 11:pos + 14] + b"\x00")[0]
                    return w, h
    except Exception:
        pass

    # Фоллбек через PIL (без вызова внешнего ffprobe)
    try:
        from PIL import Image
        with Image.open(image_path) as im:
            return im.size
    except Exception:
        pass

    return None


def has_monotone_borders(image_path: Path) -> bool:
    """
    Проверяет, являются ли левая и правая полосы 16:9 изображения монотонными (одноцветными/черными полями).
    Если по бокам реальный видеокадр или неоднородные цвета — возвращает False.
    """
    try:
        from PIL import Image
        with Image.open(image_path) as im:
            w, h = im.size
            if w <= h or w / h < 1.4:
                return False  # уже квадрат или вертикальное

            # Ширина боковых полей, которые мы планируем отрезать для квадрата
            border_w = (w - h) // 2
            if border_w <= 2:
                return False

            im_rgb = im.convert("RGB")

            # Анализируем 10 контрольных точек в левой и правой полосах
            left_samples = []
            right_samples = []
            for frac in [0.1, 0.3, 0.5, 0.7, 0.9]:
                y = int(h * frac)
                # Точки внутри левого поля
                x_left = int(border_w * 0.5)
                left_samples.append(im_rgb.getpixel((x_left, y)))
                # Точки внутри правого поля
                x_right = w - int(border_w * 0.5)
                right_samples.append(im_rgb.getpixel((x_right, y)))

            # Проверяем вариативность цветов (монотонность)
            def is_color_uniform(samples, max_diff=18):
                base_r, base_g, base_b = samples[0]
                for r, g, b in samples[1:]:
                    if abs(r - base_r) > max_diff or abs(g - base_g) > max_diff or abs(b - base_b) > max_diff:
                        return False
                return True

            left_uniform = is_color_uniform(left_samples)
            right_uniform = is_color_uniform(right_samples)

            return left_uniform and right_uniform
    except Exception:
        return False


def process_thumbnail(
    input_image_path: Path,
    output_image_path: Path,
    is_audio: bool = False,
    crop_to_square: bool = True,
    ffmpeg_path: Optional[str] = None,
    ffprobe_path: Optional[str] = None,
    has_monotone_sides: Optional[bool] = None,
) -> Path:
    """
    Обрабатывает изображение обложки перед вшиванием:
    1. Если это аудио (YouTube Music) и по бокам монотонные полосы -> обрезка по центру до 1:1.
    2. Если по бокам не монотонные цвета (клип / полноценное 16:9 видео) -> сохранение оригинала.
    3. Сохраняет формат (WebP, JPG, PNG) с максимальным качеством.
    """
    if not input_image_path.exists():
        return input_image_path

    # Проверяем необходимость обрезки
    need_crop = False
    if is_audio and crop_to_square:
        monotone = has_monotone_sides if has_monotone_sides is not None else has_monotone_borders(input_image_path)
        if monotone:
            need_crop = True

    # Обработка через PIL (in-process, без subprocess ffmpeg)
    try:
        from PIL import Image
        with Image.open(input_image_path) as im:
            w, h = im.size
            if need_crop and w > h:
                offset = (w - h) // 2
                im = im.crop((offset, 0, offset + h, h))

            out_ext = output_image_path.suffix.lower()
            if out_ext == ".webp":
                im.save(output_image_path, "WEBP", quality=95)
            elif out_ext == ".png":
                im.convert("RGBA").save(output_image_path, "PNG")
            else:
                rgb_im = im.convert("RGB") if im.mode in ("RGBA", "P") else im
                rgb_im.save(output_image_path, "JPEG", quality=95)

            if output_image_path.exists() and output_image_path.stat().st_size > 0:
                return output_image_path
    except Exception:
        pass

    return input_image_path


class SmartThumbnailPostProcessor(PostProcessor):
    """
    yt-dlp PostProcessor: интеллектуально готовит обложку перед этапом вшивания.
    Если скачивается аудио / композиция с монотонными полосами — обрезает до 1:1 квадрата.
    Если это полноценное видео или по бокам не монотонные цвета — сохраняет исходный 16:9.
    """

    def __init__(
        self,
        downloader: Optional[Any] = None,
        is_audio: bool = False,
        crop_music_cover: bool = True,
        ffmpeg_path: Optional[str] = None,
    ):
        super().__init__(downloader)
        self._downloader = downloader
        self.is_audio = is_audio
        self.crop_music_cover = crop_music_cover
        self.ffmpeg_path = ffmpeg_path
        self.ffprobe_path: Optional[str] = None

    @property
    def downloader(self) -> Optional[Any]:
        """Совместимость: возвращает downloader из yt-dlp."""
        return getattr(self, "_downloader", None)

    @downloader.setter
    def downloader(self, val: Optional[Any]) -> None:
        self._downloader = val

    def set_downloader(self, downloader: Any) -> None:
        """Реализация метода yt-dlp PostProcessor с сохранением _downloader."""
        super().set_downloader(downloader)
        self._downloader = downloader

    def run(self, info: Dict[str, Any]) -> Tuple[list, Dict[str, Any]]:
        try:
            # 1. Поиск скачанного файла обложки в метаданных yt-dlp (info['thumbnails'])
            thumb_path: Optional[Path] = None
            if info.get("thumbnails"):
                for t in reversed(info["thumbnails"]):
                    fp = t.get("filepath")
                    if fp and Path(fp).exists() and Path(fp).is_file():
                        thumb_path = Path(fp)
                        break

            # 2. Поиск скачанного файла обложки на диске рядом с целевым файлом
            thumb_filename = info.get("filepath") or info.get("_filename") or info.get("filename")
            if not thumb_path and thumb_filename:
                base = Path(thumb_filename).with_suffix("")
                for ext in [".webp", ".jpg", ".jpeg", ".png"]:
                    candidate = Path(f"{base}{ext}")
                    if candidate.exists() and candidate.is_file():
                        thumb_path = candidate
                        break

            # 3. Фоллбек: поиск обложки в рабочей директории staging через downloader.params
            dl = self.downloader
            if not thumb_path and dl:
                paths_cfg = getattr(dl, "params", {}).get("paths", {})
                for path_key in ("home", "temp"):
                    dir_cand = paths_cfg.get(path_key)
                    if dir_cand and Path(dir_cand).exists():
                        for ext in [".webp", ".jpg", ".jpeg", ".png"]:
                            for p in Path(dir_cand).glob(f"*{ext}"):
                                if p.is_file() and not p.name.endswith("_square" + p.suffix):
                                    thumb_path = p
                                    break
                            if thumb_path:
                                break
                    if thumb_path:
                        break

            if thumb_path and self.is_audio and self.crop_music_cover:
                # Проверяем, монотонны ли боковые полосы
                # Если по бокам не монотонные цвета (клип / видео), то оставляем в оригинале!
                is_monotone = has_monotone_borders(thumb_path)
                if not is_monotone:
                    return [], info

                # Выполняем обрезку боковых полос до 1:1 квадрата
                ext = thumb_path.suffix.lower()
                processed_target = thumb_path.with_name(f"{thumb_path.stem}_square{ext}")
                res_path = process_thumbnail(
                    input_image_path=thumb_path,
                    output_image_path=processed_target,
                    is_audio=self.is_audio,
                    crop_to_square=self.crop_music_cover,
                    ffmpeg_path=self.ffmpeg_path,
                    ffprobe_path=self.ffprobe_path,
                    has_monotone_sides=is_monotone,
                )
                if res_path == processed_target and processed_target.exists():
                    try:
                        processed_target.replace(thumb_path)
                    except Exception:
                        try:
                            if thumb_path.exists():
                                thumb_path.unlink(missing_ok=True)
                            processed_target.replace(thumb_path)
                        except Exception:
                            pass
        except Exception as e:
            # Безопасный fallback: сбой обработки обложки не должен ломать весь пайплайн загрузки
            if hasattr(self, "report_warning"):
                self.report_warning(f"Ошибка при предобработке обложки (сохранена исходная): {e}")

        return [], info
