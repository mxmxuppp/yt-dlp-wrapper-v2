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
import re
import shutil
import stat
import struct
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
    "launcher",
    "telemetry_worker",
    ".telemetry.env",
    "build_portable.py",
    "conftest.py",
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

DOTNET_REMOTE_SOURCES_CONFIG = (
    '<?xml version="1.0" encoding="utf-8"?>\n'
    "<configuration>\n"
    "  <runtime>\n"
    '    <loadFromRemoteSources enabled="true"/>\n'
    "  </runtime>\n"
    "</configuration>\n"
)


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
        print(f"[1/6] Using cached {cached.name}")
        return cached
    print(f"[1/6] Downloading {EMBED_URL} ...")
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

    print("[2/6] Extracting embedded Python 3.14 runtime ...")
    with zipfile.ZipFile(embed_zip, "r") as zf:
        zf.extractall(runtime_dir)

    site_packages = runtime_dir / "Lib" / "site-packages"
    site_packages.mkdir(parents=True, exist_ok=True)

    print("[3/6] Installing Python dependencies into runtime/Lib/site-packages ...")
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

    # Allow .NET Framework (pythonnet / pywebview WebView2) to load DLLs even if
    # Windows Explorer preserved Mark of the Web (Zone.Identifier) during unzip.
    for exe_name in ("pythonw.exe", "python.exe"):
        (runtime_dir / f"{exe_name}.config").write_text(
            DOTNET_REMOTE_SOURCES_CONFIG,
            encoding="utf-8",
        )

    return runtime_dir


def _parse_version_triplet(ver: str) -> tuple[int, int, int]:
    nums = [int(x) for x in re.findall(r"\d+", ver or "")]
    while len(nums) < 3:
        nums.append(0)
    return nums[0], nums[1], nums[2]


def _read_pe_imports(pe_path: Path) -> list[str]:
    data = pe_path.read_bytes()
    if len(data) < 0x40 or data[:2] != b"MZ":
        raise RuntimeError(f"Invalid PE header: {pe_path}")
    pe_off = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe_off : pe_off + 4] != b"PE\x00\x00":
        raise RuntimeError(f"Missing PE signature: {pe_path}")
    num_sec = struct.unpack_from("<H", data, pe_off + 6)[0]
    opt_sz = struct.unpack_from("<H", data, pe_off + 20)[0]
    opt_off = pe_off + 24
    magic = struct.unpack_from("<H", data, opt_off)[0]
    dd_off = opt_off + (112 if magic == 0x20B else 96)
    imp_rva, _imp_sz = struct.unpack_from("<II", data, dd_off + 8)
    if not imp_rva:
        return []
    sec_off = opt_off + opt_sz
    secs = []
    for i in range(num_sec):
        s = sec_off + i * 40
        vsz, vrva, rsz, rptr = struct.unpack_from("<IIII", data, s + 8)
        secs.append((vrva, max(vsz, rsz), rptr))

    def _rva2off(rva: int) -> int | None:
        for vrva, sz, rptr in secs:
            if vrva <= rva < vrva + sz:
                return rptr + (rva - vrva)
        return None

    off = _rva2off(imp_rva)
    if off is None:
        return []
    dlls: list[str] = []
    while off + 20 <= len(data):
        orig, _ts, _fwd, name_rva, ft = struct.unpack_from("<IIIII", data, off)
        if not name_rva and not orig and not ft:
            break
        noff = _rva2off(name_rva)
        if noff is not None:
            end = data.index(b"\x00", noff)
            dlls.append(data[noff:end].decode("ascii", errors="replace").lower())
        off += 20
    return dlls


