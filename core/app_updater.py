# -*- coding: utf-8 -*-
"""
core/app_updater.py
Full portable self-updater for yt-dlp-wrapper v2 via GitHub Releases:
- Queries GitHub Releases API (direct or via active daemon proxy).
- Downloads yt-dlp-wrapper-v2-portable.zip with SHA-256 verification (when digest or .sha256 asset is provided).
- Validates extracted archive structure (main.py, core/version.py, runtime/pythonw.exe).
- Stages an external detached PowerShell updater script that waits for running processes to exit,
  backs up the installation directory, mirrors the new portable build (including Python runtime)
  via robocopy (with automatic rollback on failure), and relaunches the daemon (and optionally UI).
- Refuses in-place overwrite inside a developer .git checkout unless explicitly allowed.
- Zero heavy imports (safe for Resident Daemon).
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
import zlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.paths import get_app_tmp_dir, get_app_update_dir, get_project_root
from core.registry_store import RegistryStore, get_registry_store
from core.version import (
    APP_VERSION,
    CHECKSUM_ASSET_NAME,
    GITHUB_OWNER,
    GITHUB_REPO,
    PORTABLE_ASSET_NAME,
)

logger = logging.getLogger("core.app_updater")

_UPDATE_LOCK = threading.RLock()
_SSL_CTX_LOCK = threading.Lock()
_SHARED_SSL_CTX: Optional[ssl.SSLContext] = None
_SYSTEM_PROXY = "__system__"
_NO_RESULT = object()


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _get_ssl_context() -> ssl.SSLContext:
    """Caches the immutable default SSLContext to avoid re-enumerating Windows cert stores per request."""
    global _SHARED_SSL_CTX
    ctx = _SHARED_SSL_CTX
    if ctx is not None:
        return ctx
    with _SSL_CTX_LOCK:
        if _SHARED_SSL_CTX is None:
            _SHARED_SSL_CTX = ssl.create_default_context()
        return _SHARED_SSL_CTX


def _has_system_proxy() -> bool:
    try:
        proxies = urllib.request.getproxies() or {}
        return bool(proxies.get("https") or proxies.get("http"))
    except Exception:
        return False


def _resolve_transport_candidates(
    proxy_url: Optional[str] = None,
    prefer_proxy_first: bool = False,
) -> List[Optional[str]]:
    """Returns deduplicated transport routes: direct (None), Windows/env system proxy, and daemon proxy."""
    has_sys = _has_system_proxy()
    if prefer_proxy_first:
        raw: List[Optional[str]] = []
        if proxy_url:
            raw.append(proxy_url)
        if has_sys:
            raw.append(_SYSTEM_PROXY)
        raw.append(None)
    else:
        raw = [None]
        if has_sys:
            raw.append(_SYSTEM_PROXY)
        if proxy_url:
            raw.append(proxy_url)

    out: List[Optional[str]] = []
    for item in raw:
        if item not in out:
            out.append(item)
    return out


def _race_transports(
    candidates: List[Optional[str]],
    worker_fn: Callable[[Optional[str]], Any],
) -> Any:
    """
    Executes worker_fn across transport candidates in parallel and returns the first successful result
    without waiting for slower or hung losers. Falls back to direct in-thread call for a single candidate.
    """
    if not candidates:
        raise RuntimeError("No transport candidates available")
    if len(candidates) == 1:
        return worker_fn(candidates[0])

    done_event = threading.Event()
    lock = threading.Lock()
    state: Dict[str, Any] = {
        "result": _NO_RESULT,
        "remaining": len(candidates),
        "errors": [],
    }

    def _run(px: Optional[str]) -> None:
        try:
            res = worker_fn(px)
        except Exception as exc:
            with lock:
                state["errors"].append(exc)
                state["remaining"] -= 1
                if state["remaining"] == 0:
                    done_event.set()
            return

        with lock:
            if state["result"] is _NO_RESULT:
                state["result"] = res
                done_event.set()
            state["remaining"] -= 1

    for px in candidates:
        threading.Thread(target=_run, args=(px,), name="AppUpdaterRace", daemon=True).start()

    done_event.wait()
    if state["result"] is not _NO_RESULT:
        return state["result"]

    errors: List[Exception] = state["errors"]
    if errors:
        # Prefer concrete network/HTTP errors over generic timeouts when all routes fail
        for err in errors:
            if not isinstance(err, TimeoutError):
                raise err
        raise errors[-1]
    raise RuntimeError("All transport candidates failed")


def _decode_response_bytes(raw: bytes, headers: Any) -> bytes:
    enc = ""
    if headers is not None:
        try:
            enc = str(headers.get("Content-Encoding") or "").strip().lower()
        except Exception:
            enc = ""
    if not raw or not enc:
        return raw
    if "gzip" in enc:
        return gzip.decompress(raw)
    if "deflate" in enc:
        try:
            return zlib.decompress(raw)
        except zlib.error:
            return zlib.decompress(raw, -zlib.MAX_WBITS)
    return raw


@dataclass
class AppRelease:
    version: str
    tag_name: str
    asset_name: str
    download_url: str
    size: int
    sha256: str = ""
    checksum_url: str = ""
    html_url: str = ""
    published_at: str = ""
    notes: str = ""


def get_latest_release_api_url(owner: str = GITHUB_OWNER, repo: str = GITHUB_REPO) -> str:
    return f"https://api.github.com/repos/{owner}/{repo}/releases/latest"


def get_latest_release_web_url(owner: str = GITHUB_OWNER, repo: str = GITHUB_REPO) -> str:
    return f"https://github.com/{owner}/{repo}/releases/latest"


def fetch_latest_release_via_web_redirect(
    owner: str = GITHUB_OWNER,
    repo: str = GITHUB_REPO,
    proxy_url: Optional[str] = None,
    timeout: float = 6.0,
) -> Optional[AppRelease]:
    """
    Resolves the latest GitHub release tag via https://github.com/<owner>/<repo>/releases/latest
    302 Location header in a single round-trip (without following the redirect to render tag HTML).
    Avoids api.github.com 60 req/hr unauthenticated IP rate limits completely.
    Returns None when the repository has no published releases yet.
    """
    web_url = get_latest_release_web_url(owner=owner, repo=repo)
    req_headers = {"User-Agent": f"yt-dlp-wrapper/{APP_VERSION}"}
    candidates = _resolve_transport_candidates(proxy_url=proxy_url)

    def _probe(px: Optional[str]) -> str:
        opener = _make_no_redirect_opener(px)
        for method in ("HEAD", "GET"):
            req = urllib.request.Request(web_url, headers=req_headers, method=method)
            try:
                with opener.open(req, timeout=timeout) as resp:
                    return str(resp.geturl() or "")
            except urllib.error.HTTPError as e:
                code = int(e.code)
                loc = str(e.headers.get("Location") or "").strip() if e.headers else ""
                try:
                    e.close()
                except Exception:
                    pass
                if code in (301, 302, 303, 307, 308) and loc:
                    return urllib.parse.urljoin(web_url, loc)
                if code == 404:
                    return ""
                if code == 405 and method == "HEAD":
                    continue
                raise
        return ""

    final_url = _race_transports(candidates, _probe)
    if not final_url:
        return None

    m = re.search(r"/releases/tag/([^/?#]+)", final_url)
    if not m:
        return None

    tag = urllib.parse.unquote(m.group(1)).strip()
    version = normalize_app_version(tag)
    if not version:
        return None

    base_dl = f"https://github.com/{owner}/{repo}/releases/download/{urllib.parse.quote(tag, safe='')}"
    return AppRelease(
        version=version,
        tag_name=tag,
        asset_name=PORTABLE_ASSET_NAME,
        download_url=f"{base_dl}/{PORTABLE_ASSET_NAME}",
        size=0,
        sha256="",
        checksum_url=f"{base_dl}/{CHECKSUM_ASSET_NAME}",
        html_url=final_url,
    )


def normalize_app_version(version_str: str) -> str:
    raw = str(version_str or "").strip()
    if raw.lower().startswith("v"):
        raw = raw[1:].strip()
    return raw


def parse_app_version(version_str: str) -> Tuple[int, ...]:
    """Converts 'v2.1.0' or '2.0.10' into comparable integer tuple (2, 1, 0)."""
    norm = normalize_app_version(version_str)
    parts = re.findall(r"\d+", norm)
    return tuple(int(p) for p in parts) if parts else (0,)


def is_newer_app_version(candidate: str, current: str = APP_VERSION) -> bool:
    if not candidate:
        return False
    if not current:
        return True
    c_parts = list(parse_app_version(candidate))
    cur_parts = list(parse_app_version(current))
    max_len = max(len(c_parts), len(cur_parts))
    c_parts.extend([0] * (max_len - len(c_parts)))
    cur_parts.extend([0] * (max_len - len(cur_parts)))
    return tuple(c_parts) > tuple(cur_parts)


def is_dev_checkout(root: Optional[Path] = None) -> bool:
    """Returns True when running from a git working tree (protects developer workspace)."""
    base = Path(root) if root is not None else get_project_root()
    return (base / ".git").exists()


def _create_opener(
    proxy_url: Optional[str] = None,
    *,
    follow_redirects: bool = True,
) -> urllib.request.OpenerDirector:
    handlers: List[Any] = []
    if proxy_url == _SYSTEM_PROXY:
        handlers.append(urllib.request.ProxyHandler())
    elif proxy_url:
        handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
    else:
        handlers.append(urllib.request.ProxyHandler({}))
    handlers.append(urllib.request.HTTPSHandler(context=_get_ssl_context()))
    if not follow_redirects:
        handlers.append(_NoRedirectHandler())
    return urllib.request.build_opener(*handlers)


def _build_opener(proxy_url: Optional[str] = None) -> urllib.request.OpenerDirector:
    return _create_opener(proxy_url, follow_redirects=True)


_DEFAULT_BUILD_OPENER = _build_opener


def _make_no_redirect_opener(proxy_url: Optional[str] = None) -> Any:
    if _build_opener is _DEFAULT_BUILD_OPENER:
        return _create_opener(proxy_url, follow_redirects=False)
    return _build_opener(proxy_url)


def _http_get_bytes(
    url: str,
    proxy_url: Optional[str] = None,
    timeout: float = 8.0,
    headers: Optional[Dict[str, str]] = None,
) -> bytes:
    req_headers = {
        "User-Agent": f"yt-dlp-wrapper/{APP_VERSION}",
        "Accept": "application/vnd.github+json",
        "Accept-Encoding": "gzip, deflate",
    }
    if headers:
        req_headers.update(headers)

    candidates = _resolve_transport_candidates(proxy_url=proxy_url)

    def _fetch(px: Optional[str]) -> bytes:
        opener = _build_opener(px)
        req = urllib.request.Request(url, headers=req_headers)
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
            return _decode_response_bytes(raw, getattr(resp, "headers", None))

    return _race_transports(candidates, _fetch)


def _extract_sha256_from_text(text: str, asset_name: str = "") -> str:
    """Parses '<64-hex>  filename' or bare 64-hex SHA-256 string."""
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    if asset_name:
        target = asset_name.lower()
        for ln in lines:
            if target in ln.lower():
                m = re.search(r"\b([0-9a-fA-F]{64})\b", ln)
                if m:
                    return m.group(1).lower()
    for ln in lines:
        m = re.search(r"\b([0-9a-fA-F]{64})\b", ln)
        if m:
            return m.group(1).lower()
    return ""


def parse_github_release(payload: Dict[str, Any]) -> Optional[AppRelease]:
    """Parses GitHub Releases API JSON into AppRelease or None if no portable zip asset exists."""
    if not isinstance(payload, dict):
        return None
    tag = str(payload.get("tag_name") or "").strip()
    version = normalize_app_version(tag)
    if not version:
        return None

    assets = payload.get("assets") or []
    if not isinstance(assets, list):
        return None

    zip_asset: Optional[Dict[str, Any]] = None
    checksum_asset: Optional[Dict[str, Any]] = None

    for a in assets:
        if not isinstance(a, dict):
            continue
        name = str(a.get("name") or "").strip()
        low = name.lower()
        if low == PORTABLE_ASSET_NAME.lower():
            zip_asset = a
        elif zip_asset is None and low.endswith(".zip") and "portable" in low:
            zip_asset = a

        if low == CHECKSUM_ASSET_NAME.lower() or low in ("sha256sums.txt", "checksums.txt"):
            checksum_asset = a
        elif checksum_asset is None and low.endswith(".sha256"):
            checksum_asset = a

    if not zip_asset:
        return None

    dl_url = str(zip_asset.get("browser_download_url") or "").strip()
    if not dl_url:
        return None

    sha256 = ""
    digest = str(zip_asset.get("digest") or "").strip()
    if digest.lower().startswith("sha256:"):
        cand = digest.split(":", 1)[1].strip().lower()
        if re.fullmatch(r"[0-9a-f]{64}", cand):
            sha256 = cand

    return AppRelease(
        version=version,
        tag_name=tag,
        asset_name=str(zip_asset.get("name") or PORTABLE_ASSET_NAME),
        download_url=dl_url,
        size=int(zip_asset.get("size") or 0),
        sha256=sha256,
        checksum_url=str(checksum_asset.get("browser_download_url") or "").strip() if checksum_asset else "",
        html_url=str(payload.get("html_url") or "").strip(),
        published_at=str(payload.get("published_at") or "").strip(),
        notes=str(payload.get("body") or "").strip(),
    )


def get_app_update_state(store: Optional[RegistryStore] = None) -> Dict[str, Any]:
    """Returns pure metadata about current vs latest GitHub Release without network I/O."""
    reg = store or get_registry_store()
    last_check_ts = reg.get_int("Settings", "AppLastCheckTs", 0)
    latest_ver = reg.get_str("Settings", "AppLatestVersion", "")
    latest_url = reg.get_str("Settings", "AppLatestReleaseUrl", "")
    last_checked_str = (
        datetime.fromtimestamp(last_check_ts).strftime("%d.%m.%Y %H:%M")
        if last_check_ts > 0
        else "Не проверялась"
    )
    return {
        "current_version": APP_VERSION,
        "latest_version": latest_ver,
        "latest_url": latest_url,
        "update_available": is_newer_app_version(latest_ver, APP_VERSION) if latest_ver else False,
        "auto_update": True,
        "last_check_ts": last_check_ts,
        "last_checked_at": last_checked_str,
        "is_dev_checkout": is_dev_checkout(),
        "repo": f"{GITHUB_OWNER}/{GITHUB_REPO}",
    }


def _ensure_release_sha256(
    release: AppRelease,
    proxy_url: Optional[str] = None,
    timeout: float = 10.0,
) -> str:
    if release.sha256 or not release.checksum_url:
        return release.sha256
    try:
        cs_bytes = _http_get_bytes(
            release.checksum_url,
            proxy_url=proxy_url,
            timeout=timeout,
            headers={"Accept": "text/plain"},
        )
        release.sha256 = _extract_sha256_from_text(
            cs_bytes.decode("utf-8", errors="replace"),
            asset_name=release.asset_name,
        )
    except Exception as e:
        logger.debug("Не удалось загрузить файл контрольной суммы: %s", e)
    return release.sha256


def check_for_app_update(
    proxy_url: Optional[str] = None,
    store: Optional[RegistryStore] = None,
    api_url: Optional[str] = None,
    fetch_checksum: bool = True,
) -> Dict[str, Any]:
    """Queries GitHub Releases for the latest portable release (rate-limit-free 1-RTT 302 redirect first)."""
    reg = store or get_registry_store()
    release: Optional[AppRelease] = None

    if api_url:
        try:
            raw = _http_get_bytes(api_url, proxy_url=proxy_url, timeout=6.0)
            payload = json.loads(raw.decode("utf-8", errors="replace"))
            release = parse_github_release(payload)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                now_ts = int(time.time())
                reg.set_int("Settings", "AppLastCheckTs", now_ts)
                reg.set_str("Settings", "AppLatestVersion", "")
                return {
                    "update_available": False,
                    "release": None,
                    "no_releases": True,
                    "state": get_app_update_state(store=reg),
                }
            raise
    else:
        try:
            release = fetch_latest_release_via_web_redirect(proxy_url=proxy_url, timeout=6.0)
        except Exception as web_err:
            logger.debug("Web redirect check failed, falling back to GitHub API: %s", web_err)
            try:
                raw = _http_get_bytes(get_latest_release_api_url(), proxy_url=proxy_url, timeout=6.0)
                payload = json.loads(raw.decode("utf-8", errors="replace"))
                release = parse_github_release(payload)
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    now_ts = int(time.time())
                    reg.set_int("Settings", "AppLastCheckTs", now_ts)
                    reg.set_str("Settings", "AppLatestVersion", "")
                    return {
                        "update_available": False,
                        "release": None,
                        "no_releases": True,
                        "state": get_app_update_state(store=reg),
                    }
                raise web_err from e

    now_ts = int(time.time())
    reg.set_int("Settings", "AppLastCheckTs", now_ts)
    update_available = bool(release is not None and is_newer_app_version(release.version, APP_VERSION))
    if release is not None:
        reg.set_str("Settings", "AppLatestVersion", release.version)
        if release.html_url:
            reg.set_str("Settings", "AppLatestReleaseUrl", release.html_url)
        if fetch_checksum and update_available and not release.sha256 and release.checksum_url:
            _ensure_release_sha256(release, proxy_url=proxy_url, timeout=10.0)
    else:
        reg.set_str("Settings", "AppLatestVersion", "")

    st = get_app_update_state(store=reg)
    return {
        "update_available": update_available,
        "release": release,
        "no_releases": release is None,
        "state": st,
    }


def download_release_asset(
    release: AppRelease,
    dest_path: Path,
    proxy_url: Optional[str] = None,
    progress_cb: Optional[Callable[[int, int], None]] = None,
    timeout: float = 120.0,
) -> str:
    """Downloads portable zip atomically, returning its computed SHA-256 hex digest."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")

    if not release.sha256 and release.checksum_url:
        _ensure_release_sha256(release, proxy_url=proxy_url, timeout=10.0)

    attempts = _resolve_transport_candidates(proxy_url=proxy_url, prefer_proxy_first=True)
    last_err: Optional[Exception] = None

    for px in attempts:
        hasher = hashlib.sha256()
        downloaded = 0
        try:
            opener = _build_opener(px)
            req = urllib.request.Request(
                release.download_url,
                headers={"User-Agent": f"yt-dlp-wrapper/{APP_VERSION}"},
            )
            with opener.open(req, timeout=timeout) as resp:
                total = int(resp.headers.get("Content-Length") or release.size or 0)
                with open(tmp_path, "wb") as f:
                    while True:
                        chunk = resp.read(256 * 1024)
                        if not chunk:
                            break
                        f.write(chunk)
                        hasher.update(chunk)
                        downloaded += len(chunk)
                        if callable(progress_cb):
                            try:
                                progress_cb(downloaded, total)
                            except Exception:
                                pass
            if downloaded <= 0:
                raise RuntimeError("Скачан пустой файл обновления")
            digest = hasher.hexdigest().lower()
            if release.sha256 and digest != release.sha256.lower():
                raise ValueError(
                    f"Ошибка SHA-256: ожидалось {release.sha256[:16]}..., получено {digest[:16]}..."
                )
            tmp_path.replace(dest_path)
            return digest
        except Exception as e:
            last_err = e
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass
            if isinstance(e, ValueError):
                raise

    if last_err is not None:
        raise last_err
    raise RuntimeError("Не удалось скачать архив обновления")


