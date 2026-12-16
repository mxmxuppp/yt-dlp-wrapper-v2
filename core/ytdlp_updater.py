# -*- coding: utf-8 -*-
"""
core/ytdlp_updater.py
Zero-pip, zero-heavy-import self-updater for vendored yt-dlp + yt-dlp-ejs:
- Fetches official pure-Python wheels from PyPI (direct or via active proxy) with SHA-256 verification.
- Slims yt_dlp to YouTube + Generic + RTMP (~2 MB instead of ~20 MB) with dynamic AST-based
  extractor export discovery so upstream renames never break _extractors.py.
- Installs into %LOCALAPPDATA%\\yt-dlp-wrapper\\ytdlp_overlay\\v_<version> after an isolated
  subprocess smoke-test confirming YoutubeIE + embedded QuickJS-ng + embedded _ffmpeg.pyd hooks.
- Never imports yt_dlp, quickjs, mutagen, PIL, or _ffmpeg in the caller process (safe for Daemon).
"""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from core.app_updater import (
    _SYSTEM_PROXY,
    _decode_response_bytes,
    _get_ssl_context,
    _race_transports,
    _resolve_transport_candidates,
)
from core.paths import (
    get_active_ytdlp_overlay_dir,
    get_project_root,
    get_ytdlp_overlay_root,
)
from core.registry_store import RegistryStore, get_registry_store

logger = logging.getLogger("core.ytdlp_updater")

PYPI_YTDLP_URL = "https://pypi.org/pypi/yt-dlp/json"
PYPI_EJS_URL = "https://pypi.org/pypi/yt-dlp-ejs/json"

BASE_ESSENTIAL_EXTRACTOR_FILES: Set[str] = {
    "__init__.py",
    "common.py",
    "commonprotocols.py",
    "extractors.py",
    "generic.py",
    "adobepass.py",
    "openload.py",
    "afreecatv.py",
}

_UPDATE_LOCK = threading.RLock()


@dataclass
class WheelRelease:
    package: str
    version: str
    filename: str
    url: str
    sha256: str
    size: int


def parse_version_tuple(version_str: str) -> Tuple[int, ...]:
    """Converts '2026.12.6' or '2026.08.19' into comparable integer tuple (2026, 12, 6)."""
    parts = re.findall(r"\d+", str(version_str or ""))
    return tuple(int(p) for p in parts) if parts else (0,)


def is_newer_version(candidate: str, current: str) -> bool:
    if not candidate:
        return False
    if not current:
        return True
    return parse_version_tuple(candidate) > parse_version_tuple(current)


def _read_version_from_file(version_py: Path) -> str:
    try:
        if not version_py.is_file():
            return ""
        text = version_py.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"__version__\s*=\s*['\"]([^'\"]+)['\"]", text)
        return m.group(1).strip() if m else ""
    except Exception:
        return ""


def _read_ejs_version_from_base(base_dir: Path) -> str:
    # 1. yt_dlp_ejs/_version.py or yt_dlp_ejs/yt/solver/_info.py or dist-info
    for cand in (
        base_dir / "yt_dlp_ejs" / "_version.py",
        base_dir / "yt_dlp" / "extractor" / "youtube" / "jsc" / "_builtin" / "vendor" / "_info.py",
    ):
        if cand.is_file():
            try:
                text = cand.read_text(encoding="utf-8", errors="replace")
                m = re.search(r"(?:VERSION|__version__|version)\s*=\s*['\"]([^'\"]+)['\"]", text)
                if m:
                    return m.group(1).strip()
            except Exception:
                pass
    return ""


def get_bundled_ytdlp_version() -> str:
    root = get_project_root()
    return _read_version_from_file(root / "yt-dlp" / "yt_dlp" / "version.py")