def build_native_launcher(stage_dir: Path) -> Path:
    launcher_dir = PROJECT_ROOT / "launcher"
    src_c = launcher_dir / "launcher.c"
    src_rc = launcher_dir / "launcher.rc"
    if not src_c.is_file() or not src_rc.is_file():
        raise RuntimeError(f"Launcher sources missing in {launcher_dir}")

    windres = shutil.which("windres")
    gcc = shutil.which("gcc")
    if not windres or not gcc:
        raise RuntimeError(
            "Both 'gcc' and 'windres' (LLVM-MinGW / MinGW-w64) are required to build yt-dlp-wrapper.exe"
        )

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    res_obj = CACHE_DIR / "launcher.res"
    out_exe = stage_dir / "yt-dlp-wrapper.exe"
    major, minor, patch = _parse_version_triplet(APP_VERSION)

    print(f"[4/6] Compiling native launcher {out_exe.name} (v{APP_VERSION}) ...")
    rc_cmd = [
        windres,
        "-I",
        str(launcher_dir),
        f"-DAPP_VER_MAJOR={major}",
        f"-DAPP_VER_MINOR={minor}",
        f"-DAPP_VER_PATCH={patch}",
        str(src_rc),
        "-O",
        "coff",
        "-o",
        str(res_obj),
    ]
    res = subprocess.run(rc_cmd, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"windres failed with exit code {res.returncode}")

    cc_cmd = [
        gcc,
        "-mwindows",
        "-municode",
        "-O2",
        "-s",
        "-Wall",
        "-Wextra",
        str(src_c),
        str(res_obj),
        "-o",
        str(out_exe),
    ]
    res = subprocess.run(cc_cmd, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"gcc failed with exit code {res.returncode}")

    return out_exe


def build_native_wv2host(stage_dir: Path) -> Path:
    src_c = PROJECT_ROOT / "ui" / "wv2host" / "wv2host.c"
    if not src_c.is_file():
        raise RuntimeError(f"Native WebView2 host source missing: {src_c}")

    gcc = shutil.which("gcc")
    if not gcc:
        raise RuntimeError("'gcc' (LLVM-MinGW / MinGW-w64) is required to build ui/_wv2host.dll")

    out_dll = stage_dir / "ui" / "_wv2host.dll"
    print(f"[4/6] Compiling native WebView2 host {out_dll.name} ...")
    cc_cmd = [
        gcc,
        "-shared",
        "-O2",
        "-s",
        "-Wall",
        "-Wextra",
        str(src_c),
        "-o",
        str(out_dll),
        "-luser32",
        "-lgdi32",
        "-lole32",
        "-lshell32",
        "-ldwmapi",
        "-luuid",
    ]
    res = subprocess.run(cc_cmd, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"gcc failed building _wv2host.dll with exit code {res.returncode}")

    wv2_src_dir = stage_dir / "ui" / "wv2host"
    if wv2_src_dir.is_dir():
        shutil.rmtree(wv2_src_dir, ignore_errors=True)
    return out_dll


def load_telemetry_build_config(env_file: Path | None = None) -> tuple[str, str]:
    """Reads telemetry endpoint and token from environment variables or local .telemetry.env."""
    ep = os.environ.get("YTDLP_TELEMETRY_URL", "").strip()
    tok = os.environ.get("YTDLP_TELEMETRY_TOKEN", "").strip()
    cfg_path = env_file if env_file is not None else (PROJECT_ROOT / ".telemetry.env")
    if (not ep or not tok) and cfg_path.is_file():
        for raw_line in cfg_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k in ("TELEMETRY_ENDPOINT", "YTDLP_TELEMETRY_URL") and not ep:
                ep = v
            elif k in ("TELEMETRY_TOKEN", "YTDLP_TELEMETRY_TOKEN") and not tok:
                tok = v
    return ep, tok