def extract_and_validate_portable_zip(zip_path: Path, extract_dir: Path) -> Path:
    """
    Safely extracts portable zip (guarding against zip-slip) and locates the validated app root
    containing main.py, core/version.py, and runtime/pythonw.exe (or runtime/python.exe).
    """
    extract_dir.mkdir(parents=True, exist_ok=True)
    resolved_base = extract_dir.resolve()

    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            target = (resolved_base / info.filename).resolve()
            if target != resolved_base and resolved_base not in target.parents:
                raise ValueError(f"Небезопасный путь в архиве: {info.filename}")
        zf.extractall(resolved_base)

    # Locate app root: either extract_dir itself or a single nested folder (e.g. yt-dlp-wrapper-v2/)
    candidates: List[Path] = [resolved_base]
    for child in sorted(resolved_base.iterdir()):
        if child.is_dir():
            candidates.append(child)

    for cand in candidates:
        has_main = (cand / "main.py").is_file()
        has_ver = (cand / "core" / "version.py").is_file()
        has_py = (cand / "runtime" / "pythonw.exe").is_file() or (cand / "runtime" / "python.exe").is_file()
        if has_main and has_ver and has_py:
            return cand

    raise RuntimeError(
        "Архив обновления не содержит ожидаемую структуру portable-сборки (main.py, core/version.py, runtime/pythonw.exe)"
    )


