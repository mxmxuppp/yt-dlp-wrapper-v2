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
import shutil
import stat
import sys
import time
import uuid
import logging
import subprocess
from pathlib import Path
from typing import Optional, Tuple, Dict, Any

from core.paths import get_project_root, get_local_install_dir, get_app_tmp_dir
from core.version import APP_VERSION

logger = logging.getLogger("system.windows_integration")

REG_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
REG_RUN_NAME = "yt-dlp-wrapper"

REG_SHELL_BG = r"Software\Classes\Directory\Background\shell\yt-dlp-wrapper"
REG_SHELL_DIR = r"Software\Classes\Directory\shell\yt-dlp-wrapper"
REG_SHELL_DRIVE = r"Software\Classes\Drive\shell\yt-dlp-wrapper"
REG_UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\yt-dlp-wrapper"

APP_USER_MODEL_ID = "yt_dlp_wrapper.v2.app"
MENU_TEXT = "Открыть в yt-dlp-wrapper"


def get_target_silent_executable(app_root: Optional[Path] = None) -> Path:
    base = Path(app_root).resolve() if app_root is not None else get_project_root().resolve()
    for cand in (base / "runtime" / "pythonw.exe", base / "runtime" / "python.exe"):
        if cand.is_file():
            return cand
    exe = Path(sys.executable).resolve()
    pw = exe.with_name("pythonw.exe")
    return pw if pw.exists() else exe


def get_main_py_path(app_root: Optional[Path] = None) -> Path:
    base = Path(app_root).resolve() if app_root is not None else get_project_root()
    return (base / "main.py").resolve()


def get_icon_path(app_root: Optional[Path] = None) -> Optional[Path]:
    base = Path(app_root).resolve() if app_root is not None else get_project_root()
    ico = base / "ico" / "icon.ico"
    return ico.resolve() if ico.exists() else None


def get_autostart_command(app_root: Optional[Path] = None) -> str:
    return f'"{get_target_silent_executable(app_root)}" "{get_main_py_path(app_root)}" --daemon'


def get_context_menu_command(is_background: bool = False, app_root: Optional[Path] = None) -> str:
    param = "%V" if is_background else "%1"
    return f'"{get_target_silent_executable(app_root)}" "{get_main_py_path(app_root)}" --open-dir "{param}"'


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


def set_autostart(enable: bool, app_root: Optional[Path] = None) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg
        if enable:
            cmd = get_autostart_command(app_root=app_root)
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


def set_context_menu(enable: bool, app_root: Optional[Path] = None) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg
        if enable:
            cmd_bg = get_context_menu_command(is_background=True, app_root=app_root)
            cmd_dir = get_context_menu_command(is_background=False, app_root=app_root)
            ico = get_icon_path(app_root=app_root)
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


def _create_lnk_shortcut(
    shortcut_file: Path,
    description: str = "yt-dlp-wrapper",
    app_root: Optional[Path] = None,
) -> bool:
    if sys.platform != "win32":
        return False
    shortcut_file.parent.mkdir(parents=True, exist_ok=True)
    silent_py = get_target_silent_executable(app_root=app_root)
    main_py = get_main_py_path(app_root=app_root)
    ico = get_icon_path(app_root=app_root)
    work_dir = (Path(app_root).resolve() if app_root is not None else get_project_root().resolve())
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


def create_desktop_shortcut(shortcut_name: str = "yt-dlp-wrapper.lnk", app_root: Optional[Path] = None) -> bool:
    if sys.platform != "win32":
        return False
    desktop = Path.home() / "Desktop"
    if not desktop.exists():
        desktop = Path.home() / "Рабочий стол"
        if not desktop.exists():
            return False
    return _create_lnk_shortcut(desktop / shortcut_name, app_root=app_root)


def has_desktop_shortcut(shortcut_name: str = "yt-dlp-wrapper.lnk") -> bool:
    for folder_name in ("Desktop", "Рабочий стол"):
        if (Path.home() / folder_name / shortcut_name).is_file():
            return True
    return False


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


