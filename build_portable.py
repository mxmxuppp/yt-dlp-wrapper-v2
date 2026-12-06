# -*- coding: utf-8 -*-
"""
build_portable.py
Builds a zero-install portable Windows (64-bit) zip bundle of yt-dlp-wrapper v2
with embedded Python 3.14 runtime and all required dependencies:
  dist/yt-dlp-wrapper-v2-portable.zip
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

from core.version import APP_VERSION, CHECKSUM_ASSET_NAME, GITHUB_OWNER, GITHUB_REPO, PORTABLE_ASSET_NAME

PROJECT_ROOT = Path(__file__).resolve().parent
DIST_DIR = PROJECT_ROOT / "dist"
STAGE_DIR = DIST_DIR / "yt-dlp-wrapper-v2"
ZIP_PATH = DIST_DIR / PORTABLE_ASSET_NAME
SHA256_PATH = DIST_DIR / CHECKSUM_ASSET_NAME
CACHE_DIR = DIST_DIR / "_cache"

PY_VER = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
EMBED_ZIP_NAME = f"python-{PY_VER}-embed-amd64.zip"
EMBED_URL = f"https://www.python.org/ftp/python/{PY_VER}/{EMBED_ZIP_NAME}"

PIP_PACKAGES = [
    "pywebview",
    "requests[socks]",
    "pillow",
    "mutagen",
    "websocket-client",
    "pywin32",
]

EXCLUDE_TOP = {
    ".git",
    ".gitignore",
    ".pytest_cache",
    "__pycache__",
    "dist",
    "tests",
    "build_portable.py",
    "pytest.ini",
    "config.json",
    "coo.json",
    "proxy.json",
    "proxy.txt",
    "working_proxies.json",
    "shortcuts_backup.json",
    "pechenki",
}

EXCLUDE_NAMES = {"__pycache__", ".pytest_cache", ".DS_Store", "Thumbs.db"}


def _ignore_copy(_dir: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    for n in names:
        if n in EXCLUDE_NAMES or n.endswith((".pyc", ".pyo")):
            ignored.add(n)
    return ignored


def download_embed_python() -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cached = CACHE_DIR / EMBED_ZIP_NAME
    if cached.is_file() and cached.stat().st_size > 1_000_000:
        print(f"[1/5] Using cached {cached.name}")
        return cached
    print(f"[1/5] Downloading {EMBED_URL} ...")
    tmp = cached.with_suffix(".part")
    urllib.request.urlretrieve(EMBED_URL, tmp)
    tmp.replace(cached)
    print(f"      Saved {cached.stat().st_size / 1024 / 1024:.2f} MB")
    return cached


def _handle_remove_readonly(func, path, _exc) -> None:
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except Exception:
        raise


def prepare_stage() -> None:
    if STAGE_DIR.exists():
        shutil.rmtree(STAGE_DIR, onexc=_handle_remove_readonly)
    STAGE_DIR.mkdir(parents=True, exist_ok=True)


def install_runtime(embed_zip: Path) -> Path:
    runtime_dir = STAGE_DIR / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)

    print("[2/5] Extracting embedded Python 3.14 runtime ...")
    with zipfile.ZipFile(embed_zip, "r") as zf:
        zf.extractall(runtime_dir)

    site_packages = runtime_dir / "Lib" / "site-packages"
    site_packages.mkdir(parents=True, exist_ok=True)

    print("[3/5] Installing Python dependencies into runtime/Lib/site-packages ...")
    cmd = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--upgrade",
        "--no-warn-script-location",
        "--target",
        str(site_packages),
        *PIP_PACKAGES,
    ]
    res = subprocess.run(cmd, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"pip install failed with exit code {res.returncode}")

    # Copy pywin32 DLLs next to python314.dll so win32com works without System32 registration
    pywin32_sys32 = site_packages / "pywin32_system32"
    if pywin32_sys32.is_dir():
        for dll in pywin32_sys32.glob("*.dll"):
            shutil.copy2(dll, runtime_dir / dll.name)

    # Strip pip metadata/tests/pyc bloat from site-packages to keep zip slim
    for junk in list(site_packages.rglob("__pycache__")):
        shutil.rmtree(junk, ignore_errors=True)
    for dist_info in list(site_packages.glob("*.dist-info")):
        for extra in ("RECORD", "INSTALLER", "REQUESTED", "direct_url.json"):
            p = dist_info / extra
            if p.is_file():
                p.unlink(missing_ok=True)

    # Configure python314._pth so runtime finds site-packages, pywin32, and parent project root
    pth_files = list(runtime_dir.glob("python3*._pth"))
    if not pth_files:
        raise RuntimeError("No python3*._pth file found in embedded runtime")
    pth_file = pth_files[0]
    py_zip_name = f"python{sys.version_info.major}{sys.version_info.minor}.zip"
    pth_content = "\n".join([
        py_zip_name,
        ".",
        r"Lib\site-packages",
        r"Lib\site-packages\win32",
        r"Lib\site-packages\win32\lib",
        r"Lib\site-packages\Pythonwin",
        "..",
        "import site",
        "",
    ])
    pth_file.write_text(pth_content, encoding="utf-8")
    return runtime_dir


def copy_project_files() -> None:
    print("[4/5] Copying yt-dlp-wrapper v2 files ...")
    for item in PROJECT_ROOT.iterdir():
        if item.name in EXCLUDE_TOP:
            continue
        dst = STAGE_DIR / item.name
        if item.is_dir():
            shutil.copytree(item, dst, ignore=_ignore_copy)
        elif item.is_file():
            shutil.copy2(item, dst)

    # Zero-console double-click launcher
    vbs = (
        'Set fso = CreateObject("Scripting.FileSystemObject")\r\n'
        'Set sh = CreateObject("WScript.Shell")\r\n'
        'dir = fso.GetParentFolderName(WScript.ScriptFullName)\r\n'
        'sh.CurrentDirectory = dir\r\n'
        'sh.Run """" & dir & "\\runtime\\pythonw.exe"" """ & dir & "\\main.py""", 0, False\r\n'
    )
    (STAGE_DIR / "yt-dlp-wrapper.vbs").write_text(vbs, encoding="utf-8")

    readme = (
        "yt-dlp-wrapper v2 (Portable)\r\n"
        "============================\r\n\r\n"
        "Ничего устанавливать не нужно (Python 3.14 и все библиотеки уже внутри).\r\n\r\n"
        "1. Распакуй папку в постоянное место (например, C:\\Tools\\yt-dlp-wrapper-v2).\r\n"
        "2. Запусти yt-dlp-wrapper.vbs.\r\n"
        "3. Внутри открой Настройки -> [5] Интеграция с Windows и включи\r\n"
        "   Автозагрузку / Меню Пуск / Контекстное меню (по желанию).\r\n"
    )
    (STAGE_DIR / "README.txt").write_text(readme, encoding="utf-8")