def get_ytdlp_state(store: Optional[RegistryStore] = None) -> Dict[str, Any]:
    """Returns pure metadata about bundled vs overlay yt-dlp without importing yt_dlp."""
    reg = store or get_registry_store()
    bundled_ver = get_bundled_ytdlp_version()
    bundled_ejs = _read_ejs_version_from_base(get_project_root() / "yt-dlp")

    overlay_dir = get_active_ytdlp_overlay_dir()
    is_overlay = overlay_dir is not None
    overlay_meta: Dict[str, Any] = {}
    if is_overlay:
        try:
            active_file = get_ytdlp_overlay_root() / "active.json"
            if active_file.is_file():
                overlay_meta = json.loads(active_file.read_text(encoding="utf-8"))
        except Exception:
            overlay_meta = {}
        active_ver = _read_version_from_file(overlay_dir / "yt_dlp" / "version.py") or str(overlay_meta.get("version") or "")
        active_ejs = _read_ejs_version_from_base(overlay_dir) or str(overlay_meta.get("ejs_version") or "")
    else:
        active_ver = bundled_ver
        active_ejs = bundled_ejs

    auto_update = reg.get_bool("Settings", "YtdlpAutoUpdate", True)
    last_check_ts = reg.get_int("Settings", "YtdlpLastCheckTs", 0)
    latest_known = reg.get_str("Settings", "YtdlpLatestVersion", "")
    latest_ejs = reg.get_str("Settings", "YtdlpLatestEjsVersion", "")
    last_err = reg.get_str("Settings", "YtdlpLastUpdateError", "")

    last_checked_str = ""
    if last_check_ts > 0:
        try:
            last_checked_str = datetime.fromtimestamp(last_check_ts).strftime("%d.%m %H:%M")
        except Exception:
            last_checked_str = ""

    update_avail = is_newer_version(latest_known, active_ver) or (
        bool(latest_ejs) and is_newer_version(latest_ejs, active_ejs)
    )

    loaded_ver = ""
    if "yt_dlp" in sys.modules:
        try:
            loaded_ver = str(getattr(sys.modules["yt_dlp"].version, "__version__", "") or "")
        except Exception:
            loaded_ver = ""

    return {
        "active_version": active_ver or "unknown",
        "bundled_version": bundled_ver or "unknown",
        "loaded_version": loaded_ver,
        "ejs_version": active_ejs or "unknown",
        "is_overlay": is_overlay,
        "overlay_updated_at": str(overlay_meta.get("updated_at") or ""),
        "auto_update": auto_update,
        "last_check_ts": last_check_ts,
        "last_checked_at": last_checked_str or "Не проверялась",
        "latest_version": latest_known,
        "latest_ejs_version": latest_ejs,
        "update_available": update_avail,
        "restart_required": bool(loaded_ver and active_ver and loaded_ver != active_ver),
        "last_error": last_err,
    }


def _build_opener(proxy_url: Optional[str] = None) -> urllib.request.OpenerDirector:
    handlers: List[Any] = []
    if proxy_url == _SYSTEM_PROXY:
        handlers.append(urllib.request.ProxyHandler())
    elif proxy_url:
        handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
    else:
        handlers.append(urllib.request.ProxyHandler({}))
    handlers.append(urllib.request.HTTPSHandler(context=_get_ssl_context()))
    return urllib.request.build_opener(*handlers)


def _http_get_bytes(url: str, proxy_url: Optional[str] = None, timeout: float = 15.0) -> bytes:
    """Downloads URL bytes sequentially across direct, system proxy, and daemon proxy fallbacks."""
    headers = {"User-Agent": "yt-dlp-wrapper-updater/2.0"}
    attempts = _resolve_transport_candidates(proxy_url=proxy_url)

    last_exc: Optional[Exception] = None
    for px in attempts:
        try:
            opener = _build_opener(px)
            req = urllib.request.Request(url, headers=headers)
            with opener.open(req, timeout=timeout) as resp:
                return _decode_response_bytes(resp.read(), getattr(resp, "headers", None))
        except Exception as e:
            last_exc = e
            continue
    raise RuntimeError(f"Не удалось скачать {url}: {last_exc}") from last_exc


