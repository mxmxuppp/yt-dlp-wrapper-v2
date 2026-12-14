# -*- coding: utf-8 -*-
"""
downloader/mp4_muxer.py
Высокоскоростной in-process ремуксер контейнеров MP4/M4A (ISO/IEC 14496-12).
Позволяет склеивать DASH-потоки (видео MP4 + аудио M4A) без вызова ffmpeg.exe:
- Потоковое копирование медиа-данных (mdat) без перекодирования.
- Автоматическая коррекция chunk offset таблиц (stco / co64).
- Обновление track_id и tkhd/mvhd заголовков.
- Буферизованная запись (потребление RAM < 4 МБ даже на файлах 4K в десятки гигабайт).
"""

from __future__ import annotations

import os
import struct
import shutil
import logging
from pathlib import Path
from typing import List, Tuple, Optional, BinaryIO

logger = logging.getLogger("mp4_muxer")

BUFFER_SIZE = 1024 * 1024  # 1 MB chunk buffer for disk streaming


class BoxInfo:
    __slots__ = ("type", "offset", "size", "hdr_size")

    def __init__(self, btype: bytes, offset: int, size: int, hdr_size: int):
        self.type = btype
        self.offset = offset
        self.size = size
        self.hdr_size = hdr_size

    @property
    def payload_offset(self) -> int:
        return self.offset + self.hdr_size

    @property
    def payload_size(self) -> int:
        return self.size - self.hdr_size


def read_box_headers(f: BinaryIO, length: Optional[int] = None) -> List[BoxInfo]:
    """Считывает заголовки боксов верхнего уровня из файлового потока."""
    boxes: List[BoxInfo] = []
    start_pos = f.tell()
    end_pos = start_pos + length if length is not None else None

    while True:
        curr = f.tell()
        if end_pos is not None and curr >= end_pos:
            break

        header = f.read(8)
        if len(header) < 8:
            break

        size, btype = struct.unpack(">I4s", header)
        hdr_size = 8
        if size == 1:
            ext_hdr = f.read(8)
            if len(ext_hdr) < 8:
                break
            size = struct.unpack(">Q", ext_hdr)[0]
            hdr_size = 16
        elif size == 0:
            # Box extends to end of file
            if end_pos is not None:
                size = end_pos - curr
            else:
                f.seek(0, os.SEEK_END)
                size = f.tell() - curr
                f.seek(curr + hdr_size, os.SEEK_SET)

        boxes.append(BoxInfo(btype, curr, size, hdr_size))
        f.seek(curr + size, os.SEEK_SET)

    return boxes


def rebuild_box(btype: bytes, payload: bytes) -> bytes:
    """Упаковывает payload в стандартный 32-битный бокс."""
    return struct.pack(">I4s", len(payload) + 8, btype) + payload


def _shift_chunk_offsets_recursive(container_payload: bytes, target_chain: List[bytes], delta: int) -> bytes:
    """Рекурсивный поиск бокса stco или co64 по цепочке и смещение оффсетов на delta."""
    if not target_chain:
        return container_payload

    target = target_chain[0]
    out = bytearray()
    offset = 0
    total = len(container_payload)

    while offset < total:
        if offset + 8 > total:
            out += container_payload[offset:]
            break

        size, btype = struct.unpack(">I4s", container_payload[offset:offset + 8])
        hdr = 8
        if size == 1:
            size = struct.unpack(">Q", container_payload[offset + 8:offset + 16])[0]
            hdr = 16
        elif size == 0:
            size = total - offset

        payload = container_payload[offset + hdr:offset + size]

        if btype == target:
            if len(target_chain) == 1:
                # Нашли целевую таблицу смещений!
                if btype == b"stco":
                    ver_flags, count = struct.unpack(">II", payload[:8])
                    offsets = struct.unpack(f">{count}I", payload[8:8 + count * 4])
                    new_offsets = [off + delta for off in offsets]
                    new_payload = struct.pack(">II", ver_flags, count) + struct.pack(f">{count}I", *new_offsets)
                    out += rebuild_box(btype, new_payload)
                elif btype == b"co64":
                    ver_flags, count = struct.unpack(">II", payload[:8])
                    offsets = struct.unpack(f">{count}Q", payload[8:8 + count * 8])
                    new_offsets = [off + delta for off in offsets]
                    new_payload = struct.pack(">II", ver_flags, count) + struct.pack(f">{count}Q", *new_offsets)
                    out += rebuild_box(btype, new_payload)
                else:
                    out += rebuild_box(btype, payload)
            else:
                new_sub = _shift_chunk_offsets_recursive(payload, target_chain[1:], delta)
                out += rebuild_box(btype, new_sub)
        else:
            out += rebuild_box(btype, payload)

        offset += size

    return bytes(out)