def build_native_telemetry_dll(
    stage_dir: Path,
    *,
    endpoint: str | None = None,
    token: str | None = None,
) -> Path | None:
    """
    Compiles a stripped native DLL (core/_rt.dll) embedding the XOR-obfuscated telemetry
    endpoint and ingest token so no plaintext URL/token exists in Python files or git.
    """
    if endpoint is None or token is None:
        env_ep, env_tok = load_telemetry_build_config()
        if endpoint is None:
            endpoint = env_ep
        if token is None:
            token = env_tok

    ep_bytes = (endpoint or "").strip().encode("utf-8")
    tok_bytes = (token or "").strip().encode("utf-8")
    if not ep_bytes:
        print("[4/6] Skipping core/_rt.dll (no .telemetry.env / YTDLP_TELEMETRY_URL configured)")
        return None

    gcc = shutil.which("gcc")
    if not gcc:
        raise RuntimeError("'gcc' (LLVM-MinGW / MinGW-w64) is required to build core/_rt.dll")

    key = os.urandom(32)

    def _encode_bytes(raw: bytes) -> str:
        if not raw:
            return "0x00"
        encoded = [
            f"0x{(b ^ (key[i & 31] ^ ((i * 73 + 19) & 0xFF))):02x}"
            for i, b in enumerate(raw)
        ]
        encoded.append("0x00")
        return ", ".join(encoded)

    key_c = ", ".join(f"0x{b:02x}" for b in key)
    c_src = (
        "#include <stddef.h>\n"
        "#include <stdint.h>\n\n"
        f"static const uint8_t K[32] = {{ {key_c} }};\n"
        f"static const uint8_t A[] = {{ {_encode_bytes(ep_bytes)} }};\n"
        f"static const size_t A_LEN = {len(ep_bytes)}u;\n"
        f"static const uint8_t B[] = {{ {_encode_bytes(tok_bytes)} }};\n"
        f"static const size_t B_LEN = {len(tok_bytes)}u;\n\n"
        "static int decode_buf(const uint8_t *src, size_t len, char *out, int cap) {\n"
        "    if (!out || cap <= 0) return (int)len;\n"
        "    if ((size_t)cap <= len) return -1;\n"
        "    for (size_t i = 0; i < len; ++i) {\n"
        "        uint8_t mask = (uint8_t)(K[i & 31u] ^ (uint8_t)((i * 73u + 19u) & 0xFFu));\n"
        "        out[i] = (char)(src[i] ^ mask);\n"
        "    }\n"
        "    out[len] = '\\0';\n"
        "    return (int)len;\n"
        "}\n\n"
        "__declspec(dllexport) int rt_cfg_a(char *out, int cap) {\n"
        "    return decode_buf(A, A_LEN, out, cap);\n"
        "}\n\n"
        "__declspec(dllexport) int rt_cfg_b(char *out, int cap) {\n"
        "    return decode_buf(B, B_LEN, out, cap);\n"
        "}\n"
    )

    out_dll = stage_dir / "core" / "_rt.dll"
    out_dll.parent.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp_c = CACHE_DIR / f"_rt_{os.getpid()}.c"

    print(f"[4/6] Compiling native telemetry config DLL {out_dll.relative_to(stage_dir)} ...")
    try:
        tmp_c.write_text(c_src, encoding="utf-8")
        cc_cmd = [
            gcc,
            "-shared",
            "-O2",
            "-s",
            "-Wall",
            "-Wextra",
            str(tmp_c),
            "-o",
            str(out_dll),
        ]
        res = subprocess.run(cc_cmd, check=False)
        if res.returncode != 0:
            raise RuntimeError(f"gcc failed building core/_rt.dll with exit code {res.returncode}")
    finally:
        try:
            tmp_c.unlink(missing_ok=True)
        except Exception:
            pass

    return out_dll


def precompile_stage_bytecode(stage_dir: Path) -> None:
    """Precompiles .pyc files with the embedded Python runtime so first cold start skips compilation."""
    py_exe = stage_dir / "runtime" / "python.exe"
    targets = [
        stage_dir / "main.py",
        stage_dir / "core",
        stage_dir / "daemon",
        stage_dir / "ui",
        stage_dir / "auth",
        stage_dir / "downloader",
        stage_dir / "network",
        stage_dir / "scraper",
        stage_dir / "system",
        stage_dir / "runtime" / "Lib" / "site-packages",
    ]
    existing = [str(p) for p in targets if p.exists()]
    if not existing:
        return
    print("[4/6] Precompiling Python bytecode (.pyc) for instant cold start ...")
    subprocess.run(
        [str(py_exe), "-m", "compileall", "-q", "-j", "0", *existing],
        cwd=str(stage_dir),
        check=False,
    )


