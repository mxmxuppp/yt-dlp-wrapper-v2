# -*- coding: utf-8 -*-
"""
system/windows_integration.py
Pure-Python Windows integration (HKCU only, no admin required):
- Autostart at Windows logon: HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run -> pythonw.exe main.py --daemon
- Explorer context menu: Directory\\Background, Directory, Drive -> pythonw.exe main.py --open-dir "%V" / "%1"
- Desktop shortcut (.lnk) creation via WScript.Shell COM.
"""

from __future__ import annotations

import os
import sys
import time
import logging
import subprocess
from pathlib import Path
from typing import Optional, Tuple, Dict, Any

from core.paths import get_project_root

logger = logging.getLogger("system.windows_integration")

REG_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
REG_RUN_NAME = "yt-dlp-wrapper"

REG_SHELL_BG = r"Software\Classes\Directory\Background\shell\yt-dlp-wrapper"
REG_SHELL_DIR = r"Software\Classes\Directory\shell\yt-dlp-wrapper"
REG_SHELL_DRIVE = r"Software\Classes\Drive\shell\yt-dlp-wrapper"
REG_UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\yt-dlp-wrapper"

APP_USER_MODEL_ID = "yt_dlp_wrapper.v2.app"
MENU_TEXT = "Открыть в yt-dlp-wrapper"


def get_target_silent_executable() -> Path:
    exe = Path(sys.executable).resolve()
    pw = exe.with_name("pythonw.exe")
    return pw if pw.exists() else exe


def get_main_py_path() -> Path:
    return (get_project_root() / "main.py").resolve()


def get_icon_path() -> Optional[Path]:
    ico = get_project_root() / "ico" / "icon.ico"
    return ico.resolve() if ico.exists() else None


def get_autostart_command() -> str:
    return f'"{get_target_silent_executable()}" "{get_main_py_path()}" --daemon'


def get_context_menu_command(is_background: bool = False) -> str:
    param = "%V" if is_background else "%1"
    return f'"{get_target_silent_executable()}" "{get_main_py_path()}" --open-dir "{param}"'


def _delete_reg_key_tree(root: Any, subkey: str) -> bool:
    try:
        import winreg
        with winreg.OpenKey(root, subkey, 0, winreg.KEY_ALL_ACCESS) as key:
            while True:
                try:
                    child = winreg.EnumKey(key, 0)
                    _delete_reg_key_tree(key, child)
                except OSError:
                    break
        winreg.DeleteKey(root, subkey)
        return True
    except FileNotFoundError:
        return True
    except Exception as e:
        logger.debug("Ошибка удаления ключа %s: %s", subkey, e)
        return False


def get_autostart_status() -> Tuple[bool, Optional[str]]:
    if sys.platform != "win32":
        return False, None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_RUN_KEY, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, REG_RUN_NAME)
            return True, str(val)
    except FileNotFoundError:
        return False, None
    except Exception:
        return False, None


def is_autostart_enabled() -> bool:
    enabled, cmd = get_autostart_status()
    if not enabled or not cmd:
        return False
    return str(get_main_py_path()).lower() in cmd.lower()


def set_autostart(enable: bool) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg
        if enable:
            cmd = get_autostart_command()
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REG_RUN_KEY) as key:
                winreg.SetValueEx(key, REG_RUN_NAME, 0, winreg.REG_SZ, cmd)
            logger.info("Автозагрузка включена: %s", cmd)
            return True
        else:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_RUN_KEY, 0, winreg.KEY_ALL_ACCESS) as key:
                    winreg.DeleteValue(key, REG_RUN_NAME)
            except FileNotFoundError:
                pass
            logger.info("Автозагрузка отключена.")
            return True
    except Exception as e:
        logger.error("Ошибка изменения автозагрузки: %s", e)
        return False


def get_context_menu_status() -> Tuple[bool, Optional[str]]:
    if sys.platform != "win32":
        return False, None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, f"{REG_SHELL_BG}\\command", 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, "")
            return True, str(val)
    except FileNotFoundError:
        return False, None
    except Exception:
        return False, None