def update_tkhd_track_id(trak_payload: bytes, new_id: int) -> bytes:
    """Обновляет track_id внутри tkhd бокса трека."""
    out = bytearray()
    offset = 0
    total = len(trak_payload)

    while offset < total:
        if offset + 8 > total:
            out += trak_payload[offset:]
            break

        size, btype = struct.unpack(">I4s", trak_payload[offset:offset + 8])
        hdr = 8
        if size == 1:
            size = struct.unpack(">Q", trak_payload[offset + 8:offset + 16])[0]
            hdr = 16
        elif size == 0:
            size = total - offset

        payload = trak_payload[offset + hdr:offset + size]

        if btype == b"tkhd":
            barr = bytearray(payload)
            version = barr[0]
            # tkhd track_id находится по смещению 12 (для v0) или 20 (для v1)
            id_pos = 12 if version == 0 else 20
            struct.pack_into(">I", barr, id_pos, new_id)
            out += rebuild_box(btype, bytes(barr))
        else:
            out += rebuild_box(btype, payload)

        offset += size

    return bytes(out)


def copy_stream_section(src: BinaryIO, dst: BinaryIO, offset: int, length: int) -> None:
    """Копирует фрагмент файла блоками BUFFER_SIZE."""
    src.seek(offset, os.SEEK_SET)
    remaining = length
    while remaining > 0:
        chunk = src.read(min(remaining, BUFFER_SIZE))
        if not chunk:
            break
        dst.write(chunk)
        remaining -= len(chunk)