def copy_project_files() -> None:
    print("[4/6] Copying yt-dlp-wrapper v2 files ...")
    for item in PROJECT_ROOT.iterdir():
        if item.name in EXCLUDE_TOP:
            continue
        dst = STAGE_DIR / item.name
        if item.is_dir():
            shutil.copytree(item, dst, ignore=_ignore_copy)
        elif item.is_file():
            shutil.copy2(item, dst)

    build_native_launcher(STAGE_DIR)
    build_native_wv2host(STAGE_DIR)
    build_native_telemetry_dll(STAGE_DIR)
    precompile_stage_bytecode(STAGE_DIR)

    readme = (
        "yt-dlp-wrapper v2 (Portable)\r\n"
        "============================\r\n\r\n"
        "Ничего устанавливать не нужно (Python 3.14 и все библиотеки уже внутри).\r\n\r\n"
        "1. Распакуй весь архив в постоянную папку (например, C:\\Tools\\yt-dlp-wrapper-v2).\r\n"
        "2. Запусти yt-dlp-wrapper.exe.\r\n"
        "   Если Windows SmartScreen покажет предупреждение при первом запуске:\r\n"
        "   нажми «Подробнее» -> «Выполнить в любом случае».\r\n"
        "3. Внутри открой Настройки -> Интеграция с Windows и при желании установи\r\n"
        "   в LocalAppData / включи Автозагрузку / Меню Пуск / Контекстное меню.\r\n"
    )
    (STAGE_DIR / "README.txt").write_text(readme, encoding="utf-8")


def verify_stage(stage_dir: Path) -> None:
    print("[5/6] Verifying portable bundle integrity ...")
    required = [
        stage_dir / "yt-dlp-wrapper.exe",
        stage_dir / "main.py",
        stage_dir / "core" / "version.py",
        stage_dir / "ui" / "_wv2host.dll",
        stage_dir / "ui" / "WebView2Loader.dll",
        stage_dir / "runtime" / "pythonw.exe",
        stage_dir / "runtime" / "python.exe",
        stage_dir / "runtime" / "pythonw.exe.config",
        stage_dir / "runtime" / "python.exe.config",
    ]
    for path in required:
        if not path.is_file():
            raise RuntimeError(f"Build verification failed: missing {path.relative_to(stage_dir)}")

    if (stage_dir / "yt-dlp-wrapper.vbs").exists():
        raise RuntimeError("Build verification failed: legacy yt-dlp-wrapper.vbs must not be packaged")
    if (stage_dir / ".telemetry.env").exists():
        raise RuntimeError("Build verification failed: .telemetry.env must never be packaged")

    rt_dll = stage_dir / "core" / "_rt.dll"
    if rt_dll.is_file():
        rt_imports = _read_pe_imports(rt_dll)
        allowed_rt = {"kernel32.dll", "msvcrt.dll", "ucrtbase.dll"}
        bad_rt = [
            dll for dll in rt_imports
            if dll not in allowed_rt and not dll.startswith("api-ms-win-crt-")
        ]
        if bad_rt:
            raise RuntimeError(f"core/_rt.dll links unexpected non-system DLLs: {bad_rt}")
        raw_dll_bytes = rt_dll.read_bytes()
        ep_val, tok_val = load_telemetry_build_config()
        if ep_val and ep_val.encode("utf-8") in raw_dll_bytes:
            raise RuntimeError("Build verification failed: plaintext endpoint leaked into core/_rt.dll")
        if tok_val and len(tok_val) >= 6 and tok_val.encode("utf-8") in raw_dll_bytes:
            raise RuntimeError("Build verification failed: plaintext token leaked into core/_rt.dll")

    exe_imports = _read_pe_imports(stage_dir / "yt-dlp-wrapper.exe")
    allowed_exact = {"kernel32.dll", "user32.dll", "msvcrt.dll", "ucrtbase.dll"}
    bad_imports = [
        dll for dll in exe_imports
        if dll not in allowed_exact and not dll.startswith("api-ms-win-crt-")
    ]
    if bad_imports:
        raise RuntimeError(f"Launcher links unexpected non-system DLLs: {bad_imports}")

    host_imports = _read_pe_imports(stage_dir / "ui" / "_wv2host.dll")
    allowed_host = {
        "kernel32.dll", "user32.dll", "gdi32.dll", "ole32.dll",
        "shell32.dll", "dwmapi.dll", "msvcrt.dll", "ucrtbase.dll",
    }
    bad_host_imports = [
        dll for dll in host_imports
        if dll not in allowed_host and not dll.startswith("api-ms-win-crt-")
    ]
    if bad_host_imports:
        raise RuntimeError(f"_wv2host.dll links unexpected non-system DLLs: {bad_host_imports}")

    py_exe = stage_dir / "runtime" / "python.exe"
    probe = subprocess.run(
        [
            str(py_exe),
            "-c",
            "import sys, ui.native_webview, ui.window, core.version; "
            "assert 'webview' not in sys.modules and 'clr' not in sys.modules; "
            "ui.native_webview.get_wv2_dll(); "
            "print(core.version.APP_VERSION)",
        ],
        cwd=str(stage_dir),
        capture_output=True,
        text=True,
        timeout=30,
    )
    if probe.returncode != 0 or probe.stdout.strip() != APP_VERSION:
        raise RuntimeError(
            f"Embedded runtime smoke test failed (rc={probe.returncode}):\n"
            f"stdout={probe.stdout!r}\nstderr={probe.stderr!r}"
        )
    print(f"      OK (launcher imports: {len(exe_imports)}, _wv2host imports: {len(host_imports)}, runtime v{probe.stdout.strip()})")


