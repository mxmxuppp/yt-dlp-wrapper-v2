# -*- coding: utf-8 -*-
"""
core/registry_store.py
Thread-safe Windows Registry storage (HKCU\\Software\\yt-dlp-wrapper).
Supports typed values (SZ, DWORD, JSON) and maximally compressed binary blobs (zlib level 9).
Tests can override the root key via YTDLP_WRAPPER_REG_ROOT or set_registry_root().
"""

from __future__ import annotations

import os
import sys
import json
import zlib
import base64
import threading
from typing import Any, Dict, Optional

if sys.platform == "win32":
    import winreg
else:
    winreg = None  # type: ignore

DEFAULT_REG_ROOT = r"Software\yt-dlp-wrapper"
_ENV_REG_ROOT = "YTDLP_WRAPPER_REG_ROOT"

_store_lock = threading.RLock()
_override_root: Optional[str] = None


def get_registry_root() -> str:
    """Returns active HKCU subkey root."""
    with _store_lock:
        if _override_root:
            return _override_root
    env_val = os.environ.get(_ENV_REG_ROOT, "").strip()
    return env_val if env_val else DEFAULT_REG_ROOT


def set_registry_root(subkey: Optional[str]) -> None:
    """Overrides HKCU subkey root (primarily for isolated test runs)."""
    global _override_root
    with _store_lock:
        _override_root = subkey.strip("\\") if subkey else None


def _full_path(section: str = "") -> str:
    root = get_registry_root().strip("\\")
    sec = (section or "").strip("\\")
    return f"{root}\\{sec}" if sec else root


def _delete_key_tree_win32(hkey_root: Any, subkey: str) -> None:
    if winreg is None:
        return
    try:
        with winreg.OpenKey(hkey_root, subkey, 0, winreg.KEY_ALL_ACCESS) as key:
            while True:
                try:
                    child = winreg.EnumKey(key, 0)
                    _delete_key_tree_win32(key, child)
                except OSError:
                    break
        winreg.DeleteKey(hkey_root, subkey)
    except FileNotFoundError:
        pass