def _http_get_pypi_json(
    url: str,
    proxy_url: Optional[str] = None,
    etag: str = "",
    timeout: float = 8.0,
) -> Tuple[Optional[bytes], str]:
    """
    Fetches PyPI JSON racing direct, system proxy, and daemon proxy with gzip + optional ETag.
    Returns (None, etag) on HTTP 304 Not Modified, or (decoded_json_bytes, new_etag) on 200.
    """
    headers = {
        "User-Agent": "yt-dlp-wrapper-updater/2.0",
        "Accept": "application/json",
        "Accept-Encoding": "gzip, deflate",
    }
    if etag:
        headers["If-None-Match"] = etag

    candidates = _resolve_transport_candidates(proxy_url=proxy_url)

    def _fetch(px: Optional[str]) -> Tuple[Optional[bytes], str]:
        opener = _build_opener(px)
        req = urllib.request.Request(url, headers=headers)
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = _decode_response_bytes(resp.read(), getattr(resp, "headers", None))
                resp_etag = str(resp.headers.get("ETag") or "").strip() if getattr(resp, "headers", None) else ""
                return raw, resp_etag
        except urllib.error.HTTPError as e:
            code = int(e.code)
            resp_etag = str(e.headers.get("ETag") or "").strip() if getattr(e, "headers", None) else ""
            try:
                e.close()
            except Exception:
                pass
            if code == 304:
                return None, resp_etag or etag
            raise

    try:
        return _race_transports(candidates, _fetch)
    except Exception as e:
        raise RuntimeError(f"Не удалось скачать {url}: {e}") from e


def _parse_pypi_wheel_release(package: str, raw: bytes) -> WheelRelease:
    data = json.loads(raw.decode("utf-8"))
    version = str((data.get("info") or {}).get("version") or "").strip()
    urls = data.get("urls") or []
    wheel = next(
        (u for u in urls if u.get("packagetype") == "bdist_wheel" and str(u.get("filename", "")).endswith(".whl")),
        None,
    )
    if not wheel or not wheel.get("url"):
        raise RuntimeError(f"На PyPI не найден wheel для {package} {version}")
    sha256 = str((wheel.get("digests") or {}).get("sha256") or "").strip().lower()
    return WheelRelease(
        package=package,
        version=version,
        filename=str(wheel.get("filename") or f"{package}.whl"),
        url=str(wheel["url"]),
        sha256=sha256,
        size=int(wheel.get("size") or 0),
    )


def fetch_pypi_wheel_release(package: str, api_url: str, proxy_url: Optional[str] = None) -> WheelRelease:
    raw, _ = _http_get_pypi_json(api_url, proxy_url=proxy_url, etag="", timeout=10.0)
    if raw is None:
        raise RuntimeError(f"Пустой ответ PyPI для {package}")
    return _parse_pypi_wheel_release(package, raw)


