# -*- coding: utf-8 -*-
"""
core/config.py
Centralized application configuration backed strictly by Windows Registry
(HKCU\\Software\\yt-dlp-wrapper\\Settings and \\Proxy\\DirectServices).
Zero config.json files on disk. YouTube & YouTube Music only.
"""

from __future__ import annotations

import os
import re
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.registry_store import RegistryStore, get_registry_store

_CONFIG_LOCK = threading.RLock()

SUPPORTED_VIDEO_CONTAINERS: List[str] = ["mp4", "mkv", "mov", "avi", "webm"]
AUTO_CLOSE_MAX_SECONDS: int = 30
AUTO_CLOSE_QUICK_CYCLE: List[str] = ["immediate", "2", "5", "10", "never"]

MP3_QUALITY_ORDER: List[str] = ["best", "good", "low"]
MP3_QUALITY_PRESETS: Dict[str, Dict[str, Any]] = {
    "best": {"vbr_q": "0", "comp": "3", "cutoff": 20000, "est_kbps": 250, "label": "best"},
    "good": {"vbr_q": "2", "comp": "5", "cutoff": 19500, "est_kbps": 195, "label": "good"},
    "low":  {"vbr_q": "4", "comp": "7", "cutoff": 18000, "est_kbps": 160, "label": "low"},
}


def normalize_mp3_quality(value: Any) -> str:
    """Normalizes mp3_quality setting (including legacy 320/256/192 values) to 'best', 'good', or 'low'."""
    if value is None:
        return "best"
    raw = str(value).strip().lower()
    if raw in MP3_QUALITY_PRESETS:
        return raw
    try:
        num = float(raw.rstrip("k"))
    except ValueError:
        return "best"
    if num <= 10.0:
        if num <= 1.0:
            return "best"
        if num <= 3.0:
            return "good"
        return "low"
    if num >= 280.0:
        return "best"
    if num >= 210.0:
        return "good"
    return "low"


def get_mp3_preset(value: Any = None) -> Dict[str, Any]:
    """Returns MP3 preset dict ({vbr_q, comp, cutoff, est_kbps, label})."""
    return dict(MP3_QUALITY_PRESETS[normalize_mp3_quality(value)])


def get_mp3_lame_args(quality: Any = "best", cutoff_hz: Optional[int] = None) -> List[str]:
    """Builds libmp3lame encoder flags for the given MP3 preset ('best'/'good'/'low') and optional spectral cutoff."""
    preset = get_mp3_preset(quality)
    effective_cutoff = preset["cutoff"]
    if cutoff_hz is not None and cutoff_hz > 0:
        # Never cut below 12 kHz and never exceed the preset ceiling (prevents wasting bits on low VBR)
        effective_cutoff = max(12000, min(int(cutoff_hz), int(preset["cutoff"])))
    return [
        "-acodec", "libmp3lame",
        "-q:a", str(preset["vbr_q"]),
        "-compression_level", str(preset["comp"]),
        "-cutoff", str(effective_cutoff),
    ]


def normalize_auto_close_value(value: Any) -> str:
    """Normalizes auto-close setting to 'immediate', '1'..'30', or 'never'."""
    if value is None:
        return "never"
    raw = str(value).strip().lower()
    if raw in ("", "never", "off", "false", "none"):
        return "never"
    if raw in ("immediate", "now", "0"):
        return "immediate"
    try:
        sec = int(raw)
    except ValueError:
        return "never"
    if sec <= 0:
        return "immediate"
    if sec <= AUTO_CLOSE_MAX_SECONDS:
        return str(sec)
    return "never"

CONTAINER_AUDIO_CODECS: Dict[str, List[str]] = {
    "mp4": ["aac", "mp3", "opus", "flac", "alac", "ac3", "eac3", "copy"],
    "mkv": ["opus", "aac", "mp3", "flac", "wav", "alac", "ac3", "eac3", "vorbis", "copy"],
    "mov": ["aac", "alac", "mp3", "wav", "flac", "ac3", "eac3", "copy"],
    "avi": ["mp3", "wav", "ac3", "aac", "copy"],
    "webm": ["opus", "vorbis", "copy"],
}