def set_start_menu_shortcut(
    enable: bool,
    shortcut_name: str = "yt-dlp-wrapper.lnk",
    app_root: Optional[Path] = None,
) -> bool:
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
            if not _create_lnk_shortcut(
                lnk,
                description="yt-dlp-wrapper (YouTube & YouTube Music)",
                app_root=app_root,
            ):
                return False
            ico = get_icon_path(app_root=app_root)
            proj_dir = str((Path(app_root).resolve() if app_root is not None else get_project_root().resolve()))
            uninstall_cmd = f'"{get_target_silent_executable(app_root=app_root)}" "{get_main_py_path(app_root=app_root)}" --uninstall-all'
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REG_UNINSTALL_KEY) as key:
                winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, "yt-dlp-wrapper")
                winreg.SetValueEx(key, "DisplayVersion", 0, winreg.REG_SZ, APP_VERSION)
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


_INSTALL_EXCLUDE_TOP = {
    ".git",
    ".gitignore",
    ".pytest_cache",
    "__pycache__",
    "dist",
    "build",
    "tests",
    "launcher",
    "telemetry_worker",
    ".telemetry.env",
    "build_portable.py",
    "pytest.ini",
    "conftest.py",
    "config.json",
    "coo.json",
    "proxy.json",
    "proxy.txt",
    "working_proxies.json",
    "shortcuts_backup.json",
    "pechenki",
}

_INSTALL_EXCLUDE_NAMES = {"__pycache__", ".pytest_cache", ".DS_Store", "Thumbs.db"}

_DOTNET_REMOTE_SOURCES_CONFIG = (
    '<?xml version="1.0" encoding="utf-8"?>\n'
    "<configuration>\n"
    "  <runtime>\n"
    '    <loadFromRemoteSources enabled="true"/>\n'
    "  </runtime>\n"
    "</configuration>\n"
)


def _install_ignore_copy(_dir: str, names: list[str]) -> set[str]:
    return {
        n for n in names
        if n in _INSTALL_EXCLUDE_NAMES or n.endswith((".pyc", ".pyo"))
    }


def _handle_rm_readonly(func: Any, path: str, _exc: Any) -> None:
    os.chmod(path, stat.S_IWRITE)
    func(path)


def is_installed_in_local_appdata(install_dir: Optional[Path] = None) -> bool:
    target = Path(install_dir) if install_dir is not None else get_local_install_dir()
    return (target / "main.py").is_file()


def is_running_from_local_appdata(install_dir: Optional[Path] = None) -> bool:
    target = (Path(install_dir) if install_dir is not None else get_local_install_dir()).resolve()
    current = get_project_root().resolve()
    if sys.platform == "win32":
        return str(current).lower() == str(target).lower()
    return current == target