def check_for_update(
    proxy_url: Optional[str] = None,
    store: Optional[RegistryStore] = None,
    use_etag: bool = True,
) -> Dict[str, Any]:
    """Queries PyPI in parallel for latest yt-dlp and yt-dlp-ejs versions (with ETag 304 caching)."""
    reg = store or get_registry_store()
    cached_ytdlp_ver = reg.get_str("Settings", "YtdlpLatestVersion", "")
    cached_ejs_ver = reg.get_str("Settings", "YtdlpLatestEjsVersion", "")
    ytdlp_etag = reg.get_str("Settings", "YtdlpPypiEtag", "") if (use_etag and cached_ytdlp_ver) else ""
    ejs_etag = reg.get_str("Settings", "YtdlpEjsPypiEtag", "") if (use_etag and cached_ejs_ver) else ""

    results: Dict[str, Any] = {}
    errors: Dict[str, Exception] = {}

    def _query(key: str, pkg: str, url: str, etag: str) -> None:
        try:
            raw, new_etag = _http_get_pypi_json(url, proxy_url=proxy_url, etag=etag, timeout=8.0)
            rel = _parse_pypi_wheel_release(pkg, raw) if raw is not None else None
            results[key] = (rel, new_etag)
        except Exception as e:
            errors[key] = e

    t_ejs = threading.Thread(
        target=_query,
        args=("ejs", "yt-dlp-ejs", PYPI_EJS_URL, ejs_etag),
        name="PypiEjsCheck",
        daemon=True,
    )
    t_ejs.start()
    _query("ytdlp", "yt-dlp", PYPI_YTDLP_URL, ytdlp_etag)
    t_ejs.join(timeout=8.5)

    if "ytdlp" in errors:
        raise errors["ytdlp"]

    ytdlp_rel, new_ytdlp_etag = results["ytdlp"]
    ytdlp_version = ytdlp_rel.version if ytdlp_rel is not None else cached_ytdlp_ver

    ejs_rel: Optional[WheelRelease] = None
    ejs_version = cached_ejs_ver
    new_ejs_etag = ejs_etag
    if "ejs" in results:
        ejs_rel, new_ejs_etag = results["ejs"]
        if ejs_rel is not None:
            ejs_version = ejs_rel.version
    elif "ejs" in errors:
        logger.debug("Не удалось проверить yt-dlp-ejs на PyPI: %s", errors["ejs"])

    now_ts = int(time.time())
    reg.set_int("Settings", "YtdlpLastCheckTs", now_ts)
    if ytdlp_version:
        reg.set_str("Settings", "YtdlpLatestVersion", ytdlp_version)
    if new_ytdlp_etag:
        reg.set_str("Settings", "YtdlpPypiEtag", new_ytdlp_etag)
    if ejs_version:
        reg.set_str("Settings", "YtdlpLatestEjsVersion", ejs_version)
    if new_ejs_etag:
        reg.set_str("Settings", "YtdlpEjsPypiEtag", new_ejs_etag)
    reg.set_str("Settings", "YtdlpLastUpdateError", "")

    st = get_ytdlp_state(store=reg)
    st["ytdlp_release"] = ytdlp_rel
    st["ejs_release"] = ejs_rel
    return st