DEFAULT_VIDEO_AUDIO_CODECS: Dict[str, str] = {
    "mp4": "aac",
    "mkv": "opus",
    "mov": "aac",
    "avi": "mp3",
    "webm": "opus",
}

DEFAULT_SUBSCRIPTION_URL = "https://github.com/Au1rxx/free-vpn-subscriptions/raw/main/output/clash.yaml"

PROXY_FILTER_LATENCY_CYCLE: List[int] = [500, 800, 1000, 1500, 2000, 3000]
PROXY_FILTER_MIN_LATENCY_MS: int = 200
PROXY_FILTER_MAX_LATENCY_MS: int = 5000

DEFAULT_PROXY_FILTERS: Dict[str, Any] = {
    "check_yt_ping": True,
    "check_ytm_ping": True,
    "exclude_host_country": True,
    "max_latency_ms": 1500,
    "measure_speed": True,
    "check_ytm_next": False,
    "check_ytm_song": False,
    "check_ytm_videoplayback": False,
    "check_ytm_region": False,
    "check_ytm_browse": False,
}

PROXY_FILTER_PRESETS: Dict[str, Dict[str, Any]] = {
    "base": {
        "check_yt_ping": True,
        "check_ytm_ping": True,
        "exclude_host_country": True,
        "max_latency_ms": 1500,
        "measure_speed": True,
        "check_ytm_next": False,
        "check_ytm_song": False,
        "check_ytm_videoplayback": False,
        "check_ytm_region": False,
        "check_ytm_browse": False,
    },
    "ytm403": {
        "check_yt_ping": True,
        "check_ytm_ping": True,
        "exclude_host_country": True,
        "max_latency_ms": 1500,
        "measure_speed": True,
        "check_ytm_next": True,
        "check_ytm_song": False,
        "check_ytm_videoplayback": True,
        "check_ytm_region": True,
        "check_ytm_browse": True,
    },
    "strict": {
        "check_yt_ping": True,
        "check_ytm_ping": True,
        "exclude_host_country": True,
        "max_latency_ms": 1500,
        "measure_speed": True,
        "check_ytm_next": True,
        "check_ytm_song": True,
        "check_ytm_videoplayback": True,
        "check_ytm_region": True,
        "check_ytm_browse": True,
    },
}


def normalize_proxy_filters(raw: Any) -> Dict[str, Any]:
    """Normalizes proxy node selection filters with safe bounds and at least one base ping check."""
    merged: Dict[str, Any] = dict(DEFAULT_PROXY_FILTERS)
    if isinstance(raw, dict):
        for key in (
            "check_yt_ping",
            "check_ytm_ping",
            "exclude_host_country",
            "measure_speed",
            "check_ytm_next",
            "check_ytm_song",
            "check_ytm_videoplayback",
            "check_ytm_region",
            "check_ytm_browse",
        ):
            if key in raw:
                merged[key] = bool(raw[key])
        if "max_latency_ms" in raw:
            try:
                lat = int(raw["max_latency_ms"])
            except (TypeError, ValueError):
                lat = DEFAULT_PROXY_FILTERS["max_latency_ms"]
            merged["max_latency_ms"] = max(PROXY_FILTER_MIN_LATENCY_MS, min(PROXY_FILTER_MAX_LATENCY_MS, lat))
    if not merged["check_yt_ping"] and not merged["check_ytm_ping"]:
        merged["check_yt_ping"] = True
    return merged