def cleanup_old_staging(update_root: Optional[Path] = None, keep_name: str = "") -> None:
    """Removes stale staging/backup directories left over from earlier update attempts."""
    root = update_root or get_app_update_dir()
    if not root.is_dir():
        return
    for item in root.iterdir():
        if keep_name and item.name == keep_name:
            continue
        try:
            if item.is_dir():
                shutil.rmtree(item, ignore_errors=True)
            elif item.is_file() and item.name.startswith("apply_update_"):
                item.unlink(missing_ok=True)
        except Exception:
            pass


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def build_apply_script_content(
    payload_dir: Path,
    target_dir: Path,
    backup_dir: Path,
    staging_dir: Path,
    log_path: Path,
    wait_pid: int,
    relaunch_ui: bool = False,
) -> str:
    """Generates the detached Windows PowerShell script that swaps files and restarts the app."""
    relaunch_ui_flag = "$true" if relaunch_ui else "$false"
    return "\r\n".join([
        "$ErrorActionPreference = 'Continue'",
        f"$PayloadDir = {_ps_quote(str(payload_dir.resolve()))}",
        f"$TargetDir  = {_ps_quote(str(target_dir.resolve()))}",
        f"$BackupDir  = {_ps_quote(str(backup_dir.resolve()))}",
        f"$StagingDir = {_ps_quote(str(staging_dir.resolve()))}",
        f"$LogFile    = {_ps_quote(str(log_path.resolve()))}",
        f"$WaitPid    = {int(wait_pid)}",
        f"$RelaunchUi = {relaunch_ui_flag}",
        "",
        "function Write-Log([string]$msg) {",
        "    $ts = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'",
        "    try { Add-Content -LiteralPath $LogFile -Value \"$ts [app_updater] $msg\" -Encoding UTF8 } catch {}",
        "}",
        "",
        "Write-Log \"Start applying update to $TargetDir (wait_pid=$WaitPid, relaunch_ui=$RelaunchUi)\"",
        "",
        "# 1. Wait for daemon PID to exit cleanly",
        "$deadline = (Get-Date).AddSeconds(25)",
        "while ((Get-Date) -lt $deadline) {",
        "    $p = Get-Process -Id $WaitPid -ErrorAction SilentlyContinue",
        "    if (-not $p) { break }",
        "    Start-Sleep -Milliseconds 300",
        "}",
        "",
        "# 2. Ensure no lingering python/pythonw processes remain inside TargetDir",
        "$targetNorm = $TargetDir.TrimEnd('\\').ToLowerInvariant()",
        "for ($attempt = 0; $attempt -lt 15; $attempt++) {",
        "    $locked = @()",
        "    try {",
        "        $procs = Get-CimInstance Win32_Process -Filter \"Name='python.exe' OR Name='pythonw.exe'\" -ErrorAction SilentlyContinue",
        "        foreach ($pr in $procs) {",
        "            $exe = if ($pr.ExecutablePath) { $pr.ExecutablePath.ToLowerInvariant() } else { '' }",
        "            $cmd = if ($pr.CommandLine) { $pr.CommandLine.ToLowerInvariant() } else { '' }",
        "            if (($exe -and $exe.StartsWith($targetNorm)) -or ($cmd -and $cmd.Contains($targetNorm))) {",
        "                $locked += $pr",
        "            }",
        "        }",
        "    } catch {}",
        "    if ($locked.Count -eq 0) { break }",
        "    if ($attempt -ge 8) {",
        "        foreach ($pr in $locked) {",
        "            Write-Log \"Stopping lingering process PID=$($pr.ProcessId)\"",
        "            try { Stop-Process -Id $pr.ProcessId -Force -ErrorAction SilentlyContinue } catch {}",
        "        }",
        "    }",
        "    Start-Sleep -Milliseconds 400",
        "}",
        "",
        "# 3. Backup current installation",
        "try {",
        "    if (Test-Path -LiteralPath $BackupDir) { Remove-Item -LiteralPath $BackupDir -Recurse -Force -ErrorAction SilentlyContinue }",
        "    New-Item -ItemType Directory -Path $BackupDir -Force | Out-Null",
        "    & robocopy $TargetDir $BackupDir /E /R:2 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null",
        "    Write-Log \"Backup completed (robocopy exit=$LASTEXITCODE)\"",
        "} catch {",
        "    Write-Log \"Backup warning: $_\"",
        "}",
        "",
        "# 4. Mirror new portable payload into TargetDir",
        "& robocopy $PayloadDir $TargetDir /MIR /R:5 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null",
        "$rc = $LASTEXITCODE",
        "Write-Log \"Mirror finished (robocopy exit=$rc)\"",
        "",
        "if ($rc -ge 8) {",
        "    Write-Log \"Mirror FAILED (exit=$rc), restoring backup...\"",
        "    if (Test-Path -LiteralPath $BackupDir) {",
        "        & robocopy $BackupDir $TargetDir /MIR /R:3 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null",
        "        Write-Log \"Restore finished (robocopy exit=$LASTEXITCODE)\"",
        "    }",
        "} else {",
        "    Write-Log \"Update applied successfully.\"",
        "}",
        "",
        "# 5. Refresh Windows shortcuts/integrations to point at embedded runtime & relaunch daemon",
        "$pyw = Join-Path $TargetDir 'runtime\\pythonw.exe'",
        "if (-not (Test-Path -LiteralPath $pyw)) { $pyw = Join-Path $TargetDir 'runtime\\python.exe' }",
        "$mainPy = Join-Path $TargetDir 'main.py'",
        "if ((Test-Path -LiteralPath $pyw) -and (Test-Path -LiteralPath $mainPy)) {",
        "    try {",
        "        Write-Log \"Refreshing Windows integrations via $pyw\"",
        "        $pRef = Start-Process -FilePath $pyw -ArgumentList @(\"`\"$mainPy`\"\", '--refresh-integrations') -WorkingDirectory $TargetDir -WindowStyle Hidden -PassThru",
        "        if ($pRef) { $pRef.WaitForExit(10000) | Out-Null }",
        "    } catch {",
        "        Write-Log \"Refresh integrations warning: $_\"",
        "    }",
        "    Write-Log \"Launching daemon: $pyw $mainPy --daemon\"",
        "    Start-Process -FilePath $pyw -ArgumentList @(\"`\"$mainPy`\"\", '--daemon') -WorkingDirectory $TargetDir -WindowStyle Hidden",
        "    if ($RelaunchUi) {",
        "        Start-Sleep -Milliseconds 900",
        "        Write-Log \"Launching UI: $pyw $mainPy\"",
        "        Start-Process -FilePath $pyw -ArgumentList @(\"`\"$mainPy`\"\") -WorkingDirectory $TargetDir -WindowStyle Hidden",
        "    }",
        "} else {",
        "    Write-Log \"ERROR: Could not find $pyw or $mainPy after update\"",
        "}",
        "",
        "# 6. Cleanup temporary staging & backup",
        "Start-Sleep -Seconds 2",
        "try { Remove-Item -LiteralPath $BackupDir -Recurse -Force -ErrorAction SilentlyContinue } catch {}",
        "try { Remove-Item -LiteralPath $StagingDir -Recurse -Force -ErrorAction SilentlyContinue } catch {}",
        "try { Remove-Item -LiteralPath $MyInvocation.MyCommand.Path -Force -ErrorAction SilentlyContinue } catch {}",
        "",
    ])