def _discover_youtube_ie_exports(youtube_init_py: Path) -> List[str]:
    """Extracts exported Youtube*IE class names from yt_dlp/extractor/youtube/__init__.py via AST."""
    names: List[str] = []
    if youtube_init_py.is_file():
        try:
            tree = ast.parse(youtube_init_py.read_text(encoding="utf-8", errors="replace"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    for alias in node.names:
                        exported = alias.asname or alias.name
                        if exported.endswith("IE"):
                            names.append(exported)
        except Exception as e:
            logger.debug("AST parse fallback for youtube/__init__.py: %s", e)

    if not names:
        # Fallback regex scan
        text = youtube_init_py.read_text(encoding="utf-8", errors="replace") if youtube_init_py.is_file() else ""
        names = sorted(set(re.findall(r"\b(Youtube[A-Za-z0-9_]*IE)\b", text)))

    # Deduplicate preserving deterministic sorted order
    return sorted(set(names))


def _discover_referenced_extractors(zf: zipfile.ZipFile) -> Set[str]:
    """Scans youtube/* and downloader/* inside wheel for imports of sibling extractor modules."""
    needed = set(BASE_ESSENTIAL_EXTRACTOR_FILES)
    pat_rel = re.compile(r"from\s+\.\.([a-zA-Z0-9_]+)\s+import")
    pat_abs = re.compile(r"from\s+yt_dlp\.extractor\.([a-zA-Z0-9_]+)\s+import")

    for member in zf.namelist():
        if not member.endswith(".py"):
            continue
        if member.startswith(("yt_dlp/extractor/youtube/", "yt_dlp/downloader/", "yt_dlp/extractor/generic.py")):
            try:
                src = zf.read(member).decode("utf-8", errors="ignore")
            except Exception:
                continue
            for m in pat_rel.findall(src):
                needed.add(f"{m}.py")
            for m in pat_abs.findall(src):
                needed.add(f"{m}.py")
    return needed


def extract_slim_ytdlp_wheel(whl_path: Path, dest_dir: Path) -> int:
    """Extracts a slim YouTube+Generic+RTMP yt_dlp package from an official wheel into dest_dir."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    extracted = 0

    with zipfile.ZipFile(whl_path, "r") as zf:
        essential_ext_files = _discover_referenced_extractors(zf)

        for info in zf.infolist():
            name = info.filename
            if info.is_dir():
                continue
            if not name.startswith("yt_dlp/"):
                continue
            parts = name.split("/")
            if any(p in ("__pycache__", "__pyinstaller", "test", "tests") for p in parts):
                continue
            if name.endswith((".pyc", ".pyo")):
                continue

            # Slim yt_dlp/extractor/*
            if len(parts) >= 3 and parts[1] == "extractor":
                sub = parts[2]
                if len(parts) == 3:
                    if sub in ("lazy_extractors.py", "_extractors.py"):
                        continue
                    if sub not in essential_ext_files:
                        continue
                else:
                    # Directory under extractor/: keep youtube/ only
                    if sub != "youtube":
                        continue

            out_path = dest_dir / Path(*parts)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src_f, open(out_path, "wb") as dst_f:
                shutil.copyfileobj(src_f, dst_f)
            extracted += 1

    ext_dir = dest_dir / "yt_dlp" / "extractor"
    yt_exports = _discover_youtube_ie_exports(ext_dir / "youtube" / "__init__.py")
    if "YoutubeIE" not in yt_exports:
        raise RuntimeError("Не найден YoutubeIE в распакованном wheel yt-dlp")

    yt_block = "\n".join(f"    {name}," for name in yt_exports)
    pruned_code = (
        "# flake8: noqa: F401\n"
        '"""Auto-generated slim extractors list (YouTube + Generic + RTMP)."""\n'
        "from .commonprotocols import (\n"
        "    RtmpIE,\n"
        ")\n"
        "from .generic import (\n"
        "    GenericIE,\n"
        ")\n"
        "from .youtube import (\n"
        f"{yt_block}\n"
        ")\n"
    )
    (ext_dir / "_extractors.py").write_text(pruned_code, encoding="utf-8")
    return extracted


def extract_ejs_wheel(whl_path: Path, dest_dir: Path) -> int:
    """Extracts yt_dlp_ejs package from its PyPI wheel into dest_dir."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    extracted = 0
    with zipfile.ZipFile(whl_path, "r") as zf:
        for info in zf.infolist():
            name = info.filename
            if info.is_dir() or not name.startswith("yt_dlp_ejs/"):
                continue
            parts = name.split("/")
            if "__pycache__" in parts or name.endswith((".pyc", ".pyo")):
                continue
            out_path = dest_dir / Path(*parts)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src_f, open(out_path, "wb") as dst_f:
                shutil.copyfileobj(src_f, dst_f)
            extracted += 1
    return extracted


def _smoke_test_overlay(staging_dir: Path) -> Tuple[bool, str]:
    """Runs an isolated Python subprocess to verify the staged overlay loads cleanly with our runtime hooks."""
    project_root = get_project_root()
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(project_root)!r})\n"
        f"sys.path.insert(0, {str(project_root / 'vendor' / 'py')!r})\n"
        f"sys.path.insert(0, {str(staging_dir)!r})\n"
        "import yt_dlp\n"
        "from pathlib import Path\n"
        f"assert str(Path({str(staging_dir)!r}).resolve()) in str(Path(yt_dlp.__file__).resolve()), yt_dlp.__file__\n"
        "from downloader.ytdlp_hooks import install_ytdlp_runtime_hooks\n"
        "install_ytdlp_runtime_hooks()\n"
        "from yt_dlp.extractor import gen_extractors\n"
        "ies = gen_extractors()\n"
        "assert any(type(ie).__name__ == 'YoutubeIE' and ie.suitable('https://www.youtube.com/watch?v=dQw4w9WgXcQ') for ie in ies)\n"
        "from yt_dlp.globals import supported_js_runtimes\n"
        "assert 'quickjs' in supported_js_runtimes.value\n"
        "from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor\n"
        "assert FFmpegPostProcessor().available is True\n"
        "try:\n"
        "    import yt_dlp_ejs.yt.solver\n"
        "except ImportError:\n"
        "    pass\n"
        "print('SMOKE_OK:' + str(yt_dlp.version.__version__))\n"
    )
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if sys.platform == "win32" else 0
    try:
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(project_root),
            capture_output=True,
            text=True,
            timeout=25,
            creationflags=creationflags,
        )
    except Exception as e:
        return False, f"Ошибка запуска проверки: {e}"

    if proc.returncode == 0 and "SMOKE_OK:" in proc.stdout:
        return True, proc.stdout.strip()
    err = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
    return False, err[-400:]