class RegistryStore:
    """Thread-safe key-value storage over HKEY_CURRENT_USER."""

    def __init__(self, root_subkey: Optional[str] = None):
        self._custom_root = root_subkey.strip("\\") if root_subkey else None
        self._lock = threading.RLock()

    @property
    def root(self) -> str:
        return self._custom_root or get_registry_root()

    def _path(self, section: str = "") -> str:
        sec = (section or "").strip("\\")
        return f"{self.root}\\{sec}" if sec else self.root

    def _get_raw(self, section: str, name: str) -> tuple[bool, Any, int]:
        if winreg is None:
            return False, None, 0
        with self._lock:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self._path(section), 0, winreg.KEY_READ) as key:
                    val, reg_type = winreg.QueryValueEx(key, name)
                    return True, val, reg_type
            except FileNotFoundError:
                return False, None, 0
            except OSError:
                return False, None, 0

    def _set_raw(self, section: str, name: str, reg_type: int, value: Any) -> None:
        if winreg is None:
            raise RuntimeError("Windows Registry is only available on win32")
        with self._lock:
            with winreg.CreateKeyEx(
                winreg.HKEY_CURRENT_USER,
                self._path(section),
                0,
                winreg.KEY_SET_VALUE | winreg.KEY_CREATE_SUB_KEY,
            ) as key:
                winreg.SetValueEx(key, name, 0, reg_type, value)

    # --- Typed accessors ---

    def get_str(self, section: str, name: str, default: str = "") -> str:
        found, val, _ = self._get_raw(section, name)
        if not found or val is None:
            return default
        return str(val)

    def set_str(self, section: str, name: str, value: str) -> None:
        self._set_raw(section, name, winreg.REG_SZ, str(value))

    def get_int(self, section: str, name: str, default: int = 0) -> int:
        found, val, _ = self._get_raw(section, name)
        if not found or val is None:
            return default
        try:
            return int(val)
        except (TypeError, ValueError):
            return default

    def set_int(self, section: str, name: str, value: int) -> None:
        ival = int(value)
        if 0 <= ival <= 0xFFFFFFFF:
            self._set_raw(section, name, winreg.REG_DWORD, ival)
        else:
            self._set_raw(section, name, winreg.REG_SZ, str(ival))

    def get_bool(self, section: str, name: str, default: bool = False) -> bool:
        found, val, _ = self._get_raw(section, name)
        if not found or val is None:
            return default
        if isinstance(val, int):
            return val != 0
        return str(val).strip().lower() in ("1", "true", "yes", "on")

    def set_bool(self, section: str, name: str, value: bool) -> None:
        self._set_raw(section, name, winreg.REG_DWORD, 1 if value else 0)

    def get_json(self, section: str, name: str, default: Any = None) -> Any:
        found, val, _ = self._get_raw(section, name)
        if not found or not val:
            return default
        try:
            return json.loads(val)
        except Exception:
            return default

    def set_json(self, section: str, name: str, obj: Any) -> None:
        payload = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        self._set_raw(section, name, winreg.REG_SZ, payload)

    def get_compressed_bytes(self, section: str, name: str) -> Optional[bytes]:
        """Reads zlib-compressed payload (supports REG_BINARY raw zlib and REG_SZ base64)."""
        found, val, reg_type = self._get_raw(section, name)
        if not found or not val:
            return None
        try:
            if isinstance(val, (bytes, bytearray)):
                return zlib.decompress(bytes(val))
            if isinstance(val, str):
                raw = base64.b64decode(val.encode("ascii"))
                return zlib.decompress(raw)
        except Exception:
            return None
        return None

    def set_compressed_bytes(self, section: str, name: str, data: bytes) -> int:
        """Stores data compressed with zlib level 9 directly as REG_BINARY (no base64 overhead)."""
        if not data:
            self.delete_value(section, name)
            return 0
        compressed = zlib.compress(data, level=9)
        self._set_raw(section, name, winreg.REG_BINARY, compressed)
        return len(compressed)

    def get_compressed_text(self, section: str, name: str, default: str = "") -> str:
        raw = self.get_compressed_bytes(section, name)
        if raw is None:
            return default
        return raw.decode("utf-8", errors="replace")

    def set_compressed_text(self, section: str, name: str, text: str) -> int:
        if not text:
            self.delete_value(section, name)
            return 0
        return self.set_compressed_bytes(section, name, text.encode("utf-8"))

    def get_compressed_json(self, section: str, name: str, default: Any = None) -> Any:
        raw = self.get_compressed_bytes(section, name)
        if raw is None:
            return default
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return default

    def set_compressed_json(self, section: str, name: str, obj: Any) -> int:
        if obj is None or obj == [] or obj == {}:
            self.delete_value(section, name)
            return 0
        payload = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return self.set_compressed_bytes(section, name, payload)

    # --- Structural helpers ---

    def has_value(self, section: str, name: str) -> bool:
        found, _, _ = self._get_raw(section, name)
        return found

    def delete_value(self, section: str, name: str) -> bool:
        if winreg is None:
            return False
        with self._lock:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self._path(section), 0, winreg.KEY_SET_VALUE) as key:
                    winreg.DeleteValue(key, name)
                return True
            except FileNotFoundError:
                return False
            except OSError:
                return False

    def list_values(self, section: str) -> Dict[str, Any]:
        if winreg is None:
            return {}
        result: Dict[str, Any] = {}
        with self._lock:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self._path(section), 0, winreg.KEY_READ) as key:
                    idx = 0
                    while True:
                        try:
                            vname, vdata, _ = winreg.EnumValue(key, idx)
                            result[vname] = vdata
                            idx += 1
                        except OSError:
                            break
            except FileNotFoundError:
                pass
        return result

    def delete_section(self, section: str) -> None:
        if winreg is None or not section:
            return
        with self._lock:
            _delete_key_tree_win32(winreg.HKEY_CURRENT_USER, self._path(section))

    def delete_root_tree(self, force: bool = False) -> None:
        """Deletes the entire root tree. Refuses to delete production default unless force=True."""
        if winreg is None:
            return
        if self.root.lower() == DEFAULT_REG_ROOT.lower() and not force:
            raise ValueError("Refusing to delete production registry root without force=True")
        with self._lock:
            _delete_key_tree_win32(winreg.HKEY_CURRENT_USER, self.root)


_default_store = RegistryStore()


def get_registry_store() -> RegistryStore:
    """Returns the shared RegistryStore instance (tracks dynamic root overrides)."""
    return _default_store