def is_context_menu_enabled() -> bool:
    enabled, cmd = get_context_menu_status()
    if not enabled or not cmd:
        return False
    return str(get_main_py_path()).lower() in cmd.lower()


def set_context_menu(enable: bool) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg
        if enable:
            cmd_bg = get_context_menu_command(is_background=True)
            cmd_dir = get_context_menu_command(is_background=False)
            ico = get_icon_path()
            icon_str = str(ico) if ico else ""
            for reg_path, cmd in (
                (REG_SHELL_BG, cmd_bg),
                (REG_SHELL_DIR, cmd_dir),
                (REG_SHELL_DRIVE, cmd_dir),
            ):
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, reg_path) as key:
                    winreg.SetValueEx(key, "", 0, winreg.REG_SZ, MENU_TEXT)
                    if icon_str:
                        winreg.SetValueEx(key, "Icon", 0, winreg.REG_SZ, icon_str)
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, f"{reg_path}\\command") as key:
                    winreg.SetValueEx(key, "", 0, winreg.REG_SZ, cmd)
            logger.info("Контекстное меню Проводника зарегистрировано.")
            return True
        else:
            _delete_reg_key_tree(winreg.HKEY_CURRENT_USER, REG_SHELL_BG)
            _delete_reg_key_tree(winreg.HKEY_CURRENT_USER, REG_SHELL_DIR)
            _delete_reg_key_tree(winreg.HKEY_CURRENT_USER, REG_SHELL_DRIVE)
            logger.info("Контекстное меню Проводника удалено.")
            return True
    except Exception as e:
        logger.error("Ошибка изменения контекстного меню: %s", e)
        return False


def _create_lnk_shortcut(shortcut_file: Path, description: str = "yt-dlp-wrapper") -> bool:
    if sys.platform != "win32":
        return False
    shortcut_file.parent.mkdir(parents=True, exist_ok=True)
    silent_py = get_target_silent_executable()
    main_py = get_main_py_path()
    ico = get_icon_path()
    work_dir = get_project_root().resolve()
    temp_lnk = shortcut_file.parent / f"ytdlp_tmp_{os.getpid()}_{time.time_ns()}.lnk"

    try:
        import win32com.client
        shell = win32com.client.Dispatch("WScript.Shell")
        sc = shell.CreateShortcut(str(temp_lnk.resolve()))
        sc.TargetPath = str(silent_py)
        sc.Arguments = f'"{main_py}"'
        sc.WorkingDirectory = str(work_dir)
        if ico:
            sc.IconLocation = f"{ico},0"
        sc.Description = description
        sc.Save()
        if temp_lnk.exists():
            os.replace(temp_lnk, shortcut_file)
            return True
    except Exception as e:
        logger.debug("win32com shortcut fallback: %s", e)
        temp_lnk.unlink(missing_ok=True)

    try:
        ico_line = f"$s.IconLocation = '{ico},0'; " if ico else ""
        ps = (
            f"$w = New-Object -ComObject WScript.Shell; $s = $w.CreateShortcut('{temp_lnk.resolve()}'); "
            f"$s.TargetPath = '{silent_py}'; $s.Arguments = '\"{main_py}\"'; "
            f"$s.WorkingDirectory = '{work_dir}'; $s.Description = '{description}'; {ico_line}$s.Save()"
        )
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            creationflags=0x08000000,
            timeout=10.0,
        )
        if temp_lnk.exists():
            os.replace(temp_lnk, shortcut_file)
            return True
    except Exception as e:
        logger.error("Ошибка создания ярлыка %s: %s", shortcut_file, e)
        temp_lnk.unlink(missing_ok=True)
    return False