def pack_zip() -> Path:
    print(f"[5/5] Creating {ZIP_PATH.name} (v{APP_VERSION}) ...")
    if ZIP_PATH.exists():
        ZIP_PATH.unlink()
    with zipfile.ZipFile(ZIP_PATH, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for file_path in sorted(STAGE_DIR.rglob("*")):
            if file_path.is_file():
                arcname = file_path.relative_to(DIST_DIR)
                zf.write(file_path, arcname)

    h = hashlib.sha256()
    with open(ZIP_PATH, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    digest = h.hexdigest().lower()
    SHA256_PATH.write_text(f"{digest}  {ZIP_PATH.name}\n", encoding="utf-8")

    size_mb = ZIP_PATH.stat().st_size / 1024 / 1024
    print(f"DONE: {ZIP_PATH} ({size_mb:.2f} MB)")
    print(f"SHA256: {digest} -> {SHA256_PATH.name}")
    return ZIP_PATH


def publish_github_release() -> None:
    tag = f"v{APP_VERSION}"
    repo = f"{GITHUB_OWNER}/{GITHUB_REPO}"
    print(f"[Release] Publishing {tag} to {repo} ...")
    cmd = [
        "gh",
        "release",
        "create",
        tag,
        str(ZIP_PATH),
        str(SHA256_PATH),
        "--repo",
        repo,
        "--title",
        f"yt-dlp-wrapper {tag}",
        "--generate-notes",
    ]
    res = subprocess.run(cmd, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"gh release create failed with exit code {res.returncode}")


def main() -> int:
    embed_zip = download_embed_python()
    prepare_stage()
    install_runtime(embed_zip)
    copy_project_files()
    pack_zip()
    if "--release" in sys.argv[1:]:
        publish_github_release()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