def install_to_local_appdata(
    source_dir: Optional[Path] = None,
    install_dir: Optional[Path] = None,
    update_integrations: bool = True,
) -> Dict[str, Any]:
    """
    Installs yt-dlp-wrapper into %LOCALAPPDATA%\\yt-dlp-wrapper\\app (including embedded runtime/
    and yt-dlp-wrapper.exe when present), ensures .NET loadFromRemoteSources configs exist,
    and updates Windows shortcuts/registry entries to point at the installed location.
    """
    src = (Path(source_dir) if source_dir is not None else get_project_root()).resolve()
    dst = (Path(install_dir) if install_dir is not None else get_local_install_dir()).resolve()

    same_dir = (str(src).lower() == str(dst).lower()) if sys.platform == "win32" else (src == dst)
    if same_dir:
        return {
            "success": True,
            "already_installed": True,
            "install_dir": str(dst),
            "main_py": str(get_main_py_path(app_root=dst)),
            "executable": str(get_target_silent_executable(app_root=dst)),
            "has_runtime": (dst / "runtime" / "pythonw.exe").is_file(),
            "message": "Программа уже запущена из LocalAppData",
        }

    if not (src / "main.py").is_file():
        raise RuntimeError(f"В исходной папке не найден main.py: {src}")

    dst.parent.mkdir(parents=True, exist_ok=True)
    run_id = uuid.uuid4().hex[:8]
    stage = dst.parent / f"_install_stage_{run_id}"
    old_backup = dst.parent / f"_install_old_{run_id}"

    try:
        stage.mkdir(parents=True, exist_ok=True)
        for item in src.iterdir():
            if item.name in _INSTALL_EXCLUDE_TOP:
                continue
            target_item = stage / item.name
            if item.is_dir():
                shutil.copytree(item, target_item, ignore=_install_ignore_copy)
            elif item.is_file():
                shutil.copy2(item, target_item)

        # If installing from a dev checkout without root runtime/, reuse built dist runtime/ if available
        dist_stage = src / "dist" / "yt-dlp-wrapper-v2"
        if not (stage / "runtime" / "pythonw.exe").is_file():
            dist_runtime = dist_stage / "runtime"
            if (dist_runtime / "pythonw.exe").is_file():
                shutil.copytree(dist_runtime, stage / "runtime", ignore=_install_ignore_copy)

        if not (stage / "yt-dlp-wrapper.exe").is_file():
            dist_launcher = dist_stage / "yt-dlp-wrapper.exe"
            if dist_launcher.is_file():
                shutil.copy2(dist_launcher, stage / "yt-dlp-wrapper.exe")

        if not (stage / "core" / "_rt.dll").is_file():
            dist_rt_dll = dist_stage / "core" / "_rt.dll"
            if dist_rt_dll.is_file():
                (stage / "core").mkdir(parents=True, exist_ok=True)
                shutil.copy2(dist_rt_dll, stage / "core" / "_rt.dll")

        # Never leave legacy .vbs launcher behind
        (stage / "yt-dlp-wrapper.vbs").unlink(missing_ok=True)

        has_runtime = (stage / "runtime" / "pythonw.exe").is_file()
        if has_runtime:
            for exe_name in ("pythonw.exe", "python.exe"):
                cfg_path = stage / "runtime" / f"{exe_name}.config"
                if not cfg_path.is_file():
                    cfg_path.write_text(_DOTNET_REMOTE_SOURCES_CONFIG, encoding="utf-8")

        if dst.exists():
            try:
                dst.rename(old_backup)
                stage.rename(dst)
                shutil.rmtree(old_backup, onexc=_handle_rm_readonly)
            except Exception as swap_err:
                if old_backup.exists() and not dst.exists():
                    try:
                        old_backup.rename(dst)
                    except Exception:
                        pass
                raise RuntimeError(
                    f"Не удалось заменить существующую установку в {dst} (возможно, запущена старая копия): {swap_err}"
                ) from swap_err
        else:
            stage.rename(dst)
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise

    integrations_updated: Dict[str, bool] = {}
    if update_integrations and sys.platform == "win32":
        integrations_updated["start_menu"] = set_start_menu_shortcut(True, app_root=dst)
        auto_raw, _ = get_autostart_status()
        if auto_raw:
            integrations_updated["autostart"] = set_autostart(True, app_root=dst)
        ctx_raw, _ = get_context_menu_status()
        if ctx_raw:
            integrations_updated["context_menu"] = set_context_menu(True, app_root=dst)
        if has_desktop_shortcut():
            integrations_updated["desktop_shortcut"] = create_desktop_shortcut(app_root=dst)

    logger.info("Программа установлена в LocalAppData: %s", dst)
    return {
        "success": True,
        "already_installed": False,
        "install_dir": str(dst),
        "main_py": str(get_main_py_path(app_root=dst)),
        "executable": str(get_target_silent_executable(app_root=dst)),
        "has_runtime": (dst / "runtime" / "pythonw.exe").is_file(),
        "integrations_updated": integrations_updated,
        "message": f"Установлено в {dst}",
    }


def spawn_launch_installed_app(
    install_dir: Path,
    wait_pid: Optional[int] = None,
    open_settings: bool = True,
) -> Path:
    """
    Launches a tiny detached PowerShell handoff script that waits for the current process
    to exit, then starts the installed copy in %LOCALAPPDATA%\\yt-dlp-wrapper\\app.
    """
    dst = Path(install_dir).resolve()
    pyw = get_target_silent_executable(app_root=dst)
    main_py = get_main_py_path(app_root=dst)
    tmp_dir = get_app_tmp_dir()
    script_path = tmp_dir / f"launch_installed_{uuid.uuid4().hex[:8]}.ps1"

    def _psq(s: str) -> str:
        return "'" + str(s).replace("'", "''") + "'"

    ui_args = '@("`"$MainPy`"", "--settings")' if open_settings else '@("`"$MainPy`"")'
    lines = [
        "$ErrorActionPreference = 'SilentlyContinue'",
        f"$WaitPid = {int(wait_pid if wait_pid is not None else os.getpid())}",
        f"$PyExe   = {_psq(str(pyw))}",
        f"$MainPy  = {_psq(str(main_py))}",
        f"$WorkDir = {_psq(str(dst))}",
        "$deadline = (Get-Date).AddSeconds(10)",
        "while ((Get-Date) -lt $deadline) {",
        "    if (-not (Get-Process -Id $WaitPid -ErrorAction SilentlyContinue)) { break }",
        "    Start-Sleep -Milliseconds 200",
        "}",
        "Start-Sleep -Milliseconds 350",
        'Start-Process -FilePath $PyExe -ArgumentList @("`"$MainPy`"", "--daemon") -WorkingDirectory $WorkDir -WindowStyle Hidden',
        "Start-Sleep -Milliseconds 700",
        f"Start-Process -FilePath $PyExe -ArgumentList {ui_args} -WorkingDirectory $WorkDir -WindowStyle Hidden",
        "Start-Sleep -Seconds 1",
        "Remove-Item -LiteralPath $MyInvocation.MyCommand.Path -Force -ErrorAction SilentlyContinue",
        "",
    ]
    script_path.write_text("\r\n".join(lines), encoding="utf-8-sig")

    if sys.platform == "win32":
        creationflags = 0x08000000 | 0x00000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        subprocess.Popen(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-WindowStyle",
                "Hidden",
                "-File",
                str(script_path),
            ],
            cwd=str(tmp_dir),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
            close_fds=True,
        )
    return script_path