DEFAULT_CONFIG: Dict[str, Any] = {
    # 1. Post-processing
    "embed_thumbnail": True,
    "crop_music_cover": True,
    "embed_metadata": True,
    "download_subs": False,
    "sub_langs": ["ru", "en"],

    # 2. Download & formats
    "default_video_format": "mp4",
    "video_audio_codecs": dict(DEFAULT_VIDEO_AUDIO_CODECS),
    "default_audio_format": "opus",
    "mp3_quality": "best",
    "filename_template": "%(artist,uploader)s - %(title)s.%(ext)s",
    "filename_template_audio": "%(artist,uploader)s - %(title)s.%(ext)s",
    "filename_template_video": "%(artist,uploader)s - %(title)s.%(ext)s",
    "continue_download": True,
    "no_overwrites": True,
    "copy_to_clipboard_after_download": False,
    "auto_close_after_download": "never",  # "immediate" | "1".."30" | "never"
    "concurrent_fragments": 5,
    "http_chunk_size_mb": 10,

    # 3. Working directory & last output
    "last_directory": "",
    "last_downloaded_file": "",
    "quick_folders": [],

    # 4. Proxy settings (synced with \Proxy)
    "proxy_enabled": True,
    "proxy_source_type": "url",  # "url" | "custom"
    "proxy_subscription_url": DEFAULT_SUBSCRIPTION_URL,
    "proxy_shared_port_enabled": False,
    "proxy_shared_port": 10808,
    "direct_services": {
        "youtube": False,
        "youtube_music": False,
    },
    "proxy_filters": dict(DEFAULT_PROXY_FILTERS),

    # 5. Windows integration & updates
    "context_menu_enabled": False,
    "autostart_enabled": False,
    "ytdlp_auto_update": True,
    "app_auto_update": True,

    # 6. Diagnostics
    "verbose": False,
}

# Mapping: python config key -> (registry section, registry value name, type)
_SETTINGS_SCHEMA = {
    "embed_thumbnail": ("Settings", "EmbedThumbnail", "bool"),
    "crop_music_cover": ("Settings", "CropMusicCover", "bool"),
    "embed_metadata": ("Settings", "EmbedMetadata", "bool"),
    "download_subs": ("Settings", "DownloadSubs", "bool"),
    "sub_langs": ("Settings", "SubLangs", "json"),
    "default_video_format": ("Settings", "DefaultVideoFormat", "str"),
    "video_audio_codecs": ("Settings", "VideoAudioCodecs", "json"),
    "default_audio_format": ("Settings", "DefaultAudioFormat", "str"),
    "mp3_quality": ("Settings", "Mp3Quality", "str"),
    "filename_template_audio": ("Settings", "FilenameTemplateAudio", "str"),
    "filename_template_video": ("Settings", "FilenameTemplateVideo", "str"),
    "continue_download": ("Settings", "ContinueDownload", "bool"),
    "no_overwrites": ("Settings", "NoOverwrites", "bool"),
    "copy_to_clipboard_after_download": ("Settings", "CopyToClipboardAfterDownload", "bool"),
    "auto_close_after_download": ("Settings", "AutoCloseAfterDownload", "str"),
    "concurrent_fragments": ("Settings", "ConcurrentFragments", "int"),
    "http_chunk_size_mb": ("Settings", "HttpChunkSizeMb", "int"),
    "last_directory": ("Settings", "LastDirectory", "str"),
    "last_downloaded_file": ("Settings", "LastDownloadedFile", "str"),
    "quick_folders": ("Settings", "QuickFolders", "json"),
    "context_menu_enabled": ("Settings", "ContextMenuEnabled", "bool"),
    "autostart_enabled": ("Settings", "AutostartEnabled", "bool"),
    "ytdlp_auto_update": ("Settings", "YtdlpAutoUpdate", "bool"),
    "app_auto_update": ("Settings", "AppAutoUpdate", "bool"),
    "verbose": ("Settings", "Verbose", "bool"),
    "proxy_enabled": ("Proxy", "Enabled", "bool"),
    "proxy_source_type": ("Proxy", "SourceType", "str"),
    "proxy_subscription_url": ("Proxy", "SubscriptionUrl", "str"),
    "proxy_shared_port_enabled": ("Proxy", "SharedPortEnabled", "bool"),
    "proxy_shared_port": ("Proxy", "SharedPort", "int"),
    "direct_services": ("Proxy", "DirectServices", "json"),
    "proxy_filters": ("Proxy", "NodeFilters", "json"),
}


