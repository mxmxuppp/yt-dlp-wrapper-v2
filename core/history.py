# -*- coding: utf-8 -*-
"""
core/history.py
Download history stored in Windows Registry (HKCU\\Software\\yt-dlp-wrapper\\History\\Entries)
as zlib-compressed binary JSON. Zero files on disk.
"""

from __future__ import annotations

import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.registry_store import RegistryStore, get_registry_store

HISTORY_SECTION = "History"
HISTORY_VALUE_NAME = "Entries"
MAX_HISTORY_ENTRIES = 100

_HISTORY_LOCK = threading.RLock()


def _load_raw_entries(store: Optional[RegistryStore] = None) -> List[Dict[str, Any]]:
    reg = store or get_registry_store()
    data = reg.get_compressed_json(HISTORY_SECTION, HISTORY_VALUE_NAME, default=[])
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


def _save_raw_entries(entries: List[Dict[str, Any]], store: Optional[RegistryStore] = None) -> None:
    reg = store or get_registry_store()
    trimmed = entries[:MAX_HISTORY_ENTRIES]
    reg.set_compressed_json(HISTORY_SECTION, HISTORY_VALUE_NAME, trimmed)


def add_history_entry(
    *,
    title: str,
    author: str = "",
    url: str = "",
    filepath: str = "",
    platform: str = "yt",
    kind: str = "video",
    format_label: str = "",
    size_bytes: int = 0,
    store: Optional[RegistryStore] = None,
) -> Dict[str, Any]:
    """Prepends a completed download entry to registry history."""
    entry: Dict[str, Any] = {
        "id": uuid.uuid4().hex[:10],
        "ts": int(time.time()),
        "title": (title or Path(filepath).stem or "Без названия").strip(),
        "author": (author or "").strip(),
        "url": (url or "").strip(),
        "filepath": str(filepath or ""),
        "platform": "ytm" if str(platform).lower() in ("ytm", "youtube_music") else "yt",
        "kind": kind if kind in ("video", "audio", "thumb") else "video",
        "format_label": (format_label or "").strip(),
        "size_bytes": max(0, int(size_bytes or 0)),
    }
    with _HISTORY_LOCK:
        entries = _load_raw_entries(store=store)
        entries.insert(0, entry)
        _save_raw_entries(entries, store=store)
    return entry


def load_history(
    check_exists: bool = True,
    store: Optional[RegistryStore] = None,
) -> List[Dict[str, Any]]:
    """Loads history entries (newest first) with optional live disk-existence check."""
    with _HISTORY_LOCK:
        entries = _load_raw_entries(store=store)

    result: List[Dict[str, Any]] = []
    for item in entries:
        row = dict(item)
        fp = str(row.get("filepath") or "")
        if check_exists:
            try:
                p = Path(fp) if fp else None
                row["exists"] = bool(p and p.exists())
                row["parent_exists"] = bool(p and p.parent.is_dir())
            except Exception:
                row["exists"] = False
                row["parent_exists"] = False
        result.append(row)
    return result


def delete_history_entry(entry_id: str, store: Optional[RegistryStore] = None) -> bool:
    """Removes a single history entry by id."""
    if not entry_id:
        return False
    with _HISTORY_LOCK:
        entries = _load_raw_entries(store=store)
        filtered = [e for e in entries if str(e.get("id") or "") != str(entry_id)]
        if len(filtered) == len(entries):
            return False
        _save_raw_entries(filtered, store=store)
        return True


def clear_history(store: Optional[RegistryStore] = None) -> None:
    """Deletes all history entries from registry."""
    with _HISTORY_LOCK:
        reg = store or get_registry_store()
        reg.delete_value(HISTORY_SECTION, HISTORY_VALUE_NAME)
