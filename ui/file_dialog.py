# -*- coding: utf-8 -*-
"""
ui/file_dialog.py
Zero-tkinter native Windows file/folder dialogs:
- Prefers modern Windows IFileOpenDialog / IFileSaveDialog via ui/_wv2host.dll.
- Falls back to pure Win32 ctypes (shell32 SHBrowseForFolderW / comdlg32 GetSaveFileNameW / GetOpenFileNameW).
Never imports tkinter, Tcl/Tk, or pywebview.
"""

from __future__ import annotations

import sys
import ctypes
from ctypes import wintypes
from pathlib import Path
from typing import Optional, Any


def _resolve_owner_hwnd(window: Optional[Any]) -> int:
    if window is None:
        return 0
    try:
        return int(getattr(window, "hwnd", 0) or 0)
    except Exception:
        return 0


def choose_directory_dialog(
    title: str = "Выберите папку для сохранения",
    initial_dir: Optional[str] = None,
    window: Optional[Any] = None,
) -> Optional[Path]:
    """Opens modern native folder picker without tkinter or pywebview."""
    if sys.platform != "win32":
        return None

    try:
        from ui.native_webview import native_pick_folder
        return native_pick_folder(
            owner_hwnd=_resolve_owner_hwnd(window),
            title=title,
            initial_dir=initial_dir,
        )
    except Exception:
        pass

    try:
        shell32 = ctypes.windll.shell32
        ole32 = ctypes.windll.ole32
        ole32.CoInitialize(None)

        class BROWSEINFOW(ctypes.Structure):
            _fields_ = [
                ("hwndOwner", wintypes.HWND),
                ("pidlRoot", ctypes.c_void_p),
                ("pszDisplayName", wintypes.LPWSTR),
                ("lpszTitle", wintypes.LPCWSTR),
                ("ulFlags", wintypes.UINT),
                ("lpfn", ctypes.c_void_p),
                ("lParam", wintypes.LPARAM),
                ("iImage", ctypes.c_int),
            ]

        shell32.SHBrowseForFolderW.argtypes = [ctypes.POINTER(BROWSEINFOW)]
        shell32.SHBrowseForFolderW.restype = ctypes.c_void_p
        shell32.SHGetPathFromIDListW.argtypes = [ctypes.c_void_p, wintypes.LPWSTR]
        shell32.SHGetPathFromIDListW.restype = wintypes.BOOL
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]

        disp_buf = ctypes.create_unicode_buffer(260)
        bi = BROWSEINFOW()
        bi.pszDisplayName = ctypes.cast(disp_buf, wintypes.LPWSTR)
        bi.lpszTitle = title
        bi.ulFlags = 0x00000040 | 0x00000001  # BIF_NEWDIALOGSTYLE | BIF_RETURNONLYFSDIRS

        pidl = shell32.SHBrowseForFolderW(ctypes.byref(bi))
        if not pidl:
            return None
        try:
            path_buf = ctypes.create_unicode_buffer(32768)
            if shell32.SHGetPathFromIDListW(pidl, path_buf):
                return Path(path_buf.value)
        finally:
            ole32.CoTaskMemFree(pidl)
    except Exception:
        return None
    return None


def save_file_dialog(
    default_filename: str = "cookies.txt",
    title: str = "Сохранить файл",
    initial_dir: Optional[str] = None,
    window: Optional[Any] = None,
) -> Optional[Path]:
    """Opens native Save File dialog without tkinter or pywebview."""
    if sys.platform != "win32":
        return None
    try:
        from ui.native_webview import native_save_file
        return native_save_file(
            owner_hwnd=_resolve_owner_hwnd(window),
            title=title,
            initial_dir=initial_dir,
            default_filename=default_filename,
        )
    except Exception:
        pass
    return _win32_file_dialog(is_save=True, title=title, default_filename=default_filename, initial_dir=initial_dir)


def open_file_dialog(
    title: str = "Выберите файл",
    initial_dir: Optional[str] = None,
    window: Optional[Any] = None,
) -> Optional[Path]:
    """Opens native Open File dialog without tkinter or pywebview."""
    if sys.platform != "win32":
        return None
    try:
        from ui.native_webview import native_open_file
        return native_open_file(
            owner_hwnd=_resolve_owner_hwnd(window),
            title=title,
            initial_dir=initial_dir,
        )
    except Exception:
        pass
    return _win32_file_dialog(is_save=False, title=title, default_filename="", initial_dir=initial_dir)


def _win32_file_dialog(
    is_save: bool,
    title: str,
    default_filename: str,
    initial_dir: Optional[str],
) -> Optional[Path]:
    try:
        comdlg32 = ctypes.windll.comdlg32

        class OPENFILENAMEW(ctypes.Structure):
            _fields_ = [
                ("lStructSize", wintypes.DWORD),
                ("hwndOwner", wintypes.HWND),
                ("hInstance", wintypes.HINSTANCE),
                ("lpstrFilter", wintypes.LPCWSTR),
                ("lpstrCustomFilter", wintypes.LPWSTR),
                ("nMaxCustFilter", wintypes.DWORD),
                ("nFilterIndex", wintypes.DWORD),
                ("lpstrFile", wintypes.LPWSTR),
                ("nMaxFile", wintypes.DWORD),
                ("lpstrFileTitle", wintypes.LPWSTR),
                ("nMaxFileTitle", wintypes.DWORD),
                ("lpstrInitialDir", wintypes.LPCWSTR),
                ("lpstrTitle", wintypes.LPCWSTR),
                ("Flags", wintypes.DWORD),
                ("nFileOffset", wintypes.WORD),
                ("nFileExtension", wintypes.WORD),
                ("lpstrDefExt", wintypes.LPCWSTR),
                ("lCustData", wintypes.LPARAM),
                ("lpfnHook", ctypes.c_void_p),
                ("lpTemplateName", wintypes.LPCWSTR),
                ("pvReserved", ctypes.c_void_p),
                ("dwReserved", wintypes.DWORD),
                ("FlagsEx", wintypes.DWORD),
            ]

        buf = ctypes.create_unicode_buffer(default_filename, 4096)
        ofn = OPENFILENAMEW()
        ofn.lStructSize = ctypes.sizeof(OPENFILENAMEW)
        ofn.lpstrFilter = "Текстовые файлы (*.txt)\0*.txt\0Все файлы (*.*)\0*.*\0\0"
        ofn.nFilterIndex = 1
        ofn.lpstrFile = ctypes.cast(buf, wintypes.LPWSTR)
        ofn.nMaxFile = 4096
        ofn.lpstrInitialDir = initial_dir or None
        ofn.lpstrTitle = title
        ofn.lpstrDefExt = "txt"
        ofn.Flags = (0x00000002 | 0x00000800) if is_save else (0x00001000 | 0x00000800)

        fn = comdlg32.GetSaveFileNameW if is_save else comdlg32.GetOpenFileNameW
        if fn(ctypes.byref(ofn)):
            return Path(buf.value)
    except Exception:
        return None
    return None