def normalize_service_name(service: str) -> str:
    """Normalizes service identifier to 'youtube', 'youtube_music', or 'other'."""
    s = (service or "").lower().strip()
    if s in ("yt", "youtube", "youtube_video"):
        return "youtube"
    if s in ("ytm", "youtube_music", "music"):
        return "youtube_music"
    return "other"


def get_video_audio_codec(config: Optional[Dict[str, Any]] = None, container: Optional[str] = None) -> str:
    if config is None:
        config = load_app_config()
    c = str(container or config.get("default_video_format") or "mp4").lower().strip(".")
    codecs_map = config.get("video_audio_codecs")
    if isinstance(codecs_map, dict) and c in codecs_map:
        val = str(codecs_map[c]).lower().strip(".")
        allowed = CONTAINER_AUDIO_CODECS.get(c, ["copy"])
        if val in allowed:
            return val
    return DEFAULT_VIDEO_AUDIO_CODECS.get(c, "aac" if c == "mp4" else "opus")


def set_video_audio_codec(
    codec: str,
    container: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if config is None:
        config = load_app_config()
    c = str(container or config.get("default_video_format") or "mp4").lower().strip(".")
    if "video_audio_codecs" not in config or not isinstance(config["video_audio_codecs"], dict):
        config["video_audio_codecs"] = dict(DEFAULT_VIDEO_AUDIO_CODECS)
    clean_codec = str(codec).lower().strip(".")
    allowed = CONTAINER_AUDIO_CODECS.get(c, ["copy"])
    if clean_codec in allowed:
        config["video_audio_codecs"][c] = clean_codec
    return config


def get_ffmpeg_audio_args(codec: str, mp3_quality: Optional[str] = "best") -> List[str]:
    c = (codec or "copy").lower().strip(".")
    if c == "copy":
        return ["-c:a", "copy"]
    if c == "aac":
        return ["-c:a", "aac", "-b:a", "256k"]
    if c == "mp3":
        raw = str(mp3_quality or "best").strip().lower()
        if raw.isdigit() and int(raw) > 10:
            return ["-c:a", "libmp3lame", "-b:a", f"{raw}k"]
        preset = get_mp3_preset(raw)
        return [
            "-c:a", "libmp3lame",
            "-q:a", str(preset["vbr_q"]),
            "-compression_level", str(preset["comp"]),
            "-cutoff", str(preset["cutoff"]),
        ]
    if c == "opus":
        return ["-c:a", "libopus", "-b:a", "160k"]
    if c == "flac":
        return ["-c:a", "flac"]
    if c == "wav":
        return ["-c:a", "pcm_s16le"]
    if c == "ac3":
        return ["-c:a", "ac3", "-b:a", "384k"]
    if c == "eac3":
        return ["-c:a", "eac3", "-b:a", "448k"]
    if c == "alac":
        return ["-c:a", "alac"]
    if c == "vorbis":
        return ["-c:a", "libvorbis", "-b:a", "192k"]
    return ["-c:a", c]


def is_direct_allowed_for_service(service: str, config: Optional[Dict[str, Any]] = None) -> bool:
    if config is None:
        config = load_app_config()
    d_services = config.get("direct_services")
    if not isinstance(d_services, dict):
        d_services = DEFAULT_CONFIG["direct_services"]
    s = normalize_service_name(service)
    if s == "other":
        return True
    return bool(d_services.get(s, False))


def set_direct_allowed_for_service(
    service: str,
    allowed: bool,
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if config is None:
        config = load_app_config()
    s = normalize_service_name(service)
    d_services = dict(DEFAULT_CONFIG["direct_services"])
    if isinstance(config.get("direct_services"), dict):
        for k in ("youtube", "youtube_music"):
            if k in config["direct_services"]:
                d_services[k] = bool(config["direct_services"][k])
    if s in ("youtube", "youtube_music"):
        d_services[s] = bool(allowed)
    config["direct_services"] = d_services
    return config


_WIN_INVALID_PART_CHARS_RE = re.compile(r'[<>:"|?*\x00-\x1f]')
_WIN_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})
MAX_QUICK_FOLDERS: int = 12