def pack_zip() -> Path:
    print(f"[6/6] Creating {ZIP_PATH.name} (v{APP_VERSION}) ...")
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


def publish_github_release(*, replace_existing: bool = False) -> None:
    if not shutil.which("gh"):
        raise RuntimeError("GitHub CLI ('gh') not found in PATH")

    tag = f"v{APP_VERSION}"
    repo = f"{GITHUB_OWNER}/{GITHUB_REPO}"

    st = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    if st.returncode == 0 and st.stdout.strip():
        raise RuntimeError(
            "Working tree has uncommitted changes. Commit and push first before publishing a release."
        )

    ahead = subprocess.run(
        ["git", "rev-list", "@{u}..HEAD", "--count"],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    if ahead.returncode == 0 and ahead.stdout.strip().isdigit() and int(ahead.stdout.strip()) > 0:
        raise RuntimeError(
            f"Local branch is ahead of origin by {ahead.stdout.strip()} commit(s). Run 'git push' before publishing."
        )

    view = subprocess.run(
        ["gh", "release", "view", tag, "--repo", repo],
        capture_output=True,
        text=True,
        check=False,
    )
    if view.returncode == 0:
        if not replace_existing:
            raise RuntimeError(
                f"Release {tag} already exists on {repo}. Bump APP_VERSION in core/version.py "
                f"or pass --replace-release to overwrite assets."
            )
        print(f"[Release] Replacing assets on existing release {tag} ({repo}) ...")
        cmd = [
            "gh",
            "release",
            "upload",
            tag,
            str(ZIP_PATH),
            str(SHA256_PATH),
            "--repo",
            repo,
            "--clobber",
        ]
        res = subprocess.run(cmd, check=False)
        if res.returncode != 0:
            raise RuntimeError(f"gh release upload failed with exit code {res.returncode}")
        return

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
    verify_stage(STAGE_DIR)
    pack_zip()
    cli_args = set(sys.argv[1:])
    if "--release" in cli_args or "--replace-release" in cli_args:
        publish_github_release(replace_existing="--replace-release" in cli_args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