def refresh_existing_integrations(app_root: Optional[Path] = None) -> Dict[str, bool]:
    """
    Re-points any currently enabled Windows integrations (Start Menu, Autostart, Context Menu,
    Desktop shortcut) to app_root (or current project root) using its embedded runtime\\pythonw.exe.
    """
    updated: Dict[str, bool] = {}
    if sys.platform != "win32":
        return updated
    target_root = Path(app_root).resolve() if app_root is not None else get_project_root().resolve()

    if get_start_menu_shortcut_path().is_file():
        updated["start_menu"] = set_start_menu_shortcut(True, app_root=target_root)
    auto_raw, _ = get_autostart_status()
    if auto_raw:
        updated["autostart"] = set_autostart(True, app_root=target_root)
    ctx_raw, _ = get_context_menu_status()
    if ctx_raw:
        updated["context_menu"] = set_context_menu(True, app_root=target_root)
    if has_desktop_shortcut():
        updated["desktop_shortcut"] = create_desktop_shortcut(app_root=target_root)
    return updated


def cleanup_local_appdata(
    appdata_dir: Optional[Path] = None,
    preserve_installed_app: bool = True,
) -> Dict[str, int]:
    """Removes ephemeral files & folders inside %LOCALAPPDATA%\\yt-dlp-wrapper (ignores locked files)."""
    from core.paths import get_local_appdata_dir

    target = Path(appdata_dir) if appdata_dir is not None else get_local_appdata_dir()
    removed_items = 0
    skipped_items = 0
    if not target.exists() or not target.is_dir():
        return {"removed": 0, "skipped": 0}

    for child in list(target.iterdir()):
        if preserve_installed_app and child.is_dir() and child.name.lower() == "app" and (child / "main.py").is_file():
            skipped_items += 1
            continue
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
            res = cookhook.cleanup_legacy_cdp_artifacts(store=reg)
            restored_shortcuts = int(res.get("reverted_shortcuts", 0)) + int(res.get("reverted_junctions", 0))
            cookhook.logout_youtube_session(store=reg)
        except Exception as e:
            logger.debug("Ошибка очистки хвостов CookHook при сбросе: %s", e)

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
    install_dir = get_local_install_dir()
    silent_exe = get_target_silent_executable()
    proj_root = get_project_root().resolve()
    uses_embedded = (proj_root / "runtime") in silent_exe.parents
    mode_lbl = (
        f"Embedded Runtime {sys.version_info.major}.{sys.version_info.minor} (runtime\\pythonw.exe)"
        if uses_embedded
        else f"Python {sys.version_info.major}.{sys.version_info.minor} (pythonw.exe)"
    )
    return {
        "mode_label": mode_lbl,
        "main_py": str(get_main_py_path()),
        "silent_executable": str(silent_exe),
        "autostart_enabled": is_autostart_enabled(),
        "autostart_raw_enabled": auto_raw,
        "autostart_command": auto_cmd,
        "context_menu_enabled": is_context_menu_enabled(),
        "context_menu_raw_enabled": ctx_raw,
        "context_menu_command": ctx_cmd,
        "start_menu_enabled": is_start_menu_shortcut_enabled(),
        "start_menu_path": str(get_start_menu_shortcut_path()),
        "local_install_dir": str(install_dir),
        "installed_in_local_appdata": is_installed_in_local_appdata(install_dir),
        "running_from_local_appdata": is_running_from_local_appdata(install_dir),
    }