def format_quick_folder_name(path_str: str) -> str:
    """
    Returns display label for a quick folder pill:
    - Extracts folder leaf name (or drive like 'C:' for root paths).
    - If longer than 14 characters, truncates middle: first 6 + '...' + last 6.
      Example: 'ultralongfolderdownloads' -> 'ultral...nloads'.
    """
    raw = str(path_str or "").strip().rstrip("\\/")
    if not raw:
        return "folder"
    p = Path(raw)
    name = p.name.strip()
    if not name:
        # Drive root such as 'C:' or 'D:'
        name = (p.drive or raw).rstrip("\\/")
    if len(name) > 14:
        return f"{name[:6]}...{name[-6:]}"
    return name


def validate_quick_folder_path(raw_path: str) -> Tuple[bool, Optional[Path], str]:
    """
    Strictly validates a user-entered directory path for Quick Folders on Windows.
    Returns (ok, resolved_path, error_message).
    """
    if raw_path is None:
        return False, None, "Путь не указан"
    cleaned = str(raw_path).strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ('"', "'"):
        cleaned = cleaned[1:-1].strip()
    if not cleaned:
        return False, None, "Введите путь к папке"
    if len(cleaned) > 248:
        return False, None, "Слишком длинный путь (макс. 248 символов)"
    if any(ord(ch) < 32 for ch in cleaned):
        return False, None, "Путь содержит недопустимые управляющие символы"

    # Reject raw network UNC shares or broken forward-only relative paths
    if cleaned.startswith(("\\\\", "//")):
        return False, None, "Сетевые UNC-пути не поддерживаются"

    expanded = os.path.expandvars(os.path.expanduser(cleaned)).strip()
    # Reject unexpanded %VAR% tokens that failed to resolve
    if "%" in expanded and re.search(r"%[^%]+%", expanded):
        return False, None, "Неизвестная переменная окружения в пути"

    norm_str = expanded.replace("/", "\\")
    if not re.match(r"^[A-Za-z]:(?:\\|$)", norm_str):
        return False, None, "Укажите полный путь с буквой диска (например, C:\\Users\\...)"

    drive = norm_str[:2].upper()
    rest = norm_str[2:].lstrip("\\")
    parts = [seg for seg in rest.split("\\") if seg]
    for seg in parts:
        if seg in (".", ".."):
            return False, None, "Путь не должен содержать '.' или '..'"
        if _WIN_INVALID_PART_CHARS_RE.search(seg):
            return False, None, f"Недопустимые символы в имени папки: {seg}"
        if seg.endswith((" ", ".")):
            return False, None, f"Имя папки не может оканчиваться точкой или пробелом: {seg}"
        stem = seg.split(".", 1)[0].upper()
        if stem in _WIN_RESERVED_NAMES:
            return False, None, f"Зарезервированное системное имя Windows: {seg}"

    drive_root = Path(f"{drive}\\")
    if os.name == "nt" and not drive_root.exists():
        return False, None, f"Диск {drive}\\ не найден"

    target = drive_root.joinpath(*parts) if parts else drive_root
    try:
        resolved = target.resolve(strict=False)
    except Exception as e:
        return False, None, f"Некорректный путь: {e}"

    if resolved.exists() and not resolved.is_dir():
        return False, None, "Указанный путь ведёт к файлу, а не к папке"

    return True, resolved, ""


def normalize_quick_folders(raw: Any) -> List[str]:
    """Deduplicates and sanitizes quick folder paths from Registry."""
    if not isinstance(raw, list):
        return []
    out: List[str] = []
    seen = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        ok, resolved, _ = validate_quick_folder_path(item)
        if not ok or resolved is None:
            continue
        s = str(resolved)
        key = s.lower() if os.name == "nt" else s
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
        if len(out) >= MAX_QUICK_FOLDERS:
            break
    return out