def spawn_apply_script(
    payload_dir: Path,
    target_dir: Path,
    staging_dir: Path,
    relaunch_ui: bool = False,
    wait_pid: Optional[int] = None,
) -> Path:
    """Writes and launches the detached PowerShell script to swap files after this process exits."""
    update_root = get_app_update_dir()
    run_id = uuid.uuid4().hex[:8]
    backup_dir = update_root / f"backup_{run_id}"
    script_path = update_root / f"apply_update_{run_id}.ps1"
    log_path = get_app_tmp_dir() / "app_update.log"

    content = build_apply_script_content(
        payload_dir=payload_dir,
        target_dir=target_dir,
        backup_dir=backup_dir,
        staging_dir=staging_dir,
        log_path=log_path,
        wait_pid=wait_pid if wait_pid is not None else os.getpid(),
        relaunch_ui=relaunch_ui,
    )
    script_path.write_text(content, encoding="utf-8-sig")

    if sys.platform == "win32":
        # NEVER combine CREATE_NO_WINDOW (0x08000000) with DETACHED_PROCESS (0x00000008):
        # console apps like powershell.exe silently exit with rc=0 without running the script.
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
            cwd=str(update_root),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
            close_fds=True,
        )
    return script_path


def prepare_app_update(
    proxy_url: Optional[str] = None,
    store: Optional[RegistryStore] = None,
    force: bool = False,
    allow_dev_overwrite: bool = False,
    progress_cb: Optional[Callable[[str, str], None]] = None,
    api_url: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Checks GitHub Releases, downloads and verifies the portable zip, extracts and validates it,
    and returns staged paths ready for apply_staged_update().
    Does NOT spawn the swap script or restart the process yet, so the caller can re-check
    active downloads right before applying.
    """
    def _emit(stage: str, msg: str) -> None:
        if callable(progress_cb):
            try:
                progress_cb(stage, msg)
            except Exception:
                pass

    reg = store or get_registry_store()
    target_dir = get_project_root()

    with _UPDATE_LOCK:
        _emit("checking", "Проверка нового релиза на GitHub...")
        chk = check_for_app_update(proxy_url=proxy_url, store=reg, api_url=api_url, fetch_checksum=False)
        release: Optional[AppRelease] = chk.get("release")

        if release is None:
            return {
                "success": True,
                "updated": False,
                "ready_to_apply": False,
                "version": APP_VERSION,
                "message": "Опубликованных релизов на GitHub пока нет",
                "state": chk["state"],
            }

        if not force and not chk.get("update_available"):
            return {
                "success": True,
                "updated": False,
                "ready_to_apply": False,
                "version": APP_VERSION,
                "message": f"Установлена актуальная версия v{APP_VERSION}",
                "state": chk["state"],
            }

        if not allow_dev_overwrite and is_dev_checkout(target_dir):
            return {
                "success": False,
                "updated": False,
                "ready_to_apply": False,
                "version": release.version,
                "error": "Обнаружен git-репозиторий (.git) — автообновление отключено в dev-режиме",
                "state": chk["state"],
            }

        update_root = get_app_update_dir()
        staging_name = f"staging_{release.version}_{uuid.uuid4().hex[:6]}"
        staging_dir = update_root / staging_name
        cleanup_old_staging(update_root=update_root, keep_name=staging_name)
        staging_dir.mkdir(parents=True, exist_ok=True)
        zip_path = staging_dir / release.asset_name

        _emit("downloading", f"Скачивание v{release.version} ({release.asset_name})...")
        last_pct = {"val": -1}

        def _on_dl_progress(done: int, total: int) -> None:
            if total > 0:
                pct = int(done * 100 / total)
                if pct != last_pct["val"] and (pct % 5 == 0 or pct == 100):
                    last_pct["val"] = pct
                    mb_done = done / (1024 * 1024)
                    mb_tot = total / (1024 * 1024)
                    _emit("downloading", f"Скачивание v{release.version}: {mb_done:.1f} / {mb_tot:.1f} МБ ({pct}%)")

        try:
            digest = download_release_asset(
                release=release,
                dest_path=zip_path,
                proxy_url=proxy_url,
                progress_cb=_on_dl_progress,
            )
            _emit("extracting", f"Распаковка и проверка архива v{release.version}...")
            payload_dir = extract_and_validate_portable_zip(zip_path, staging_dir / "extracted")
        except Exception:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise

        return {
            "success": True,
            "updated": True,
            "ready_to_apply": True,
            "version": release.version,
            "sha256": digest,
            "staging_dir": str(staging_dir),
            "payload_dir": str(payload_dir),
            "target_dir": str(target_dir),
            "message": f"Обновление v{release.version} загружено и готово к установке",
            "state": get_app_update_state(store=reg),
        }