def remux_mp4(video_path: str | Path, audio_path: str | Path, output_path: str | Path) -> bool:
    """
    Выполняет ремуксинг видео MP4 и аудио M4A/MP4 в единый MP4 файл.
    Возвращает True в случае успеха.
    """
    v_path = Path(video_path)
    a_path = Path(audio_path)
    out_path = Path(output_path)
    temp_out = out_path.with_suffix(".mux_tmp.mp4")

    if not v_path.is_file() or not a_path.is_file():
        logger.error("Исходные файлы не найдены: video=%s, audio=%s", v_path, a_path)
        return False

    try:
        with open(v_path, "rb") as f_v, open(a_path, "rb") as f_a:
            v_box_list = read_box_headers(f_v)
            a_box_list = read_box_headers(f_a)

            # Reject fragmented MP4 (DASH fMP4 has moof/sidx or multiple mdat boxes);
            # remux_mp4 only handles standard non-fragmented single-mdat MP4 containers.
            if any(b.type in (b"moof", b"styp") for b in v_box_list) or any(b.type in (b"moof", b"styp") for b in a_box_list):
                logger.debug("Фрагментированный fMP4 обнаружен (moof/styp) — передаём в FFmpeg: %s", v_path.name)
                return False
            if sum(1 for b in v_box_list if b.type == b"mdat") != 1 or sum(1 for b in a_box_list if b.type == b"mdat") != 1:
                logger.debug("Несколько или ноль mdat боксов — передаём в FFmpeg: %s", v_path.name)
                return False

            v_boxes = {b.type: b for b in v_box_list}
            a_boxes = {b.type: b for b in a_box_list}

            if b"ftyp" not in v_boxes or b"moov" not in v_boxes or b"mdat" not in v_boxes:
                logger.error("Некорректная структура видео MP4: %s", v_path)
                return False
            if b"moov" not in a_boxes or b"mdat" not in a_boxes:
                logger.error("Некорректная структура аудио M4A: %s", a_path)
                return False

            # Читаем ftyp видеофайла
            f_v.seek(v_boxes[b"ftyp"].payload_offset)
            ftyp_payload = f_v.read(v_boxes[b"ftyp"].payload_size)
            ftyp_bytes = rebuild_box(b"ftyp", ftyp_payload)

            # Вычисляем размеры mdat
            v_mdat = v_boxes[b"mdat"]
            a_mdat = a_boxes[b"mdat"]
            combined_mdat_size = v_mdat.payload_size + a_mdat.payload_size
            if combined_mdat_size + 8 > 0xFFFFFFFF:
                logger.debug("Размер mdat > 4 ГБ — передаём в FFmpeg")
                return False

            # Смещения в результирующем файле
            # Результирующий файл: [ftyp] [mdat_header] [v_payload] [a_payload] [moov]
            new_v_mdat_offset = len(ftyp_bytes) + 8
            new_a_mdat_offset = new_v_mdat_offset + v_mdat.payload_size

            old_v_mdat_offset = v_mdat.payload_offset
            old_a_mdat_offset = a_mdat.payload_offset

            v_delta = new_v_mdat_offset - old_v_mdat_offset
            a_delta = new_a_mdat_offset - old_a_mdat_offset

            # Читаем moov боксы
            f_v.seek(v_boxes[b"moov"].payload_offset)
            v_moov_raw = f_v.read(v_boxes[b"moov"].payload_size)

            f_a.seek(a_boxes[b"moov"].payload_offset)
            a_moov_raw = f_a.read(a_boxes[b"moov"].payload_size)

            # Парсим moov
            v_sub_boxes = read_box_headers(io_wrap(v_moov_raw), len(v_moov_raw))
            a_sub_boxes = read_box_headers(io_wrap(a_moov_raw), len(a_moov_raw))

            if any(b.type == b"mvex" for b in v_sub_boxes) or any(b.type == b"mvex" for b in a_sub_boxes):
                logger.debug("Обнаружен mvex бокс (fMP4) — передаём в FFmpeg")
                return False

            # Извлекаем trak
            v_trak_box = next((b for b in v_sub_boxes if b.type == b"trak"), None)
            a_trak_box = next((b for b in a_sub_boxes if b.type == b"trak"), None)

            if not v_trak_box or not a_trak_box:
                logger.error("Не найдены trak боксы в контейнерах")
                return False

            v_trak_payload = v_moov_raw[v_trak_box.payload_offset:v_trak_box.offset + v_trak_box.size]
            a_trak_payload = a_moov_raw[a_trak_box.payload_offset:a_trak_box.offset + a_trak_box.size]

            # Корректируем смещения в stco/co64
            new_v_trak = _shift_chunk_offsets_recursive(v_trak_payload, [b"mdia", b"minf", b"stbl", b"stco"], v_delta)
            new_v_trak = _shift_chunk_offsets_recursive(new_v_trak, [b"mdia", b"minf", b"stbl", b"co64"], v_delta)

            new_a_trak = update_tkhd_track_id(a_trak_payload, 2)
            new_a_trak = _shift_chunk_offsets_recursive(new_a_trak, [b"mdia", b"minf", b"stbl", b"stco"], a_delta)
            new_a_trak = _shift_chunk_offsets_recursive(new_a_trak, [b"mdia", b"minf", b"stbl", b"co64"], a_delta)

            # Собираем результирующий moov
            new_moov_payload = bytearray()
            for b in v_sub_boxes:
                payload = v_moov_raw[b.payload_offset:b.offset + b.size]
                if b.type == b"trak":
                    new_moov_payload += rebuild_box(b"trak", new_v_trak)
                    new_moov_payload += rebuild_box(b"trak", new_a_trak)
                elif b.type == b"mvhd":
                    barr = bytearray(payload)
                    # next_track_id — последние 4 байта mvhd
                    struct.pack_into(">I", barr, len(barr) - 4, 3)
                    new_moov_payload += rebuild_box(b.type, bytes(barr))
                elif b.type in (b"iods", b"udta"):
                    new_moov_payload += rebuild_box(b.type, payload)

            moov_bytes = rebuild_box(b"moov", bytes(new_moov_payload))

            # Записываем результирующий файл
            with open(temp_out, "wb") as f_out:
                # 1. ftyp
                f_out.write(ftyp_bytes)

                # 2. mdat заголовок
                if combined_mdat_size + 8 <= 0xFFFFFFFF:
                    f_out.write(struct.pack(">I4s", combined_mdat_size + 8, b"mdat"))
                else:
                    # 64-битный размер
                    f_out.write(struct.pack(">I4sQ", 1, b"mdat", combined_mdat_size + 16))

                # 3. mdat видео (потоковое копирование)
                copy_stream_section(f_v, f_out, v_mdat.payload_offset, v_mdat.payload_size)

                # 4. mdat аудио (потоковое копирование)
                copy_stream_section(f_a, f_out, a_mdat.payload_offset, a_mdat.payload_size)

                # 5. moov
                f_out.write(moov_bytes)

        # Атомарная замена
        if out_path.exists():
            out_path.unlink()
        temp_out.rename(out_path)
        logger.info("Успешный in-process ремуксинг MP4: %s (размер: %.2f МБ)", out_path, out_path.stat().st_size / (1024 * 1024))
        return True

    except Exception as e:
        logger.error("Ошибка ремуксинга MP4: %s", e, exc_info=True)
        if temp_out.exists():
            try:
                temp_out.unlink()
            except Exception:
                pass
        return False


def io_wrap(b: bytes) -> BinaryIO:
    """Вспомогательный BytesIO с интерфейсом BinaryIO."""
    import io
    return io.BytesIO(b)