def load_app_config(store: Optional[RegistryStore] = None) -> Dict[str, Any]:
    """Loads full configuration from Windows Registry merged over DEFAULT_CONFIG."""
    reg = store or get_registry_store()
    with _CONFIG_LOCK:
        cfg: Dict[str, Any] = dict(DEFAULT_CONFIG)
        cfg["video_audio_codecs"] = dict(DEFAULT_VIDEO_AUDIO_CODECS)
        cfg["direct_services"] = dict(DEFAULT_CONFIG["direct_services"])
        cfg["proxy_filters"] = dict(DEFAULT_PROXY_FILTERS)
        cfg["sub_langs"] = list(DEFAULT_CONFIG["sub_langs"])
        cfg["quick_folders"] = []

        for key, (section, reg_name, kind) in _SETTINGS_SCHEMA.items():
            if not reg.has_value(section, reg_name):
                continue
            if kind == "bool":
                cfg[key] = reg.get_bool(section, reg_name, bool(DEFAULT_CONFIG[key]))
            elif kind == "int":
                cfg[key] = reg.get_int(section, reg_name, int(DEFAULT_CONFIG[key]))
            elif kind == "str":
                cfg[key] = reg.get_str(section, reg_name, str(DEFAULT_CONFIG[key]))
            elif kind == "json":
                val = reg.get_json(section, reg_name)
                if key == "video_audio_codecs" and isinstance(val, dict):
                    merged = dict(DEFAULT_VIDEO_AUDIO_CODECS)
                    merged.update(val)
                    cfg[key] = merged
                elif key == "direct_services" and isinstance(val, dict):
                    cfg[key] = {
                        "youtube": bool(val.get("youtube", False)),
                        "youtube_music": bool(val.get("youtube_music", False)),
                    }
                elif key == "proxy_filters" and isinstance(val, dict):
                    cfg[key] = normalize_proxy_filters(val)
                elif key == "sub_langs" and isinstance(val, list):
                    langs = [str(x).strip().lower() for x in val if str(x).strip()]
                    if langs:
                        cfg[key] = langs
                elif key == "quick_folders":
                    cfg[key] = normalize_quick_folders(val)

        if cfg.get("proxy_source_type") not in ("url", "custom"):
            cfg["proxy_source_type"] = "url"
        if not cfg.get("proxy_subscription_url"):
            cfg["proxy_subscription_url"] = DEFAULT_SUBSCRIPTION_URL
        if str(cfg.get("default_audio_format") or "").lower().strip(".") == "aac":
            cfg["default_audio_format"] = "m4a"
        cfg["auto_close_after_download"] = normalize_auto_close_value(cfg.get("auto_close_after_download"))

        return cfg


def save_app_config(updates: Dict[str, Any], store: Optional[RegistryStore] = None) -> bool:
    """Persists specified config keys to Windows Registry."""
    reg = store or get_registry_store()
    with _CONFIG_LOCK:
        for key, val in updates.items():
            if key not in _SETTINGS_SCHEMA:
                continue
            section, reg_name, kind = _SETTINGS_SCHEMA[key]
            if kind == "bool":
                reg.set_bool(section, reg_name, bool(val))
            elif kind == "int":
                reg.set_int(section, reg_name, int(val))
            elif kind == "str":
                if key == "auto_close_after_download":
                    val = normalize_auto_close_value(val)
                elif key == "default_audio_format" and str(val or "").lower().strip(".") == "aac":
                    val = "m4a"
                reg.set_str(section, reg_name, "" if val is None else str(val))
            elif kind == "json":
                if key == "direct_services" and isinstance(val, dict):
                    clean_ds = {
                        "youtube": bool(val.get("youtube", False)),
                        "youtube_music": bool(val.get("youtube_music", False)),
                    }
                    reg.set_json(section, reg_name, clean_ds)
                elif key == "video_audio_codecs" and isinstance(val, dict):
                    merged = dict(DEFAULT_VIDEO_AUDIO_CODECS)
                    merged.update(val)
                    reg.set_json(section, reg_name, merged)
                elif key == "proxy_filters" and isinstance(val, dict):
                    reg.set_json(section, reg_name, normalize_proxy_filters(val))
                elif key == "quick_folders":
                    reg.set_json(section, reg_name, normalize_quick_folders(val))
                else:
                    reg.set_json(section, reg_name, val)
        return True