def create_desktop_shortcut(shortcut_name: str = "yt-dlp-wrapper.lnk") -> bool:
    if sys.platform != "win32":
        return False
    desktop = Path.home() / "Desktop"
    if not desktop.exists():
        desktop = Path.home() / "Рабочий стол"
        if not desktop.exists():
            return False
    return _create_lnk_shortcut(desktop / shortcut_name)


def remove_desktop_shortcut(shortcut_name: str = "yt-dlp-wrapper.lnk") -> int:
    """Removes Desktop shortcut from Desktop / Рабочий стол if present. Returns count removed."""
    removed = 0
    for folder_name in ("Desktop", "Рабочий стол"):
        cand = Path.home() / folder_name / shortcut_name
        try:
            if cand.is_file():
                cand.unlink()
                removed += 1
        except Exception as e:
            logger.debug("Не удалось удалить ярлык %s: %s", cand, e)
    return removed


def get_start_menu_programs_dir() -> Path:
    """Returns current user's shell:programs directory (%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs)."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    return Path.home() / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs"


def get_start_menu_shortcut_path(shortcut_name: str = "yt-dlp-wrapper.lnk") -> Path:
    return get_start_menu_programs_dir() / shortcut_name


def is_start_menu_shortcut_enabled(shortcut_name: str = "yt-dlp-wrapper.lnk") -> bool:
    if sys.platform != "win32":
        return False
    lnk = get_start_menu_shortcut_path(shortcut_name)
    if not lnk.is_file():
        return False
    try:
        import win32com.client
        shell = win32com.client.Dispatch("WScript.Shell")
        sc = shell.CreateShortcut(str(lnk.resolve()))
        args = str(sc.Arguments or "").lower()
        return str(get_main_py_path()).lower() in args
    except Exception:
        return True


def set_start_menu_shortcut(enable: bool, shortcut_name: str = "yt-dlp-wrapper.lnk") -> bool:
    """
    Registers or unregisters the app in shell:programs (Start Menu -> Programs)
    and HKCU Uninstall registry so Windows Search and Listary discover yt-dlp-wrapper.
    """
    if sys.platform != "win32":
        return False
    lnk = get_start_menu_shortcut_path(shortcut_name)
    try:
        import winreg
        if enable:
            if not _create_lnk_shortcut(lnk, description="yt-dlp-wrapper (YouTube & YouTube Music)"):
                return False
            ico = get_icon_path()
            proj_dir = str(get_project_root().resolve())
            uninstall_cmd = f'"{get_target_silent_executable()}" "{get_main_py_path()}" --uninstall-all'
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REG_UNINSTALL_KEY) as key:
                winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, "yt-dlp-wrapper")
                winreg.SetValueEx(key, "DisplayVersion", 0, winreg.REG_SZ, "2.0")
                winreg.SetValueEx(key, "Publisher", 0, winreg.REG_SZ, "yt-dlp-wrapper")
                winreg.SetValueEx(key, "InstallLocation", 0, winreg.REG_SZ, proj_dir)
                if ico:
                    winreg.SetValueEx(key, "DisplayIcon", 0, winreg.REG_SZ, str(ico))
                winreg.SetValueEx(key, "UninstallString", 0, winreg.REG_SZ, uninstall_cmd)
                winreg.SetValueEx(key, "NoModify", 0, winreg.REG_DWORD, 1)
                winreg.SetValueEx(key, "NoRepair", 0, winreg.REG_DWORD, 1)
            logger.info("Ярлык shell:programs и регистрация программы созданы: %s", lnk)
            return True
        else:
            lnk.unlink(missing_ok=True)
            _delete_reg_key_tree(winreg.HKEY_CURRENT_USER, REG_UNINSTALL_KEY)
            logger.info("Ярлык shell:programs и регистрация программы удалены.")
            return True
    except Exception as e:
        logger.error("Ошибка регистрации в shell:programs: %s", e)
        return False


def cleanup_local_appdata(appdata_dir: Optional[Path] = None) -> Dict[str, int]:
    """Removes ephemeral files & folders inside %LOCALAPPDATA%\\yt-dlp-wrapper (ignores locked files)."""
    import shutil
    from core.paths import get_local_appdata_dir

    target = Path(appdata_dir) if appdata_dir is not None else get_local_appdata_dir()
    removed_items = 0
    skipped_items = 0
    if not target.exists() or not target.is_dir():
        return {"removed": 0, "skipped": 0}

    for child in list(target.iterdir()):
        try:
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=False)
                removed_items += 1
            else:
                child.unlink()
                removed_items += 1
        except Exception:
            if child.is_dir() and not child.is_symlink():
                # Best-effort inner cleanup when a single file (e.g. daemon.log) is held open
                for sub in list(child.rglob("*"))[::-1]:
                    try:
                        if sub.is_dir():
                            sub.rmdir()
                        else:
                            sub.unlink()
                        removed_items += 1
                    except Exception:
                        skipped_items += 1
            else:
                skipped_items += 1

    try:
        if target.exists() and not any(target.iterdir()):
            target.rmdir()
    except Exception:
        pass
    return {"removed": removed_items, "skipped": skipped_items}


def full_reset_and_cleanup(
    store: Optional[Any] = None,
    *,
    remove_windows_integration: bool = True,
    restore_browser_shortcuts: bool = True,
    cleanup_appdata: bool = True,
    appdata_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Full reset of all yt-dlp-wrapper settings, registry data, Windows integrations,
    CookHook browser shortcut patches, and %LOCALAPPDATA%\\yt-dlp-wrapper runtime tails.
    """
    from core.registry_store import get_registry_store

    reg = store or get_registry_store()
    restored_shortcuts = 0
    if restore_browser_shortcuts:
        try:
            from auth import cookhook
            items = cookhook.scan_shortcuts(include_registry=True)
            res = cookhook.patch_many_shortcuts(items, do_patch=False, store=reg)
            restored_shortcuts = int(res.get("affected", 0))
            cookhook.revert_all_cdp_junctions(store=reg, allow_close_browser=False)
        except Exception as e:
            logger.debug("Ошибка восстановления ярлыков браузеров при сбросе: %s", e)

    autostart_ok = True
    context_menu_ok = True
    start_menu_ok = True
    desktop_removed = 0
    if remove_windows_integration:
        autostart_ok = set_autostart(False)
        context_menu_ok = set_context_menu(False)
        start_menu_ok = set_start_menu_shortcut(False)
        desktop_removed = remove_desktop_shortcut()

    reg.delete_root_tree(force=True)

    appdata_stats = {"removed": 0, "skipped": 0}
    if cleanup_appdata:
        appdata_stats = cleanup_local_appdata(appdata_dir=appdata_dir)

    return {
        "success": True,
        "restored_shortcuts": restored_shortcuts,
        "autostart_removed": autostart_ok,
        "context_menu_removed": context_menu_ok,
        "start_menu_removed": start_menu_ok,
        "desktop_shortcuts_removed": desktop_removed,
        "appdata_removed": appdata_stats["removed"],
        "appdata_skipped": appdata_stats["skipped"],
    }


def get_integration_info() -> Dict[str, Any]:
    auto_raw, auto_cmd = get_autostart_status()
    ctx_raw, ctx_cmd = get_context_menu_status()
    return {
        "mode_label": f"Python {sys.version_info.major}.{sys.version_info.minor} (pythonw.exe)",
        "main_py": str(get_main_py_path()),
        "silent_executable": str(get_target_silent_executable()),
        "autostart_enabled": is_autostart_enabled(),
        "autostart_raw_enabled": auto_raw,
        "autostart_command": auto_cmd,
        "context_menu_enabled": is_context_menu_enabled(),
        "context_menu_raw_enabled": ctx_raw,
        "context_menu_command": ctx_cmd,
        "start_menu_enabled": is_start_menu_shortcut_enabled(),
        "start_menu_path": str(get_start_menu_shortcut_path()),
    }