def _download_verified_wheel(release: WheelRelease, target_path: Path, proxy_url: Optional[str]) -> Path:
    blob = _http_get_bytes(release.url, proxy_url=proxy_url, timeout=45.0)
    if release.sha256:
        actual = hashlib.sha256(blob).hexdigest().lower()
        if actual != release.sha256.lower():
            raise RuntimeError(f"Не совпал SHA-256 для {release.filename}: {actual[:12]} != {release.sha256[:12]}")
    target_path.write_bytes(blob)
    return target_path


def _cleanup_old_overlays(overlay_root: Path, keep_dir_name: str) -> None:
    for item in list(overlay_root.iterdir()):
        if not item.is_dir():
            continue
        if item.name == keep_dir_name:
            continue
        if item.name.startswith(("v_", "staging_")):
            shutil.rmtree(item, ignore_errors=True)


def perform_update(
    proxy_url: Optional[str] = None,
    store: Optional[RegistryStore] = None,
    force: bool = False,
    progress_cb: Optional[Callable[[str, str], None]] = None,
) -> Dict[str, Any]:
    """
    Full atomic update flow:
      checking -> downloading -> extracting -> verifying -> activating
    Returns dict with {success, updated, version, ejs_version, error, state}.
    """
    reg = store or get_registry_store()

    def _emit(stage: str, msg: str) -> None:
        if callable(progress_cb):
            try:
                progress_cb(stage, msg)
            except Exception:
                pass

    with _UPDATE_LOCK:
        try:
            _emit("checking", "Проверка свежей версии yt-dlp на PyPI...")
            checked = check_for_update(proxy_url=proxy_url, store=reg, use_etag=not force)
            ytdlp_rel: Optional[WheelRelease] = checked.get("ytdlp_release")
            ejs_rel: Optional[WheelRelease] = checked.get("ejs_release")

            if not force and not checked.get("update_available"):
                st = get_ytdlp_state(store=reg)
                return {
                    "success": True,
                    "updated": False,
                    "version": st["active_version"],
                    "ejs_version": st["ejs_version"],
                    "message": f"Уже установлена актуальная версия {st['active_version']}",
                    "error": "",
                    "state": st,
                }

            # If ETag 304 cache hit while an update is needed (e.g. after rollback to bundled), fetch wheel metadata now
            if ytdlp_rel is None:
                ytdlp_rel = fetch_pypi_wheel_release("yt-dlp", PYPI_YTDLP_URL, proxy_url=proxy_url)
            if ejs_rel is None:
                try:
                    ejs_rel = fetch_pypi_wheel_release("yt-dlp-ejs", PYPI_EJS_URL, proxy_url=proxy_url)
                except Exception as e:
                    logger.debug("Не удалось получить метаданные yt-dlp-ejs перед установкой: %s", e)

            overlay_root = get_ytdlp_overlay_root()
            staging_dir = overlay_root / f"staging_{uuid.uuid4().hex[:8]}"

            try:
                with tempfile.TemporaryDirectory(prefix="ytdlp_whl_") as tmp_td:
                    tmp_path = Path(tmp_td)
                    _emit("downloading", f"Загрузка yt-dlp {ytdlp_rel.version} ({ytdlp_rel.size / 1024 / 1024:.1f} МБ)...")
                    ytdlp_whl = _download_verified_wheel(ytdlp_rel, tmp_path / ytdlp_rel.filename, proxy_url=proxy_url)

                    ejs_whl: Optional[Path] = None
                    if ejs_rel is not None:
                        _emit("downloading", f"Загрузка солвера yt-dlp-ejs {ejs_rel.version}...")
                        try:
                            ejs_whl = _download_verified_wheel(ejs_rel, tmp_path / ejs_rel.filename, proxy_url=proxy_url)
                        except Exception as e:
                            logger.warning("Не удалось скачать yt-dlp-ejs (продолжаем со встроенным): %s", e)

                    _emit("extracting", "Оптимизация пакета под YouTube (слимминг)...")
                    extract_slim_ytdlp_wheel(ytdlp_whl, staging_dir)
                    if ejs_whl is not None:
                        extract_ejs_wheel(ejs_whl, staging_dir)

                _emit("verifying", "Проверка совместимости (QuickJS-ng + FFmpeg хуки)...")
                ok, smoke_info = _smoke_test_overlay(staging_dir)
                if not ok:
                    raise RuntimeError(f"Новая версия не прошла самопроверку: {smoke_info}")

                safe_ver = re.sub(r"[^0-9A-Za-z._-]", "_", ytdlp_rel.version)
                final_name = f"v_{safe_ver}"
                final_dir = overlay_root / final_name
                if final_dir.exists():
                    # If updating to the same version (e.g. EJS bump or force), stage into a unique suffix
                    final_name = f"v_{safe_ver}_{int(time.time())}"
                    final_dir = overlay_root / final_name

                staging_dir.rename(final_dir)
                meta = {
                    "version": ytdlp_rel.version,
                    "ejs_version": (ejs_rel.version if ejs_rel else _read_ejs_version_from_base(final_dir)),
                    "dir": final_name,
                    "updated_at": datetime.now().strftime("%d.%m.%Y %H:%M"),
                    "source": "pypi",
                }
                active_tmp = overlay_root / "active.json.tmp"
                active_file = overlay_root / "active.json"
                active_tmp.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
                os.replace(active_tmp, active_file)

                _cleanup_old_overlays(overlay_root, keep_dir_name=final_name)
                reg.set_str("Settings", "YtdlpLastUpdateError", "")

                st = get_ytdlp_state(store=reg)
                _emit("done", f"Обновлено до yt-dlp {ytdlp_rel.version}")
                return {
                    "success": True,
                    "updated": True,
                    "version": ytdlp_rel.version,
                    "ejs_version": meta["ejs_version"],
                    "message": f"yt-dlp обновлён до {ytdlp_rel.version}",
                    "error": "",
                    "state": st,
                }
            finally:
                if staging_dir.exists():
                    shutil.rmtree(staging_dir, ignore_errors=True)

        except Exception as e:
            err_msg = str(e)
            logger.warning("Ошибка обновления yt-dlp: %s", err_msg)
            try:
                reg.set_str("Settings", "YtdlpLastUpdateError", err_msg[:240])
            except Exception:
                pass
            return {
                "success": False,
                "updated": False,
                "version": "",
                "ejs_version": "",
                "message": "",
                "error": err_msg,
                "state": get_ytdlp_state(store=reg),
            }


def rollback_to_bundled(store: Optional[RegistryStore] = None) -> Dict[str, Any]:
    """Removes active yt-dlp overlay so the app reverts cleanly to the bundled yt-dlp/ copy."""
    reg = store or get_registry_store()
    with _UPDATE_LOCK:
        overlay_root = get_ytdlp_overlay_root()
        active_file = overlay_root / "active.json"
        if active_file.is_file():
            active_file.unlink(missing_ok=True)
        for item in list(overlay_root.iterdir()):
            if item.is_dir() and item.name.startswith(("v_", "staging_")):
                shutil.rmtree(item, ignore_errors=True)
        reg.set_str("Settings", "YtdlpLastUpdateError", "")
        st = get_ytdlp_state(store=reg)
        return {
            "success": True,
            "message": f"Откат выполнен (встроенная версия {st['bundled_version']})",
            "state": st,
        }
