# -*- coding: utf-8 -*-
"""
ui/bridge.py
Clean Python <-> JavaScript bridge for WebView2 TUI v2:
- Single shared ScraperPipeline and single shared Downloader (no thread pool leaks).
- Zero local ProxyManager/_libbox or CookieManager: all proxy/cookie ops go through DaemonClient Named Pipe.
- Honest cooperative scraping cancellation via scrape_id + threading.Event.
- Active download status tracking & cancellation.
- Full support for tray/CLI actions (open_settings, mode audio/video, auto_download, shift, open-dir).
- Zero Instagram, zero dead frameless drag/resize code, zero tkinter.
"""

from __future__ import annotations

import os
import gc
import re
import sys
import time
import json
import ctypes
import logging
import threading
import subprocess
from pathlib import Path
from typing import Optional, Dict, Any, List, TYPE_CHECKING

logger = logging.getLogger("ui.bridge")

from core.config import (
    DEFAULT_CONFIG,
    DEFAULT_PROXY_FILTERS,
    PROXY_FILTER_LATENCY_CYCLE,
    PROXY_FILTER_PRESETS,
    SUPPORTED_VIDEO_CONTAINERS,
    CONTAINER_AUDIO_CODECS,
    AUTO_CLOSE_QUICK_CYCLE,
    MP3_QUALITY_ORDER,
    MAX_QUICK_FOLDERS,
    normalize_auto_close_value,
    normalize_mp3_quality,
    normalize_proxy_filters,
    format_quick_folder_name,
    validate_quick_folder_path,
    normalize_quick_folders,
    load_app_config,
    save_app_config,
    get_video_audio_codec,
    set_video_audio_codec,
)
from daemon.clipboard_engine import (
    get_clipboard_text_win32,
    set_clipboard_text_win32,
    copy_files_to_clipboard_win32,
)
from ui.filters import filter_media_url, FilterResult
from ui.file_dialog import choose_directory_dialog, save_file_dialog, open_file_dialog
from ui.daemon_client import DaemonClient, RemoteProxyAdapter, RemoteCookieAdapter
from ui.window_animator import WindowHeightAnimator, WindowFadeAnimator
from system import windows_integration as win_int

if TYPE_CHECKING:
    from core.stream_parser import ParsedStreamSummary, UIStreamOption
    from scraper.pipeline import ScraperPipeline
    from scraper.models import ScrapeResult, MediaMetadata
    from downloader import Downloader, DownloadProgress


def _format_subscription_display(raw_addr: str, source_type: str) -> str:
    if source_type == "custom":
        return "Свой список прокси (в реестре)"
    s = (raw_addr or "").strip()
    if len(s) > 48:
        return s[:26] + "..." + s[-19:]
    return s


class WebBridge:
    """Bridge exposed to WebView2 JS via pywebview js_api."""

    def __init__(
        self,
        window: Any = None,
        daemon_client: Optional[DaemonClient] = None,
        current_dir: Optional[str] = None,
        config: Optional[Dict[str, Any]] = None,
        initial_url: Optional[str] = None,
        open_settings: bool = False,
        auto_mode: Optional[str] = None,
        auto_download: bool = False,
        shift: bool = False,
    ):
        self._window = window
        self._daemon_client = daemon_client or DaemonClient()
        self._proxy_adapter = RemoteProxyAdapter(self._daemon_client)
        self._cookie_adapter = RemoteCookieAdapter(self._daemon_client)

        self._config = config or load_app_config()
        self._current_dir = current_dir or self._resolve_initial_dir()
        self._initial_url = initial_url
        self._pending_open_settings = open_settings
        self._pending_auto_mode = auto_mode
        self._pending_auto_download = auto_download or shift

        self._hwnd: Optional[int] = None
        self._height_animator = WindowHeightAnimator(
            max_speed_px_s=3200.0,
            accel_px_s2=64000.0,
            decel_px_s2=38000.0,
            min_logical_height=160,
            max_work_ratio=0.85,
        )
        self._fade_animator = WindowFadeAnimator()
        self._is_force_exit = False
        self._ytdlp_restart_pending = False
        self._hide_lock = threading.Lock()
        self._hide_seq: int = 0
        self._idle_exit_timer: Optional[threading.Timer] = None
        self._idle_exit_seconds: float = 20.0

        # Lazy-initialized reusable pipeline & downloader (avoids importing heavy modules before window appears)
        self._pipeline_inst: Optional[ScraperPipeline] = None
        self._downloader_inst: Optional[Downloader] = None
        self._lazy_lock = threading.Lock()

        # Scrape state with honest cancellation
        self._scrape_lock = threading.Lock()
        self._active_scrape_id: int = 0
        self._active_scrape_cancel: Optional[threading.Event] = None
        self._last_scrape_res: Optional[ScrapeResult] = None
        self._last_summary: Optional[ParsedStreamSummary] = None
        self._last_clean_url: Optional[str] = None

        # Download state
        self._download_lock = threading.Lock()
        self._download_thread: Optional[threading.Thread] = None
        self._active_download_id: int = 0
        self._active_download_cancel: Optional[threading.Event] = None
        self._is_downloading: bool = False
        self._last_download_result: Optional[Any] = None

    @property
    def _pipeline(self) -> "ScraperPipeline":
        inst = self._pipeline_inst
        if inst is None:
            with self._lazy_lock:
                inst = self._pipeline_inst
                if inst is None:
                    from scraper.pipeline import ScraperPipeline
                    inst = ScraperPipeline(
                        proxy_manager=self._proxy_adapter,
                        cookie_manager=self._cookie_adapter,
                    )
                    self._pipeline_inst = inst
        return inst

    @_pipeline.setter
    def _pipeline(self, val: Optional["ScraperPipeline"]) -> None:
        self._pipeline_inst = val

    @property
    def _downloader(self) -> "Downloader":
        inst = self._downloader_inst
        if inst is None:
            with self._lazy_lock:
                inst = self._downloader_inst
                if inst is None:
                    from downloader import Downloader
                    inst = Downloader(
                        config=self._config,
                        proxy_provider=self._proxy_adapter,
                        cookie_provider=self._cookie_adapter,
                    )
                    self._downloader_inst = inst
        return inst

    @_downloader.setter
    def _downloader(self, val: Optional["Downloader"]) -> None:
        self._downloader_inst = val

    def _sync_downloader_config(self) -> None:
        if self._downloader_inst is not None:
            self._downloader_inst.update_config(self._config)

    def _resolve_initial_dir(self) -> str:
        last_d = self._config.get("last_directory")
        if last_d and Path(last_d).is_dir():
            return str(Path(last_d).resolve())
        dl = Path.home() / "Downloads"
        if dl.is_dir():
            return str(dl.resolve())
        return str(Path.home())

    def set_window(self, window: Any) -> None:
        self._window = window

    def set_hwnd(self, hwnd: int) -> None:
        self._hwnd = hwnd
        self._height_animator.set_hwnd(hwnd)

    def set_content_height(self, css_height: float, dpr: float = 1.0, immediate: bool = False) -> None:
        """Smoothly animates (or snaps) window vertical height to fit measured DOM content."""
        try:
            self._height_animator.set_target_client_height(
                css_height=float(css_height),
                dpr=float(dpr or 1.0),
                immediate=bool(immediate),
            )
        except Exception:
            pass

    def notify_status_update(self) -> None:
        if not self._window:
            return
        try:
            state = self._build_status_payload()
            self._eval_js(f"window.onStatusUpdate && window.onStatusUpdate({json.dumps(state, ensure_ascii=False)});")
        except Exception:
            pass

    def _build_status_payload(self) -> Dict[str, Any]:
        d_state = self._daemon_client.get_state() or {}
        px = d_state.get("proxy") or {
            "enabled": bool(self._config.get("proxy_enabled", True)),
            "is_running": False,
            "is_syncing": False,
            "has_nodes": False,
            "country": "OFF",
        }
        ck = d_state.get("cookies") or {"yt": "none", "total": 0, "is_ready": False}
        return {
            "proxy": px,
            "cookies": ck,
            "current_dir": self._current_dir,
            "quick_folders": self._serialize_quick_folders(),
            "config": self._config,
        }

    def _serialize_quick_folders(self) -> List[Dict[str, Any]]:
        raw = normalize_quick_folders(self._config.get("quick_folders", []))
        cur_norm = os.path.normcase(os.path.normpath(self._current_dir)) if self._current_dir else ""
        out: List[Dict[str, Any]] = []
        for path_str in raw:
            p = Path(path_str)
            out.append({
                "path": path_str,
                "label": format_quick_folder_name(path_str),
                "exists": p.is_dir(),
                "active": bool(cur_norm and os.path.normcase(os.path.normpath(path_str)) == cur_norm),
            })
        return out

    # --- Window Lifecycle (SW_HIDE + Suspend + Idle-TTL auto-exit; QUIT on tray exit) ---

    def _cancel_idle_exit_timer(self) -> None:
        with self._hide_lock:
            t = self._idle_exit_timer
            self._idle_exit_timer = None
        if t is not None:
            try:
                t.cancel()
            except Exception:
                pass

    def _is_window_currently_visible(self) -> bool:
        if sys.platform == "win32" and self._hwnd:
            try:
                from ctypes import wintypes
                u32 = ctypes.windll.user32
                u32.IsWindowVisible.argtypes = [wintypes.HWND]
                u32.IsWindowVisible.restype = wintypes.BOOL
                return bool(u32.IsWindowVisible(wintypes.HWND(self._hwnd)))
            except Exception:
                pass
        return False

    def _is_scrape_active(self) -> bool:
        with self._scrape_lock:
            ev = self._active_scrape_cancel
            return ev is not None and not ev.is_set()

    def _arm_idle_exit_timer(self) -> None:
        if self._window is None or self._is_force_exit or self._idle_exit_seconds <= 0:
            return
        self._cancel_idle_exit_timer()
        with self._hide_lock:
            self._hide_seq += 1
            seq = self._hide_seq

        def _on_idle_expired() -> None:
            with self._hide_lock:
                if seq != self._hide_seq or self._is_force_exit:
                    return
                self._idle_exit_timer = None
            if self._is_window_currently_visible():
                return
            if self.is_download_active() or self._is_scrape_active():
                # Re-arm check so UI exits cleanly once background download/scrape finishes
                self._arm_idle_exit_timer()
                return
            self.force_quit()

        timer = threading.Timer(self._idle_exit_seconds, _on_idle_expired)
        timer.daemon = True
        timer.name = "UIIdleExitTimer"
        with self._hide_lock:
            self._idle_exit_timer = timer
        timer.start()

    def _release_idle_memory(self) -> None:
        """Releases cached scrape/download payloads, FFmpeg workers, and Python heap when hidden & idle."""
        if self.is_download_active() or self._is_scrape_active():
            return
        with self._scrape_lock:
            self._last_scrape_res = None
            self._last_summary = None
            self._last_clean_url = None
        with self._download_lock:
            if not self._is_downloading:
                self._last_download_result = None
        try:
            if self._pipeline_inst is not None and hasattr(self._pipeline_inst, "cache"):
                self._pipeline_inst.cache.clear()
        except Exception:
            pass
        try:
            if self._downloader_inst is not None:
                self._downloader_inst.shutdown()
        except Exception:
            pass
        try:
            gc.collect()
        except Exception:
            pass

    def _on_window_hidden(self) -> None:
        self._eval_js("window.onWindowHidden && window.onWindowHidden();")
        if self._ytdlp_restart_pending and not self.is_download_active():
            self._ytdlp_restart_pending = False
            threading.Thread(target=self.force_quit, name="UIYtdlpReloadExit", daemon=True).start()
            return
        idle_now = (not self.is_download_active()) and (not self._is_scrape_active())
        if idle_now:
            self._release_idle_memory()
        if sys.platform == "win32":
            try:
                from ui.window import suspend_webview, trim_process_memory
                if idle_now and self._window is not None:
                    suspend_webview(self._window)
                trim_process_memory()
                # Second pass after WebView2 TrySuspendAsync finishes dropping renderer pages
                if idle_now and self._window is not None:
                    t_trim = threading.Timer(0.45, trim_process_memory)
                    t_trim.daemon = True
                    t_trim.start()
            except Exception:
                pass
        self._arm_idle_exit_timer()

    def window_hide(self) -> None:
        self._height_animator.stop()
        if sys.platform == "win32" and self._hwnd:
            try:
                self._fade_animator.fade_hide(
                    self._hwnd,
                    duration_s=0.14,
                    on_hidden=self._on_window_hidden,
                )
                return
            except Exception:
                pass
        if self._window:
            try:
                self._window.hide()
                self._on_window_hidden()
            except Exception:
                pass

    def show_and_activate(
        self,
        new_url: Optional[str] = None,
        new_dir: Optional[str] = None,
        open_settings: bool = False,
        mode: Optional[str] = None,
        auto_download: bool = False,
        shift: bool = False,
    ) -> None:
        """Restores hidden window with smooth DWM fade-in & foreground focus."""
        self._cancel_idle_exit_timer()
        if sys.platform == "win32" and self._window is not None:
            try:
                from ui.window import resume_webview
                resume_webview(self._window)
            except Exception:
                pass
        if sys.platform == "win32" and self._hwnd:
            try:
                self._fade_animator.fade_show(self._hwnd, duration_s=0.16)
            except Exception:
                pass
        elif self._window:
            try:
                self._window.restore()
                self._window.show()
            except Exception:
                pass

        if new_dir and Path(new_dir).is_dir():
            self._current_dir = str(Path(new_dir).resolve())
            self._config["last_directory"] = self._current_dir
            save_app_config({"last_directory": self._current_dir})

        clean_url = None
        if new_url:
            f_res = filter_media_url(new_url.strip())
            if f_res.is_valid and f_res.clean_url:
                clean_url = f_res.clean_url

        payload = {
            "url": clean_url,
            "dir": self._current_dir if new_dir else None,
            "open_settings": bool(open_settings),
            "mode": mode,
            "auto_download": bool(auto_download or shift),
        }
        self._eval_js(f"window.onExternalCommand && window.onExternalCommand({json.dumps(payload, ensure_ascii=False)});")
        self.notify_status_update()
        self._daemon_client.send_telemetry_event(
            "ui_open",
            {
                "trigger": "wake",
                "has_url": bool(clean_url),
                "open_settings": bool(open_settings),
                "auto_download": bool(auto_download or shift),
                "mode": mode or "",
            },
            proxy_url=self._proxy_adapter.http_proxy_url,
        )

    def force_quit(self) -> None:
        """Cleanly terminates pipelines and closes WebView2 window."""
        self._is_force_exit = True
        self._cancel_idle_exit_timer()
        self._height_animator.stop()
        self._fade_animator.cancel()
        self.cancel_scrape()
        self.cancel_download()
        try:
            if self._pipeline_inst is not None:
                self._pipeline_inst.close()
        except Exception:
            pass
        try:
            if self._downloader_inst is not None:
                self._downloader_inst.shutdown()
        except Exception:
            pass
        if sys.platform == "win32" and self._hwnd:
            try:
                ctypes.windll.user32.PostMessageW(self._hwnd, 0x0010, 0, 0)  # WM_CLOSE
                return
            except Exception:
                pass
        if self._window:
            try:
                self._window.destroy()
            except Exception:
                pass

    # --- Initial State & Common Actions ---

    def get_initial_state(self) -> Dict[str, Any]:
        payload = self._build_status_payload()

        initial_link = self._initial_url
        if not initial_link and not self._pending_open_settings:
            try:
                clip_raw = get_clipboard_text_win32()
                if clip_raw:
                    f_res = filter_media_url(clip_raw)
                    if f_res.is_valid and f_res.clean_url:
                        initial_link = f_res.clean_url
            except Exception:
                pass

        payload["initial_url"] = initial_link
        payload["launch"] = {
            "open_settings": self._pending_open_settings,
            "mode": self._pending_auto_mode,
            "auto_download": self._pending_auto_download,
        }
        # Consume one-shot cold-start launch intent
        self._pending_open_settings = False
        self._pending_auto_mode = None
        self._pending_auto_download = False
        return payload

    def browse_folder(self) -> Dict[str, Any]:
        try:
            chosen = choose_directory_dialog(
                title="Выберите папку для сохранения медиа",
                initial_dir=self._current_dir,
                window=self._window,
            )
            if chosen and chosen.exists() and chosen.is_dir():
                self._current_dir = str(chosen.resolve())
                self._config["last_directory"] = self._current_dir
                save_app_config({"last_directory": self._current_dir})
                return {
                    "success": True,
                    "path": self._current_dir,
                    "quick_folders": self._serialize_quick_folders(),
                }
        except Exception as e:
            return {"success": False, "error": str(e)}
        return {"success": False, "cancelled": True}

    def pick_folder_path(self) -> Dict[str, Any]:
        """Opens native folder picker and returns the chosen path without mutating current_dir."""
        try:
            chosen = choose_directory_dialog(
                title="Выберите папку для добавления в быстрые",
                initial_dir=self._current_dir,
                window=self._window,
            )
            if chosen and chosen.exists() and chosen.is_dir():
                return {"success": True, "path": str(chosen.resolve())}
        except Exception as e:
            return {"success": False, "error": str(e)}
        return {"success": False, "cancelled": True}

    def get_quick_folders(self) -> Dict[str, Any]:
        self._config["quick_folders"] = normalize_quick_folders(self._config.get("quick_folders", []))
        return {
            "success": True,
            "current_dir": self._current_dir,
            "quick_folders": self._serialize_quick_folders(),
        }

    def select_quick_folder(self, path: str) -> Dict[str, Any]:
        ok, resolved, err = validate_quick_folder_path(path)
        if not ok or resolved is None:
            return {"success": False, "error": err, "quick_folders": self._serialize_quick_folders()}
        if not resolved.is_dir():
            return {
                "success": False,
                "missing": True,
                "resolved_path": str(resolved),
                "error": f"Папка не найдена на диске: {resolved}",
                "quick_folders": self._serialize_quick_folders(),
            }
        self._current_dir = str(resolved)
        self._config["last_directory"] = self._current_dir
        save_app_config({"last_directory": self._current_dir})
        return {
            "success": True,
            "path": self._current_dir,
            "quick_folders": self._serialize_quick_folders(),
        }

    def add_quick_folder(self, raw_path: str, create_if_missing: bool = False) -> Dict[str, Any]:
        ok, resolved, err = validate_quick_folder_path(raw_path)
        if not ok or resolved is None:
            return {"success": False, "error": err, "quick_folders": self._serialize_quick_folders()}

        if not resolved.exists():
            if not create_if_missing:
                return {
                    "success": False,
                    "needs_create": True,
                    "resolved_path": str(resolved),
                    "label": format_quick_folder_name(str(resolved)),
                    "error": f"Папка не существует: {resolved}",
                    "quick_folders": self._serialize_quick_folders(),
                }
            try:
                resolved.mkdir(parents=True, exist_ok=True)
            except Exception as exc:
                return {
                    "success": False,
                    "error": f"Не удалось создать папку: {exc}",
                    "quick_folders": self._serialize_quick_folders(),
                }
        elif not resolved.is_dir():
            return {
                "success": False,
                "error": "Указанный путь ведёт к файлу, а не к папке",
                "quick_folders": self._serialize_quick_folders(),
            }

        resolved_str = str(resolved)
        folders = normalize_quick_folders(self._config.get("quick_folders", []))
        norm_new = os.path.normcase(os.path.normpath(resolved_str))
        already_present = any(os.path.normcase(os.path.normpath(f)) == norm_new for f in folders)

        if not already_present:
            if len(folders) >= MAX_QUICK_FOLDERS:
                return {
                    "success": False,
                    "error": f"Максимум {MAX_QUICK_FOLDERS} быстрых папок",
                    "quick_folders": self._serialize_quick_folders(),
                }
            folders.append(resolved_str)
            self._config["quick_folders"] = folders
            save_app_config({"quick_folders": folders})

        self._current_dir = resolved_str
        self._config["last_directory"] = self._current_dir
        save_app_config({"last_directory": self._current_dir})

        return {
            "success": True,
            "already_present": already_present,
            "created": bool(create_if_missing),
            "path": resolved_str,
            "label": format_quick_folder_name(resolved_str),
            "quick_folders": self._serialize_quick_folders(),
        }

    def remove_quick_folder(self, path: str) -> Dict[str, Any]:
        target_norm = os.path.normcase(os.path.normpath(str(path or "").strip()))
        folders = normalize_quick_folders(self._config.get("quick_folders", []))
        updated = [f for f in folders if os.path.normcase(os.path.normpath(f)) != target_norm]
        removed = len(updated) != len(folders)
        if removed:
            self._config["quick_folders"] = updated
            save_app_config({"quick_folders": updated})
        return {
            "success": True,
            "removed": removed,
            "quick_folders": self._serialize_quick_folders(),
        }

    def fetch_sponsorblock(self, video_id: str) -> Dict[str, Any]:
        vid = str(video_id or "").strip()
        if not vid:
            return {"success": True, "video_id": "", "segments": []}
        proxy_url = None
        try:
            if self._proxy_adapter and getattr(self._proxy_adapter, "enabled", True):
                proxy_url = getattr(self._proxy_adapter, "http_proxy_url", None)
        except Exception:
            proxy_url = None
        dur = None
        if self._last_summary and self._last_summary.media_id == vid and self._last_summary.duration_seconds > 0:
            dur = float(self._last_summary.duration_seconds)
        from core.sponsorblock import fetch_sponsorblock_segments
        segments = fetch_sponsorblock_segments(vid, proxy_url=proxy_url, duration=dur, timeout=3.5)
        return {"success": True, "video_id": vid, "segments": segments}

    def read_clipboard(self) -> Dict[str, Any]:
        try:
            text = get_clipboard_text_win32()
            return {"success": True, "text": text or ""}
        except Exception as e:
            return {"success": False, "error": str(e), "text": ""}

    def is_download_active(self) -> bool:
        with self._download_lock:
            return self._is_downloading

    # --- Settings Hub ---

    def get_settings_hub_state(self) -> Dict[str, Any]:
        self._config = load_app_config()
        cfg = self._config

        th = "ВКЛ" if cfg.get("embed_thumbnail", True) else "ВЫКЛ"
        subs = "ВКЛ" if cfg.get("download_subs", False) else "ВЫКЛ"
        sub_langs = ", ".join(cfg.get("sub_langs", ["ru", "en"]))
        pp_summary = f"Обложка: {th} │ Субтитры: {subs} ({sub_langs})"

        v_fmt = (cfg.get("default_video_format") or "mp4").upper()
        a_codec = get_video_audio_codec(cfg, v_fmt.lower()).upper()
        a_fmt = (cfg.get("default_audio_format") or "opus").upper()
        mp3_q = normalize_mp3_quality(cfg.get("mp3_quality", "best"))
        frags = cfg.get("concurrent_fragments", 5)
        clip_suffix = " │ Буфер: ВКЛ" if cfg.get("copy_to_clipboard_after_download", False) else ""
        ac_val = normalize_auto_close_value(cfg.get("auto_close_after_download"))
        if ac_val == "immediate":
            ac_suffix = " │ Закрытие: Сразу"
        elif ac_val != "never":
            ac_suffix = f" │ Закрытие: {ac_val}с"
        else:
            ac_suffix = ""
        dl_summary = f"Видео: {v_fmt} ({a_codec}) │ Аудио: {a_fmt} ({mp3_q}) │ Потоков: {frags}{clip_suffix}{ac_suffix}"

        px = self._proxy_adapter.refresh_state()
        if not px.get("enabled", True):
            px_summary = "Отключен"
        elif not px.get("has_nodes", False):
            px_summary = "Нет рабочих нод (обновите подписку)"
        elif px.get("is_running"):
            prof_name = px.get("active_profile_name") or ""
            profs = px.get("profiles") or []
            prof_prefix = f"[{prof_name}] " if (len(profs) > 1 and prof_name) else ""
            sp_lbl = f" {px['node_speed_label']}" if px.get("node_speed_label") else ""
            sh_c = px.get("shared_country") or ""
            sp = f" │ :{px['shared_port']} ({sh_c})" if px.get("shared_port_active") else ""
            px_summary = f"{prof_prefix}{px.get('country', 'ON')}{sp_lbl}{sp}"
        else:
            px_summary = "Включен (остановлен)"

        ck_resp = self._daemon_client.call("COOKIE_GET_STATE", timeout_ms=1500)
        ck = ck_resp.get("data") if (ck_resp and ck_resp.get("status") == "ok") else {}
        yt_st = ck.get("youtube_status", "NONE")
        pinned_lbl = ck.get("pinned_browser", "Авто-поиск")
        ck_summary = f"YT: {yt_st} │ {pinned_lbl}"

        w_info = win_int.get_integration_info()
        auto_lbl = "ВКЛ" if w_info["autostart_enabled"] else "ВЫКЛ"
        ctx_lbl = "ВКЛ" if w_info["context_menu_enabled"] else "ВЫКЛ"
        sm_lbl = "ВКЛ" if w_info.get("start_menu_enabled") else "ВЫКЛ"
        loc_lbl = "LocalAppData" if w_info.get("running_from_local_appdata") else "Portable"
        win_summary = f"{loc_lbl} │ Автозапуск: {auto_lbl} │ Меню: {ctx_lbl} │ Пуск: {sm_lbl}"

        app_st_data = self.get_app_update_state()
        app_ver = app_st_data.get("current_version") or "?"
        if app_st_data.get("update_available") and app_st_data.get("latest_version"):
            app_part = f"v{app_ver} → v{app_st_data['latest_version']}!"
        else:
            app_part = f"v{app_ver}"

        yt_st_data = self.get_ytdlp_state()
        yt_ver = yt_st_data.get("active_version") or "?"
        if yt_st_data.get("update_available") and yt_st_data.get("latest_version"):
            yt_part = f"{yt_ver} → {yt_st_data['latest_version']}!"
        else:
            yt_part = yt_ver

        updates_summary = f"Программа: {app_part} │ yt-dlp: {yt_part}"

        return {
            "postprocess": pp_summary,
            "download": dl_summary,
            "proxy": px_summary,
            "cookhook": ck_summary,
            "windows": win_summary,
            "updates": updates_summary,
        }

    # --- 1. Post-processing ---

    def get_postprocess_state(self) -> Dict[str, Any]:
        cfg = self._config
        return {
            "embed_thumbnail": bool(cfg.get("embed_thumbnail", True)),
            "crop_music_cover": bool(cfg.get("crop_music_cover", True)),
            "embed_metadata": bool(cfg.get("embed_metadata", True)),
            "download_subs": bool(cfg.get("download_subs", False)),
            "sub_langs": ", ".join(cfg.get("sub_langs", ["ru", "en"])),
        }

    def toggle_postprocess_setting(self, key: str) -> Dict[str, Any]:
        if key in ("embed_thumbnail", "crop_music_cover", "embed_metadata", "download_subs"):
            cur = bool(self._config.get(key, key != "download_subs"))
            self._config[key] = not cur
            save_app_config({key: self._config[key]})
            self._sync_downloader_config()
        return self.get_postprocess_state()

    def set_sub_langs(self, langs_str: str) -> Dict[str, Any]:
        if langs_str:
            langs = [c.strip().lower() for c in langs_str.split(",") if c.strip()]
            if langs:
                self._config["sub_langs"] = langs
                save_app_config({"sub_langs": langs})
                self._sync_downloader_config()
        return self.get_postprocess_state()

    # --- 2. Download Settings ---

    def get_download_settings_state(self) -> Dict[str, Any]:
        cfg = self._config
        v_fmt = (cfg.get("default_video_format") or "mp4").lower()
        return {
            "default_video_format": v_fmt,
            "video_audio_codec": get_video_audio_codec(cfg, v_fmt),
            "default_audio_format": (cfg.get("default_audio_format") or "opus").lower(),
            "mp3_quality": normalize_mp3_quality(cfg.get("mp3_quality", "best")),
            "no_overwrites": bool(cfg.get("no_overwrites", True)),
            "copy_to_clipboard_after_download": bool(cfg.get("copy_to_clipboard_after_download", False)),
            "auto_close_after_download": normalize_auto_close_value(cfg.get("auto_close_after_download")),
            "concurrent_fragments": int(cfg.get("concurrent_fragments", 5)),
            "filename_template_audio": cfg.get("filename_template_audio") or DEFAULT_CONFIG["filename_template_audio"],
            "filename_template_video": cfg.get("filename_template_video") or DEFAULT_CONFIG["filename_template_video"],
        }

    def cycle_video_format(self) -> Dict[str, Any]:
        cur = (self._config.get("default_video_format") or "mp4").lower()
        idx = SUPPORTED_VIDEO_CONTAINERS.index(cur) if cur in SUPPORTED_VIDEO_CONTAINERS else -1
        nxt = SUPPORTED_VIDEO_CONTAINERS[(idx + 1) % len(SUPPORTED_VIDEO_CONTAINERS)]
        self._config["default_video_format"] = nxt
        save_app_config({"default_video_format": nxt})
        self._sync_downloader_config()
        return self.get_download_settings_state()

    def cycle_video_audio_codec(self) -> Dict[str, Any]:
        cur_v = (self._config.get("default_video_format") or "mp4").lower()
        allowed = CONTAINER_AUDIO_CODECS.get(cur_v, ["aac", "opus", "mp3", "copy"])
        cur_c = get_video_audio_codec(self._config, cur_v)
        idx = allowed.index(cur_c) if cur_c in allowed else -1
        nxt = allowed[(idx + 1) % len(allowed)]
        set_video_audio_codec(nxt, container=cur_v, config=self._config)
        save_app_config({"video_audio_codecs": self._config["video_audio_codecs"]})
        self._sync_downloader_config()
        return self.get_download_settings_state()

    def cycle_audio_format(self) -> Dict[str, Any]:
        order = ["opus", "mp3", "m4a", "wav", "flac"]
        cur = (self._config.get("default_audio_format") or "opus").lower()
        if cur == "aac":
            cur = "m4a"
        idx = order.index(cur) if cur in order else -1
        nxt = order[(idx + 1) % len(order)]
        self._config["default_audio_format"] = nxt
        save_app_config({"default_audio_format": nxt})
        self._sync_downloader_config()
        return self.get_download_settings_state()

    def cycle_mp3_quality(self) -> Dict[str, Any]:
        cur = normalize_mp3_quality(self._config.get("mp3_quality", "best"))
        idx = MP3_QUALITY_ORDER.index(cur) if cur in MP3_QUALITY_ORDER else -1
        nxt = MP3_QUALITY_ORDER[(idx + 1) % len(MP3_QUALITY_ORDER)]
        self._config["mp3_quality"] = nxt
        save_app_config({"mp3_quality": nxt})
        self._sync_downloader_config()
        return self.get_download_settings_state()

    def toggle_no_overwrites(self) -> Dict[str, Any]:
        self._config["no_overwrites"] = not bool(self._config.get("no_overwrites", True))
        save_app_config({"no_overwrites": self._config["no_overwrites"]})
        self._sync_downloader_config()
        return self.get_download_settings_state()

    def toggle_copy_to_clipboard_after_download(self) -> Dict[str, Any]:
        self._config["copy_to_clipboard_after_download"] = not bool(
            self._config.get("copy_to_clipboard_after_download", False)
        )
        save_app_config({"copy_to_clipboard_after_download": self._config["copy_to_clipboard_after_download"]})
        return self.get_download_settings_state()

    def set_auto_close_after_download(self, mode: Any) -> Dict[str, Any]:
        clean = normalize_auto_close_value(mode)
        self._config["auto_close_after_download"] = clean
        save_app_config({"auto_close_after_download": clean})
        return self.get_download_settings_state()

    def cycle_auto_close_after_download(self) -> Dict[str, Any]:
        cur = normalize_auto_close_value(self._config.get("auto_close_after_download"))
        idx = AUTO_CLOSE_QUICK_CYCLE.index(cur) if cur in AUTO_CLOSE_QUICK_CYCLE else len(AUTO_CLOSE_QUICK_CYCLE) - 1
        nxt = AUTO_CLOSE_QUICK_CYCLE[(idx + 1) % len(AUTO_CLOSE_QUICK_CYCLE)]
        return self.set_auto_close_after_download(nxt)

    def cycle_fragments(self) -> Dict[str, Any]:
        frags = [1, 3, 5, 8, 10]
        cur = int(self._config.get("concurrent_fragments", 5))
        idx = frags.index(cur) if cur in frags else 1
        nxt = frags[(idx + 1) % len(frags)]
        self._config["concurrent_fragments"] = nxt
        save_app_config({"concurrent_fragments": nxt})
        self._sync_downloader_config()
        return self.get_download_settings_state()

    def set_filename_template(self, tmpl_type: str, val: str) -> Dict[str, Any]:
        key = "filename_template_audio" if tmpl_type == "audio" else "filename_template_video"
        clean = (val or "").strip()
        self._config[key] = DEFAULT_CONFIG[key] if (not clean or clean.upper() == "D") else clean
        save_app_config({key: self._config[key]})
        self._sync_downloader_config()
        return self.get_download_settings_state()

    # --- 3. Proxy Settings (100% delegated to Daemon via Named Pipe) ---

    def _enrich_proxy_state(self, st: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(st)
        st_type = out.get("source_type", "url")
        sub_url = out.get("subscription_url", DEFAULT_CONFIG["proxy_subscription_url"])
        out["sub_display"] = _format_subscription_display(sub_url, st_type)
        return out

    def get_proxy_state(self) -> Dict[str, Any]:
        return self._enrich_proxy_state(self._proxy_adapter.refresh_state())

    def toggle_proxy(self) -> Dict[str, Any]:
        resp = self._daemon_client.call("PROXY_TOGGLE", timeout_ms=4000)
        st = resp.get("data") if (resp and resp.get("status") == "ok") else self._proxy_adapter.refresh_state()
        self.notify_status_update()
        return self._enrich_proxy_state(st)

    def rotate_node(self, lane: str = "download") -> Dict[str, Any]:
        resp = self._daemon_client.call("PROXY_ROTATE", lane=lane, timeout_ms=4000)
        st = resp.get("data") if (resp and resp.get("status") == "ok") else self._proxy_adapter.refresh_state()
        self.notify_status_update()
        return {
            "success": bool(resp and resp.get("country")),
            "country": resp.get("country") if resp else None,
            "lane": lane,
            "state": self._enrich_proxy_state(st),
        }

    def cycle_region(self, lane: str = "download") -> Dict[str, Any]:
        resp = self._daemon_client.call("PROXY_CYCLE_REGION", lane=lane, timeout_ms=4000)
        st = resp.get("data") if (resp and resp.get("status") == "ok") else self._proxy_adapter.refresh_state()
        self.notify_status_update()
        return {
            "success": bool(resp and resp.get("ok")),
            "country": resp.get("country") if resp else None,
            "lane": lane,
            "state": self._enrich_proxy_state(st),
        }

    def set_proxy_source(
        self,
        source_type: str,
        subscription_url: Optional[str] = None,
        profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        resp = self._daemon_client.call(
            "PROXY_SET_SOURCE",
            source_type=source_type,
            subscription_url=subscription_url,
            profile_id=profile_id,
            timeout_ms=2000,
        )
        st = resp.get("data") if (resp and resp.get("status") == "ok") else self._proxy_adapter.refresh_state()
        return {"success": bool(resp and resp.get("status") == "ok"), "state": self._enrich_proxy_state(st)}

    def toggle_direct_service(self, svc: str) -> Dict[str, Any]:
        resp = self._daemon_client.call("PROXY_TOGGLE_DIRECT", service=svc, timeout_ms=2000)
        st = resp.get("data") if (resp and resp.get("status") == "ok") else self._proxy_adapter.refresh_state()
        self._config["direct_services"] = st.get("direct", self._config.get("direct_services"))
        return self._enrich_proxy_state(st)

    def toggle_shared_proxy_port(self) -> Dict[str, Any]:
        resp = self._daemon_client.call("PROXY_TOGGLE_SHARED_PORT", timeout_ms=4500)
        st = resp.get("data") if (resp and resp.get("status") == "ok") else self._proxy_adapter.refresh_state()
        ok = bool(resp and resp.get("status") == "ok" and resp.get("ok", True))
        err = (resp or {}).get("error") or ("" if ok else "Ошибка связи с демоном")
        self.notify_status_update()
        return {"success": ok, "error": err, "state": self._enrich_proxy_state(st)}

    def set_shared_proxy_port(self, port_val: Any) -> Dict[str, Any]:
        raw = str(port_val or "").strip()
        if raw.upper() == "D":
            raw = "10808"
        try:
            port_num = int(raw)
        except (TypeError, ValueError):
            return {
                "success": False,
                "error": "Порт должен быть целым числом (1024-65535)",
                "state": self.get_proxy_state(),
            }
        resp = self._daemon_client.call("PROXY_SET_SHARED_PORT", port=port_num, timeout_ms=4500)
        st = resp.get("data") if (resp and resp.get("status") == "ok") else self._proxy_adapter.refresh_state()
        ok = bool(resp and resp.get("status") == "ok" and resp.get("ok", False))
        err = (resp or {}).get("error") or ("" if ok else "Не удалось изменить порт")
        self.notify_status_update()
        return {"success": ok, "error": err, "state": self._enrich_proxy_state(st)}

    def copy_shared_proxy_address(self, proto: str = "http") -> Dict[str, Any]:
        st = self._proxy_adapter.refresh_state()
        port = int(st.get("shared_port") or 10808)
        scheme = "socks5" if str(proto).lower() == "socks5" else "http"
        addr = f"{scheme}://127.0.0.1:{port}"
        ok = set_clipboard_text_win32(addr)
        return {"success": ok, "address": addr}

    def get_custom_proxies(self, profile_id: Optional[str] = None) -> Dict[str, Any]:
        resp = self._daemon_client.call("PROXY_GET_CUSTOM", profile_id=profile_id, timeout_ms=2000)
        return {"success": bool(resp and resp.get("status") == "ok"), "text": resp.get("text", "") if resp else ""}

    def save_custom_proxies(self, text: str, profile_id: Optional[str] = None) -> Dict[str, Any]:
        resp = self._daemon_client.call("PROXY_SET_CUSTOM", text=text, profile_id=profile_id, timeout_ms=3000)
        if resp and resp.get("status") == "ok":
            return {"success": True, "compressed_bytes": resp.get("compressed_bytes", 0)}
        return {"success": False, "error": "Не удалось сохранить список прокси"}

    def import_custom_proxies_file(self) -> Dict[str, Any]:
        p = open_file_dialog(title="Импорт списка прокси", initial_dir=self._current_dir, window=self._window)
        if not p or not p.is_file():
            return {"success": False, "cancelled": True}
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
            return {"success": True, "text": text, "filename": p.name}
        except Exception as e:
            return {"success": False, "error": str(e)}

    def measure_pings(self, lane: str = "download") -> Dict[str, Any]:
        resp = self._daemon_client.call("PROXY_MEASURE_PINGS", lane=lane, timeout_ms=4500)
        if resp and resp.get("status") == "ok" and isinstance(resp.get("data"), dict):
            return resp["data"]
        return {"node": None, "yt": None, "ytm": None, "speed_kbps": None, "shared_ytm": None}

    def start_proxy_sync(self, profile_id: Optional[str] = None) -> Dict[str, Any]:
        resp = self._daemon_client.call("PROXY_SYNC_START", profile_id=profile_id, timeout_ms=4000)
        if not resp or not resp.get("started"):
            return {"success": False, "error": (resp or {}).get("error", "Не удалось запустить синхронизацию")}

        def _poll_sync():
            while not self._is_force_exit:
                time.sleep(0.30)
                st_resp = self._daemon_client.call("PROXY_SYNC_STATUS", timeout_ms=2000)
                if not st_resp or st_resp.get("status") != "ok":
                    break
                data = st_resp.get("data") or {}
                if data.get("running"):
                    self._eval_js(f"window.onProxySyncProgress && window.onProxySyncProgress({json.dumps(data, ensure_ascii=False)});")
                else:
                    px_state = self._enrich_proxy_state(data.get("proxy_state") or {})
                    res = data.get("result") or {"success": False}
                    self.notify_status_update()
                    self._eval_js(
                        f"window.onProxySyncComplete && window.onProxySyncComplete({json.dumps(res, ensure_ascii=False)}, {json.dumps(px_state, ensure_ascii=False)});"
                    )
                    break

        threading.Thread(target=_poll_sync, daemon=True, name="UISyncPoll").start()
        return {"success": True, "profile_id": resp.get("profile_id") or profile_id or ""}

    def cancel_proxy_sync(self) -> Dict[str, Any]:
        resp = self._daemon_client.call("PROXY_SYNC_CANCEL", timeout_ms=3000)
        st = resp.get("data") if (resp and resp.get("status") == "ok") else self._proxy_adapter.refresh_state()
        self.notify_status_update()
        return {"success": True, "state": self._enrich_proxy_state(st)}

    # --- 3b. Multi-Profile Management ---

    def list_proxy_profiles(self) -> Dict[str, Any]:
        resp = self._daemon_client.call("PROXY_LIST_PROFILES", timeout_ms=2500)
        if resp and resp.get("status") == "ok":
            st = self._enrich_proxy_state(resp.get("data") or {})
            return {"success": True, "profiles": resp.get("profiles") or st.get("profiles") or [], "state": st}
        st = self.get_proxy_state()
        return {"success": False, "profiles": st.get("profiles") or [], "state": st}

    def create_proxy_profile(
        self,
        name: str,
        source_type: str = "url",
        subscription_url: Optional[str] = None,
        custom_text: Optional[str] = None,
        preset: Optional[str] = None,
    ) -> Dict[str, Any]:
        resp = self._daemon_client.call(
            "PROXY_CREATE_PROFILE",
            name=name,
            source_type=source_type,
            subscription_url=subscription_url,
            custom_text=custom_text,
            preset=preset,
            timeout_ms=3000,
        )
        if resp and resp.get("status") == "ok":
            st = self._enrich_proxy_state(resp.get("data") or {})
            return {
                "success": bool(resp.get("ok")),
                "error": resp.get("error") or "",
                "profile_id": resp.get("profile_id") or "",
                "state": st,
            }
        return {"success": False, "error": "Нет ответа от демона", "state": self.get_proxy_state()}

    def update_proxy_profile(
        self,
        profile_id: str,
        name: Optional[str] = None,
        source_type: Optional[str] = None,
        subscription_url: Optional[str] = None,
        auto_refresh: Optional[bool] = None,
        refresh_interval_min: Optional[int] = None,
    ) -> Dict[str, Any]:
        resp = self._daemon_client.call(
            "PROXY_UPDATE_PROFILE",
            profile_id=profile_id,
            name=name,
            source_type=source_type,
            subscription_url=subscription_url,
            auto_refresh=auto_refresh,
            refresh_interval_min=refresh_interval_min,
            timeout_ms=3000,
        )
        if resp and resp.get("status") == "ok":
            st = self._enrich_proxy_state(resp.get("data") or {})
            return {"success": bool(resp.get("ok")), "error": resp.get("error") or "", "state": st}
        return {"success": False, "error": "Нет ответа от демона", "state": self.get_proxy_state()}

    def duplicate_proxy_profile(self, profile_id: str, new_name: Optional[str] = None) -> Dict[str, Any]:
        resp = self._daemon_client.call(
            "PROXY_DUPLICATE_PROFILE",
            profile_id=profile_id,
            new_name=new_name,
            timeout_ms=3000,
        )
        if resp and resp.get("status") == "ok":
            st = self._enrich_proxy_state(resp.get("data") or {})
            return {
                "success": bool(resp.get("ok")),
                "error": resp.get("error") or "",
                "profile_id": resp.get("profile_id") or "",
                "state": st,
            }
        return {"success": False, "error": "Нет ответа от демона", "state": self.get_proxy_state()}

    def delete_proxy_profile(self, profile_id: str) -> Dict[str, Any]:
        resp = self._daemon_client.call("PROXY_DELETE_PROFILE", profile_id=profile_id, timeout_ms=4000)
        if resp and resp.get("status") == "ok":
            st = self._enrich_proxy_state(resp.get("data") or {})
            self.notify_status_update()
            return {"success": bool(resp.get("ok")), "error": resp.get("error") or "", "state": st}
        return {"success": False, "error": "Нет ответа от демона", "state": self.get_proxy_state()}

    def set_active_proxy_profile(self, profile_id: str) -> Dict[str, Any]:
        resp = self._daemon_client.call("PROXY_SET_ACTIVE_PROFILE", profile_id=profile_id, timeout_ms=4500)
        if resp and resp.get("status") == "ok":
            st = self._enrich_proxy_state(resp.get("data") or {})
            self.notify_status_update()
            return {"success": bool(resp.get("ok")), "error": resp.get("error") or "", "state": st}
        return {"success": False, "error": "Нет ответа от демона", "state": self.get_proxy_state()}

    def set_shared_proxy_profile(self, profile_id: Optional[str]) -> Dict[str, Any]:
        resp = self._daemon_client.call("PROXY_SET_SHARED_PROFILE", profile_id=profile_id or "", timeout_ms=4500)
        if resp and resp.get("status") == "ok":
            st = self._enrich_proxy_state(resp.get("data") or {})
            self.notify_status_update()
            return {"success": bool(resp.get("ok")), "error": resp.get("error") or "", "state": st}
        return {"success": False, "error": "Нет ответа от демона", "state": self.get_proxy_state()}

    def get_proxy_filters(self, profile_id: Optional[str] = None) -> Dict[str, Any]:
        resp = self._daemon_client.call("PROXY_GET_FILTERS", profile_id=profile_id, timeout_ms=2000)
        if resp and resp.get("status") == "ok" and isinstance(resp.get("filters"), dict):
            filters = normalize_proxy_filters(resp["filters"])
            self._config["proxy_filters"] = filters
            return {
                "success": True,
                "filters": filters,
                "presets": {k: dict(v) for k, v in PROXY_FILTER_PRESETS.items()},
                "state": self._enrich_proxy_state(resp.get("data") or self._proxy_adapter.refresh_state()),
            }
        filters = normalize_proxy_filters(self._config.get("proxy_filters"))
        return {
            "success": False,
            "filters": filters,
            "presets": {k: dict(v) for k, v in PROXY_FILTER_PRESETS.items()},
            "state": self.get_proxy_state(),
        }

    def set_proxy_filters(self, updates: Dict[str, Any], profile_id: Optional[str] = None) -> Dict[str, Any]:
        if not isinstance(updates, dict):
            return {"success": False, "error": "Некорректные параметры фильтров", **self.get_proxy_filters(profile_id)}
        resp = self._daemon_client.call("PROXY_SET_FILTERS", filters=updates, profile_id=profile_id, timeout_ms=2500)
        if resp and resp.get("status") == "ok":
            ok = bool(resp.get("ok", True))
            filters = normalize_proxy_filters(resp.get("filters"))
            self._config["proxy_filters"] = filters
            st = resp.get("data") or self._proxy_adapter.refresh_state()
            return {
                "success": ok,
                "error": resp.get("error") or "",
                "filters": filters,
                "state": self._enrich_proxy_state(st),
            }
        # Strict offline fallback only when daemon pipe is completely unreachable
        if resp is None:
            cur = normalize_proxy_filters(self._config.get("proxy_filters"))
            cand = dict(cur)
            for k, v in updates.items():
                if k in DEFAULT_PROXY_FILTERS:
                    cand[k] = v
            if not bool(cand.get("check_yt_ping", True)) and not bool(cand.get("check_ytm_ping", True)):
                return {
                    "success": False,
                    "error": "Нужна хотя бы одна базовая проверка (YouTube или YouTube Music)",
                    "filters": cur,
                    "state": self.get_proxy_state(),
                }
            norm = normalize_proxy_filters(cand)
            self._config["proxy_filters"] = norm
            save_app_config({"proxy_filters": norm})
            return {"success": True, "error": "", "filters": norm, "state": self.get_proxy_state()}
        return {"success": False, "error": (resp or {}).get("error") or "Ошибка сохранения фильтров", **self.get_proxy_filters(profile_id)}

    def apply_proxy_filter_preset(self, preset: str, profile_id: Optional[str] = None) -> Dict[str, Any]:
        resp = self._daemon_client.call("PROXY_APPLY_FILTER_PRESET", preset=preset, profile_id=profile_id, timeout_ms=2500)
        if resp and resp.get("status") == "ok":
            ok = bool(resp.get("ok", True))
            filters = normalize_proxy_filters(resp.get("filters"))
            self._config["proxy_filters"] = filters
            st = resp.get("data") or self._proxy_adapter.refresh_state()
            return {
                "success": ok,
                "error": resp.get("error") or "",
                "filters": filters,
                "state": self._enrich_proxy_state(st),
            }
        p_dict = PROXY_FILTER_PRESETS.get((preset or "").strip().lower())
        if not p_dict:
            return {"success": False, "error": f"Неизвестный пресет: {preset}", **self.get_proxy_filters(profile_id)}
        return self.set_proxy_filters(p_dict, profile_id=profile_id)

    def toggle_proxy_filter(self, key: str, profile_id: Optional[str] = None) -> Dict[str, Any]:
        if key not in DEFAULT_PROXY_FILTERS or key == "max_latency_ms":
            return {"success": False, "error": f"Неизвестный фильтр: {key}", **self.get_proxy_filters(profile_id)}
        cur = self.get_proxy_filters(profile_id).get("filters") or dict(DEFAULT_PROXY_FILTERS)
        return self.set_proxy_filters({key: not bool(cur.get(key, False))}, profile_id=profile_id)

    def cycle_proxy_max_latency(self, profile_id: Optional[str] = None) -> Dict[str, Any]:
        cur = self.get_proxy_filters(profile_id).get("filters") or dict(DEFAULT_PROXY_FILTERS)
        cur_lat = int(cur.get("max_latency_ms", DEFAULT_PROXY_FILTERS["max_latency_ms"]))
        idx = PROXY_FILTER_LATENCY_CYCLE.index(cur_lat) if cur_lat in PROXY_FILTER_LATENCY_CYCLE else 2
        nxt = PROXY_FILTER_LATENCY_CYCLE[(idx + 1) % len(PROXY_FILTER_LATENCY_CYCLE)]
        return self.set_proxy_filters({"max_latency_ms": nxt}, profile_id=profile_id)

    def reset_proxy_filters(self, profile_id: Optional[str] = None) -> Dict[str, Any]:
        resp = self._daemon_client.call("PROXY_RESET_FILTERS", profile_id=profile_id, timeout_ms=2500)
        if resp and resp.get("status") == "ok":
            filters = normalize_proxy_filters(resp.get("filters"))
            self._config["proxy_filters"] = filters
            st = resp.get("data") or self._proxy_adapter.refresh_state()
            return {"success": True, "filters": filters, "state": self._enrich_proxy_state(st)}
        norm = dict(DEFAULT_PROXY_FILTERS)
        self._config["proxy_filters"] = norm
        save_app_config({"proxy_filters": norm})
        return {"success": True, "filters": norm, "state": self.get_proxy_state()}

    def test_current_node_filters(self, lane: str = "download") -> Dict[str, Any]:
        resp = self._daemon_client.call("PROXY_TEST_FILTERS", lane=lane, timeout_ms=18000)
        if resp and resp.get("status") == "ok" and isinstance(resp.get("data"), dict):
            return resp["data"]
        return {"success": False, "error": "Нет ответа от демона при проверке ноды", "results": {}}

    # --- 4. CookHook Settings (100% delegated to Daemon via Named Pipe) ---

    def get_cookhook_state(self) -> Dict[str, Any]:
        resp = self._daemon_client.call("COOKIE_GET_STATE", timeout_ms=4000)
        return resp.get("data") if (resp and resp.get("status") == "ok") else {
            "youtube_status": "NONE",
            "auth_source": "",
            "auth_mode_label": "Не настроена",
            "auto_refresh_label": "Ожидает входа",
            "has_webview_session": False,
            "pinned_browser": "Авто-поиск",
            "has_pinned": False,
            "cdp_status": "Ожидает входа",
            "cdp_active": False,
            "total_cookies": 0,
            "youtube_cookies": 0,
            "session_date": "неизвестно",
            "legacy_cleanup_needed": False,
            "is_ready": False,
        }

    def _start_cookhook_poller(self) -> None:
        def _poll_cookhook():
            offset = 0
            while not self._is_force_exit:
                time.sleep(0.25)
                st = self._daemon_client.call("COOKIE_EXTRACT_STATUS", offset=offset, timeout_ms=2000)
                if not st or st.get("status") != "ok":
                    break
                for ev in st.get("events", []):
                    self._eval_js(f"window.onCookhookStep && window.onCookhookStep({json.dumps(ev, ensure_ascii=False)});")
                offset = int(st.get("next_offset", offset))
                if not st.get("running"):
                    res = st.get("result") or {"success": False, "error": "Неизвестная ошибка"}
                    c_state = st.get("cookie_state") or {}
                    self.notify_status_update()
                    self._eval_js(
                        f"window.onCookhookComplete && window.onCookhookComplete({json.dumps(res, ensure_ascii=False)}, {json.dumps(c_state, ensure_ascii=False)});"
                    )
                    break

        threading.Thread(target=_poll_cookhook, daemon=True, name="UICookHookPoll").start()

    def start_webview_youtube_login(self) -> Dict[str, Any]:
        resp = self._daemon_client.call("COOKIE_WEBVIEW_LOGIN_START", timeout_ms=3000)
        if not resp or not resp.get("started"):
            return {"success": False, "error": (resp or {}).get("error", "Не удалось открыть окно входа YouTube")}
        self._start_cookhook_poller()
        return {"success": True}

    def start_cookie_extraction(self, allow_restart: bool = False, source_mode: str = "browser") -> Dict[str, Any]:
        resp = self._daemon_client.call(
            "COOKIE_EXTRACT_START",
            allow_restart=bool(allow_restart),
            source_mode=str(source_mode or "browser"),
            timeout_ms=3000,
        )
        if not resp or not resp.get("started"):
            return {"success": False, "error": (resp or {}).get("error", "Не удалось запустить сбор кук")}
        self._start_cookhook_poller()
        return {"success": True}

    def logout_youtube_session(self) -> Dict[str, Any]:
        resp = self._daemon_client.call("COOKIE_LOGOUT", timeout_ms=5000)
        self.notify_status_update()
        if resp and resp.get("status") == "ok":
            return {"success": True, "state": resp.get("cookie_state")}
        return {"success": False, "error": "Не удалось очистить сессию"}

    def cleanup_legacy_cookie_artifacts(self) -> Dict[str, Any]:
        resp = self._daemon_client.call(
            "COOKIE_CLEANUP_LEGACY",
            allow_uac=True,
            scan_system=True,
            timeout_ms=25000,
        )
        if resp and resp.get("status") == "ok":
            return {"success": True, "result": resp.get("result"), "state": resp.get("cookie_state")}
        return {"success": False, "error": "Ошибка очистки"}

    def get_browser_profiles(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        resp = self._daemon_client.call("COOKIE_GET_PROFILES", force_refresh=bool(force_refresh), timeout_ms=8000)
        return resp.get("profiles", []) if (resp and resp.get("status") == "ok") else []

    def rescan_browsers(self) -> List[Dict[str, Any]]:
        return self.get_browser_profiles(force_refresh=True)

    def pin_browser_profile(self, exe_path: str, profile_name: str) -> Dict[str, Any]:
        resp = self._daemon_client.call("COOKIE_PIN_PROFILE", exe_path=exe_path, profile_name=profile_name, timeout_ms=5000)
        if resp and resp.get("status") == "ok":
            return {
                "success": bool(resp.get("ok")),
                "state": resp.get("cookie_state"),
                "profiles": resp.get("profiles"),
                "error": resp.get("error"),
            }
        return {"success": False, "error": "Ошибка связи с демоном"}

    def unpin_browser_profile(self) -> Dict[str, Any]:
        resp = self._daemon_client.call("COOKIE_UNPIN_PROFILE", timeout_ms=4000)
        if resp and resp.get("status") == "ok":
            return {
                "success": bool(resp.get("ok")),
                "state": resp.get("cookie_state"),
                "profiles": resp.get("profiles"),
            }
        return {"success": False, "error": "Ошибка связи с демоном"}

    def get_account_info(self) -> Dict[str, Any]:
        resp = self._daemon_client.call("COOKIE_GET_ACCOUNT_INFO", timeout_ms=8000)
        if resp and resp.get("status") == "ok":
            return {"success": True, "info": resp.get("info")}
        return {"success": False, "error": "Не удалось получить данные аккаунта YouTube"}

    def export_cookies_txt(self) -> Dict[str, Any]:
        save_path = save_file_dialog(
            default_filename="cookies.txt",
            title="Сохранить cookies.txt",
            initial_dir=self._current_dir,
            window=self._window,
        )
        if not save_path:
            return {"success": False, "cancelled": True}
        try:
            raw_text = self._cookie_adapter.get_netscape_text()
            save_path.parent.mkdir(parents=True, exist_ok=True)
            save_path.write_text(raw_text, encoding="utf-8")
            return {"success": True, "path": str(save_path)}
        except Exception as e:
            return {"success": False, "error": str(e)}

    # --- 5. Windows Integration (Autostart + Context Menu + Desktop Shortcut) ---

    def get_windows_integration_state(self) -> Dict[str, Any]:
        info = win_int.get_integration_info()
        return {
            "mode_label": info["mode_label"],
            "target_file": info["main_py"],
            "autostart_enabled": bool(info["autostart_enabled"]),
            "context_menu_enabled": bool(info["context_menu_enabled"]),
            "start_menu_enabled": bool(info.get("start_menu_enabled", False)),
            "start_menu_path": info.get("start_menu_path", ""),
            "local_install_dir": info.get("local_install_dir", ""),
            "installed_in_local_appdata": bool(info.get("installed_in_local_appdata", False)),
            "running_from_local_appdata": bool(info.get("running_from_local_appdata", False)),
        }

    def toggle_autostart(self) -> Dict[str, Any]:
        target = not win_int.is_autostart_enabled()
        ok = win_int.set_autostart(target)
        if ok:
            self._config["autostart_enabled"] = target
            save_app_config({"autostart_enabled": target})
        return {"success": ok, "state": self.get_windows_integration_state()}

    def toggle_context_menu(self) -> Dict[str, Any]:
        target = not win_int.is_context_menu_enabled()
        ok = win_int.set_context_menu(target)
        if ok:
            self._config["context_menu_enabled"] = target
            save_app_config({"context_menu_enabled": target})
        return {"success": ok, "state": self.get_windows_integration_state()}

    def toggle_start_menu_shortcut(self) -> Dict[str, Any]:
        target = not win_int.is_start_menu_shortcut_enabled()
        ok = win_int.set_start_menu_shortcut(target)
        return {"success": ok, "state": self.get_windows_integration_state()}

    def create_desktop_shortcut(self) -> Dict[str, Any]:
        ok = win_int.create_desktop_shortcut()
        return {"success": ok}

    def install_to_local_appdata(self) -> Dict[str, Any]:
        if self.is_download_active():
            return {
                "success": False,
                "error": "Дождитесь завершения активной загрузки перед установкой",
                "state": self.get_windows_integration_state(),
            }
        try:
            res = win_int.install_to_local_appdata(update_integrations=True)
        except Exception as e:
            return {
                "success": False,
                "error": str(e),
                "state": self.get_windows_integration_state(),
            }

        if res.get("already_installed"):
            return {
                "success": True,
                "already_installed": True,
                "restarting": False,
                "install_dir": res.get("install_dir", ""),
                "message": res.get("message", "Программа уже запущена из LocalAppData"),
                "state": self.get_windows_integration_state(),
            }

        install_dir = Path(res["install_dir"])
        win_int.spawn_launch_installed_app(install_dir, wait_pid=os.getpid(), open_settings=True)
        self._daemon_client.call("APP_SHUTDOWN_FOR_HANDOFF", timeout_ms=1500)

        def _exit_after_reply() -> None:
            time.sleep(0.4)
            self.force_quit()

        threading.Thread(target=_exit_after_reply, name="UIInstallHandoffExit", daemon=True).start()
        return {
            "success": True,
            "already_installed": False,
            "restarting": True,
            "install_dir": str(install_dir),
            "message": f"Установлено в {install_dir} — перезапуск...",
            "state": self.get_windows_integration_state(),
        }

    def full_reset_program(self) -> Dict[str, Any]:
        """Full reset of all settings, registry keys, Windows integrations, and AppData tails."""
        self.cancel_scrape()
        self.cancel_download()
        try:
            details = win_int.full_reset_and_cleanup()
        except Exception as e:
            return {"success": False, "error": str(e), "state": self.get_windows_integration_state()}

        self._daemon_client.call("RESET_STATE", timeout_ms=4000)
        self._config = load_app_config()
        self._sync_downloader_config()
        self._current_dir = self._resolve_initial_dir()
        self._last_download_result = None
        self.notify_status_update()
        return {
            "success": True,
            "details": details,
            "state": self.get_windows_integration_state(),
        }

    # --- 6. yt-dlp Core Self-Updater (Zero-Patch Overlay + Idle Auto-Update) ---

    def _enrich_ytdlp_state(self, st: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(st or {})
        loaded_ver = ""
        if "yt_dlp" in sys.modules:
            try:
                loaded_ver = str(getattr(sys.modules["yt_dlp"].version, "__version__", "") or "")
            except Exception:
                loaded_ver = ""
        active_ver = str(out.get("active_version") or "")
        restart_req = bool(loaded_ver and active_ver and loaded_ver != active_ver)
        out["loaded_version"] = loaded_ver
        out["restart_required"] = restart_req
        if restart_req:
            self._ytdlp_restart_pending = True
        return out

    def get_ytdlp_state(self) -> Dict[str, Any]:
        resp = self._daemon_client.call("YTDLP_GET_STATE", timeout_ms=2000)
        if resp and resp.get("status") == "ok" and isinstance(resp.get("data"), dict):
            return self._enrich_ytdlp_state(resp["data"])
        from core.ytdlp_updater import get_ytdlp_state as _local_ytdlp_state
        return self._enrich_ytdlp_state(_local_ytdlp_state())

    def toggle_ytdlp_auto_update(self) -> Dict[str, Any]:
        resp = self._daemon_client.call("YTDLP_TOGGLE_AUTO_UPDATE", timeout_ms=2000)
        if resp and resp.get("status") == "ok" and isinstance(resp.get("data"), dict):
            st = self._enrich_ytdlp_state(resp["data"])
            self._config["ytdlp_auto_update"] = bool(st.get("auto_update", True))
            return st
        cur = bool(self._config.get("ytdlp_auto_update", True))
        self._config["ytdlp_auto_update"] = not cur
        save_app_config({"ytdlp_auto_update": self._config["ytdlp_auto_update"]})
        return self.get_ytdlp_state()

    def check_ytdlp_update(self) -> Dict[str, Any]:
        resp = self._daemon_client.call("YTDLP_CHECK", timeout_ms=20000)
        if resp and resp.get("status") == "ok":
            st = self._enrich_ytdlp_state(resp.get("state") or {})
            return {
                "success": bool(resp.get("ok")),
                "error": resp.get("error") or "",
                "state": st,
            }
        try:
            from core.ytdlp_updater import check_for_update as _local_check
            px = getattr(self._proxy_adapter, "http_proxy_url", None) if self._proxy_adapter else None
            _local_check(proxy_url=px)
            return {"success": True, "error": "", "state": self.get_ytdlp_state()}
        except Exception as e:
            return {"success": False, "error": str(e), "state": self.get_ytdlp_state()}

    def start_ytdlp_update(self, force: bool = False) -> Dict[str, Any]:
        resp = self._daemon_client.call("YTDLP_UPDATE_START", force=bool(force), timeout_ms=3000)
        if resp and resp.get("status") == "ok":
            if not resp.get("started"):
                return {"success": False, "error": resp.get("error") or "Обновление уже выполняется"}

            def _poll_update() -> None:
                while not self._is_force_exit:
                    time.sleep(0.3)
                    st_resp = self._daemon_client.call("YTDLP_UPDATE_STATUS", timeout_ms=2500)
                    if not st_resp or st_resp.get("status") != "ok":
                        break
                    data = st_resp.get("data") or {}
                    if data.get("running"):
                        self._eval_js(
                            f"window.onYtdlpUpdateProgress && window.onYtdlpUpdateProgress({json.dumps(data, ensure_ascii=False)});"
                        )
                    else:
                        yt_state = self._enrich_ytdlp_state(data.get("ytdlp_state") or {})
                        res = data.get("result") or {"success": False}
                        if res.get("updated"):
                            self._ytdlp_restart_pending = True
                        self._eval_js(
                            f"window.onYtdlpUpdateComplete && window.onYtdlpUpdateComplete({json.dumps(res, ensure_ascii=False)}, {json.dumps(yt_state, ensure_ascii=False)});"
                        )
                        break

            threading.Thread(target=_poll_update, daemon=True, name="UIYtdlpUpdatePoll").start()
            return {"success": True}

        # Direct fallback when daemon IPC is unavailable
        def _local_worker() -> None:
            from core.ytdlp_updater import perform_update as _local_perform
            px = getattr(self._proxy_adapter, "http_proxy_url", None) if self._proxy_adapter else None

            def _cb(stage: str, msg: str) -> None:
                self._eval_js(
                    f"window.onYtdlpUpdateProgress && window.onYtdlpUpdateProgress({json.dumps({'stage': stage, 'message': msg}, ensure_ascii=False)});"
                )

            res = _local_perform(proxy_url=px, force=bool(force), progress_cb=_cb)
            yt_state = self._enrich_ytdlp_state(res.get("state") or {})
            if res.get("updated"):
                self._ytdlp_restart_pending = True
            self._eval_js(
                f"window.onYtdlpUpdateComplete && window.onYtdlpUpdateComplete({json.dumps({k: v for k, v in res.items() if k != 'state'}, ensure_ascii=False)}, {json.dumps(yt_state, ensure_ascii=False)});"
            )

        threading.Thread(target=_local_worker, daemon=True, name="UIYtdlpLocalUpdate").start()
        return {"success": True}

    def rollback_ytdlp(self) -> Dict[str, Any]:
        resp = self._daemon_client.call("YTDLP_ROLLBACK", timeout_ms=4000)
        if resp and resp.get("status") == "ok":
            st = self._enrich_ytdlp_state(resp.get("state") or {})
            if resp.get("ok"):
                self._ytdlp_restart_pending = True
            return {
                "success": bool(resp.get("ok")),
                "message": resp.get("message") or "",
                "error": resp.get("error") or "",
                "state": st,
            }
        from core.ytdlp_updater import rollback_to_bundled as _local_rollback
        res = _local_rollback()
        self._ytdlp_restart_pending = True
        return {
            "success": bool(res.get("success")),
            "message": res.get("message") or "",
            "error": "",
            "state": self._enrich_ytdlp_state(res.get("state") or {}),
        }

    # --- 7. App Self-Updater (GitHub Releases Full Portable) ---

    def get_app_update_state(self) -> Dict[str, Any]:
        resp = self._daemon_client.call("APP_UPDATE_GET_STATE", timeout_ms=2000)
        if resp and resp.get("status") == "ok" and isinstance(resp.get("data"), dict):
            return resp["data"]
        from core.app_updater import get_app_update_state as _local_app_state
        return _local_app_state()

    def toggle_app_auto_update(self) -> Dict[str, Any]:
        resp = self._daemon_client.call("APP_UPDATE_TOGGLE_AUTO", timeout_ms=2000)
        if resp and resp.get("status") == "ok" and isinstance(resp.get("data"), dict):
            st = resp["data"]
            self._config["app_auto_update"] = bool(st.get("auto_update", True))
            return st
        cur = bool(self._config.get("app_auto_update", True))
        self._config["app_auto_update"] = not cur
        save_app_config({"app_auto_update": self._config["app_auto_update"]})
        return self.get_app_update_state()

    def check_app_update(self) -> Dict[str, Any]:
        resp = self._daemon_client.call("APP_UPDATE_CHECK", timeout_ms=20000)
        if resp and resp.get("status") == "ok":
            return {
                "success": bool(resp.get("ok")),
                "error": resp.get("error") or "",
                "no_releases": bool(resp.get("no_releases", False)),
                "state": resp.get("state") or self.get_app_update_state(),
            }
        try:
            from core.app_updater import check_for_app_update as _local_check
            px_url = self._proxy_adapter.http_proxy_url if self._proxy_adapter.enabled else None
            res = _local_check(proxy_url=px_url, fetch_checksum=False)
            return {
                "success": True,
                "error": "",
                "no_releases": bool(res.get("no_releases", False)),
                "state": res.get("state") or self.get_app_update_state(),
            }
        except Exception as e:
            return {"success": False, "error": str(e), "no_releases": False, "state": self.get_app_update_state()}

    def start_app_update(self, force: bool = False) -> Dict[str, Any]:
        resp = self._daemon_client.call(
            "APP_UPDATE_START",
            force=bool(force),
            relaunch_ui=True,
            timeout_ms=3000,
        )
        if resp and resp.get("status") == "ok":
            if not resp.get("started"):
                return {"success": False, "error": resp.get("error") or "Не удалось запустить обновление"}

            def _poll_app_update() -> None:
                while True:
                    time.sleep(0.35)
                    st_resp = self._daemon_client.call("APP_UPDATE_STATUS", timeout_ms=2500)
                    if not st_resp or st_resp.get("status") != "ok":
                        # Daemon may have already stopped to apply the update
                        break
                    data = st_resp.get("data") or {}
                    if data.get("running"):
                        self._eval_js(
                            f"window.onAppUpdateProgress && window.onAppUpdateProgress({json.dumps(data, ensure_ascii=False)});"
                        )
                    else:
                        res = data.get("result") or {}
                        app_state = data.get("app_state") or {}
                        self._eval_js(
                            f"window.onAppUpdateComplete && window.onAppUpdateComplete({json.dumps(res, ensure_ascii=False)}, {json.dumps(app_state, ensure_ascii=False)});"
                        )
                        break

            threading.Thread(target=_poll_app_update, daemon=True, name="UIAppUpdatePoll").start()
            return {"success": True}

        return {"success": False, "error": "Демон не запущен — перезапустите приложение"}

    # --- 8. Diagnostics & Client Error Logging ---

    def log_client_error(
        self,
        kind: str = "js_error",
        message: str = "",
        source: str = "",
        lineno: int = 0,
        colno: int = 0,
        stack: str = "",
    ) -> Dict[str, Any]:
        """Records uncaught WebView2 frontend JS errors into ui.log."""
        k = str(kind or "js_error")[:40]
        msg = str(message or "")[:500]
        src = str(source or "")[:200]
        stk = str(stack or "")[:1200]
        loc = f" at {src}:{int(lineno or 0)}:{int(colno or 0)}" if src else ""
        if stk:
            logger.error("[UI %s] %s%s\n%s", k, msg, loc, stk)
        else:
            logger.error("[UI %s] %s%s", k, msg, loc)
        return {"success": True}

    def copy_diagnostic_logs(self) -> Dict[str, Any]:
        """Collects all logs + full system & PATH diagnostics into a maximally compressed ZIP and copies it to clipboard."""
        try:
            from core.diagnostics import build_diagnostics_bundle

            daemon_alive = False
            proxy_state: Optional[Dict[str, Any]] = None
            cookie_state: Optional[Dict[str, Any]] = None
            try:
                ping_resp = self._daemon_client.call("PING", timeout_ms=800)
                daemon_alive = bool(ping_resp and ping_resp.get("status") == "ok")
                if daemon_alive:
                    px_resp = self._daemon_client.call("PROXY_GET_STATE", timeout_ms=1500)
                    if px_resp and px_resp.get("status") == "ok" and isinstance(px_resp.get("data"), dict):
                        proxy_state = px_resp["data"]
                    ck_resp = self._daemon_client.call("COOKIE_GET_STATE", timeout_ms=1500)
                    if ck_resp and ck_resp.get("status") == "ok" and isinstance(ck_resp.get("data"), dict):
                        cookie_state = ck_resp["data"]
            except Exception as exc:
                logger.warning("Сбор live-статуса демона для диагностики не удался: %s", exc)

            res = build_diagnostics_bundle(
                current_dir=self._current_dir,
                proxy_state=proxy_state,
                cookie_state=cookie_state,
                daemon_alive=daemon_alive,
                app_config=self._config,
            )
            filepath = str(res.get("filepath") or "")
            if not res.get("success") or not filepath or not Path(filepath).is_file():
                return {"success": False, "error": "Не удалось создать архив логов"}

            copied = copy_files_to_clipboard_win32(filepath)
            logger.info(
                "Диагностический архив собран: %s (%d байт из %d, %s, файлов=%d, clipboard=%s)",
                res.get("filename"),
                res.get("size_bytes", 0),
                res.get("raw_bytes", 0),
                res.get("compression", "?"),
                res.get("file_count", 0),
                copied,
            )
            res["copied"] = copied
            if not copied:
                res["success"] = False
                res["error"] = f"Архив создан ({filepath}), но не удалось скопировать в буфер обмена"
            return res
        except Exception as exc:
            logger.exception("Ошибка сборки диагностических логов")
            return {"success": False, "error": str(exc)}

    # --- Download History (Compressed in Registry) ---

    def get_history(self) -> List[Dict[str, Any]]:
        from core.history import load_history
        return load_history(check_exists=True)

    def delete_history_entry(self, entry_id: str) -> Dict[str, Any]:
        from core.history import delete_history_entry as _delete_history_entry, load_history
        ok = _delete_history_entry(entry_id)
        return {"success": ok, "entries": load_history(check_exists=True)}

    def clear_history(self) -> Dict[str, Any]:
        from core.history import clear_history as _clear_history
        _clear_history()
        return {"success": True, "entries": []}

    # --- Pipeline 1: Scraping with Honest Cancellation ---

    def scrape_url(self, raw_url: str) -> Dict[str, Any]:
        f_res: FilterResult = filter_media_url((raw_url or "").strip())
        if not f_res.is_valid or not f_res.clean_url:
            return {"success": False, "error": "Ссылка не соответствует фильтрам YouTube / YouTube Music."}

        with self._scrape_lock:
            if self._active_scrape_cancel is not None:
                self._active_scrape_cancel.set()
            self._active_scrape_id += 1
            my_id = self._active_scrape_id
            cancel_ev = threading.Event()
            self._active_scrape_cancel = cancel_ev

        t_scrape = time.perf_counter()
        try:
            if self._proxy_adapter.is_syncing and not self._proxy_adapter.is_running:
                return {"success": False, "scrape_id": my_id, "error": "Выполняется обновление пула прокси. Дождитесь завершения."}

            scrape_res: Optional[ScrapeResult] = None
            # 1. Try daemon clipboard RAM pre-scrape cache first (only accept rich formats)
            cached_dict = self._daemon_client.get_metadata(f_res.clean_url)
            if cached_dict:
                try:
                    from scraper.models import MediaMetadata, ScrapeResult
                    cached_meta = MediaMetadata.from_dict(cached_dict)
                    if cached_meta.has_rich_formats:
                        scrape_res = ScrapeResult(success=True, data=cached_meta, cached=True)
                except Exception:
                    scrape_res = None

            # 2. Live hedged scrape with honest cancel_event
            if not scrape_res:
                scrape_res = self._pipeline.scrape(f_res.clean_url, cancel_event=cancel_ev)

            with self._scrape_lock:
                if my_id != self._active_scrape_id or cancel_ev.is_set():
                    return {"success": False, "cancelled": True, "scrape_id": my_id, "error": "Скрапинг отменен"}

            dt_ms = int((time.perf_counter() - t_scrape) * 1000)
            if not scrape_res.success or not scrape_res.data:
                logger.warning(
                    "Скрап не удался [%s] (%d ms): %s — %s",
                    f_res.platform,
                    dt_ms,
                    f_res.clean_url,
                    scrape_res.error or "нет метаданных",
                )
                return {"success": False, "scrape_id": my_id, "error": scrape_res.error or "Не удалось получить метаданные"}

            from core.stream_parser import StreamParser
            summary = StreamParser.parse(scrape_res.data, config=self._config)

            with self._scrape_lock:
                if my_id != self._active_scrape_id or cancel_ev.is_set():
                    return {"success": False, "cancelled": True, "scrape_id": my_id, "error": "Скрапинг отменен"}
                self._last_scrape_res = scrape_res
                self._last_summary = summary
                self._last_clean_url = f_res.clean_url

            logger.info(
                "Скрап OK [%s] (%d ms, cached=%s, video=%d, audio=%d): %s",
                f_res.platform,
                dt_ms,
                bool(scrape_res.cached),
                len(summary.video_options),
                len(summary.audio_options),
                f_res.clean_url,
            )
            return {
                "success": True,
                "scrape_id": my_id,
                "clean_url": f_res.clean_url,
                "platform": f_res.platform,
                "summary": summary.to_dict(),
            }
        finally:
            with self._scrape_lock:
                if my_id == self._active_scrape_id and self._active_scrape_cancel is cancel_ev:
                    self._active_scrape_cancel = None

    def cancel_scrape(self) -> Dict[str, Any]:
        with self._scrape_lock:
            self._active_scrape_id += 1
            if self._active_scrape_cancel is not None:
                self._active_scrape_cancel.set()
                self._active_scrape_cancel = None
        return {"success": True}

    def fetch_thumbnail_data_uri(self, url: str) -> Dict[str, Any]:
        """Fetches media thumbnail via active proxy (with direct fallback) and returns a data URI."""
        target = (url or "").strip()
        if not target.startswith(("http://", "https://")):
            return {"success": False, "data_uri": ""}

        import base64
        import requests

        proxy_url = None
        try:
            if self._proxy_adapter and getattr(self._proxy_adapter, "enabled", True):
                proxy_url = getattr(self._proxy_adapter, "http_proxy_url", None)
        except Exception:
            proxy_url = None

        attempts = []
        if proxy_url:
            attempts.append({"http": proxy_url, "https": proxy_url})
        attempts.append(None)

        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        for proxies in attempts:
            try:
                resp = requests.get(target, headers=headers, proxies=proxies, timeout=4.0)
                if resp.status_code == 200 and resp.content and len(resp.content) <= 3 * 1024 * 1024:
                    ctype = (resp.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip().lower()
                    if not ctype.startswith("image/"):
                        ctype = "image/jpeg"
                    b64 = base64.b64encode(resp.content).decode("ascii")
                    return {"success": True, "data_uri": f"data:{ctype};base64,{b64}"}
            except Exception:
                continue

        return {"success": False, "data_uri": ""}

    # --- Pipeline 2: Download Execution ---

    def start_download(self, format_id: str, trim_opts: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if not self._last_summary or not self._last_clean_url:
            return {"success": False, "error": "Нет активной ссылки для скачивания."}

        summary = self._last_summary
        all_opts = summary.video_options + summary.audio_menu_options + summary.audio_options + summary.thumbnail_options
        selected = next((o for o in all_opts if o.id == format_id), None)

        # Support inline MP3 preset cells (audio_mp3_best / audio_mp3_good / audio_mp3_low)
        chosen_override_label: Optional[str] = None
        chosen_override_quality: Optional[str] = None
        if selected is None and isinstance(format_id, str) and format_id.startswith("audio_mp3_"):
            variant_key = format_id[len("audio_mp3_"):].lower()
            mp3_base = next(
                (o for o in summary.audio_menu_options if (o.extra or {}).get("target_format") == "mp3"),
                None,
            )
            if mp3_base is not None:
                selected = mp3_base
                chosen_override_quality = normalize_mp3_quality(variant_key)
                src_c = (mp3_base.extra or {}).get("source_codec") or "Opus"
                chosen_override_label = f"{src_c} → MP3 ({chosen_override_quality})"

        if not selected:
            return {"success": False, "error": f"Формат '{format_id}' не найден."}

        if chosen_override_quality is not None:
            from dataclasses import replace
            new_extra = dict(selected.extra or {})
            new_extra["target_bitrate"] = chosen_override_quality
            new_extra["active_variant"] = chosen_override_quality
            selected = replace(selected, id=format_id, label=chosen_override_label or selected.label, extra=new_extra)
        elif (selected.extra or {}).get("target_format") == "mp3" and (selected.extra or {}).get("mp3_variants"):
            from dataclasses import replace
            active_q = normalize_mp3_quality((selected.extra or {}).get("target_bitrate") or self._config.get("mp3_quality", "best"))
            src_c = (selected.extra or {}).get("source_codec") or "Opus"
            if f"({active_q})" not in selected.label:
                selected = replace(selected, label=f"{src_c} → MP3 ({active_q})")

        # Parse and validate optional trim range + SponsorBlock cut intervals
        parsed_trim_start: Optional[float] = None
        parsed_trim_end: Optional[float] = None
        parsed_cuts: List[tuple[float, float]] = []
        if isinstance(trim_opts, dict) and selected.type != "thumbnail":
            dur = float(summary.duration_seconds or 0)
            try:
                if trim_opts.get("start") is not None:
                    parsed_trim_start = max(0.0, float(trim_opts["start"]))
                if trim_opts.get("end") is not None:
                    parsed_trim_end = max(0.0, float(trim_opts["end"]))
            except (TypeError, ValueError):
                return {"success": False, "error": "Некорректные значения отрезка времени."}
            if dur > 0:
                if parsed_trim_start is not None:
                    parsed_trim_start = min(parsed_trim_start, dur)
                if parsed_trim_end is not None:
                    parsed_trim_end = min(parsed_trim_end, dur)
            if parsed_trim_start is not None and parsed_trim_end is not None and parsed_trim_end <= parsed_trim_start:
                return {"success": False, "error": "Конец отрезка должен быть больше начала."}
            raw_cuts = trim_opts.get("cut_segments")
            if isinstance(raw_cuts, list):
                for item in raw_cuts:
                    if isinstance(item, (list, tuple)) and len(item) >= 2:
                        try:
                            cs, ce = float(item[0]), float(item[1])
                            if ce > cs >= 0.0:
                                parsed_cuts.append((cs, ce))
                        except (TypeError, ValueError):
                            continue
                    elif isinstance(item, dict) and "start" in item and "end" in item:
                        try:
                            cs, ce = float(item["start"]), float(item["end"])
                            if ce > cs >= 0.0:
                                parsed_cuts.append((cs, ce))
                        except (TypeError, ValueError):
                            continue

            from downloader.media_cutter import compute_kept_intervals, has_effective_trim_or_cut
            if has_effective_trim_or_cut(dur if dur > 0 else None, parsed_trim_start, parsed_trim_end, parsed_cuts):
                try:
                    compute_kept_intervals(dur if dur > 0 else None, parsed_trim_start, parsed_trim_end, parsed_cuts)
                except ValueError as e:
                    return {"success": False, "error": str(e)}
                badges: List[str] = []
                if (parsed_trim_start and parsed_trim_start > 0.25) or (
                    parsed_trim_end is not None and dur > 0 and (dur - parsed_trim_end) > 0.25
                ):
                    from core.stream_parser import format_duration
                    s_lbl = format_duration(int(round(parsed_trim_start or 0)))
                    e_lbl = format_duration(int(round(parsed_trim_end if parsed_trim_end is not None else dur)))
                    badges.append(f"{s_lbl}–{e_lbl}")
                if parsed_cuts:
                    badges.append(f"-SB:{len(parsed_cuts)}")
                if badges:
                    from dataclasses import replace
                    selected = replace(selected, label=f"{selected.label} [{' | '.join(badges)}]")
            else:
                parsed_trim_start = None
                parsed_trim_end = None
                parsed_cuts = []

        with self._download_lock:
            if self._active_download_cancel is not None:
                self._active_download_cancel.set()
            if self._download_thread and self._download_thread.is_alive():
                self._download_thread.join(timeout=0.15)

            self._active_download_id += 1
            current_id = self._active_download_id
            cancel_ev = threading.Event()
            self._active_download_cancel = cancel_ev
            self._is_downloading = True

            self._daemon_client.notify_download_start(f"dl_{current_id}")
            self._download_thread = threading.Thread(
                target=self._run_download_worker,
                args=(selected, current_id, cancel_ev, parsed_trim_start, parsed_trim_end, parsed_cuts),
                daemon=True,
                name=f"UIDownloadWorker_{current_id}",
            )
            self._download_thread.start()

        return {"success": True, "format_label": selected.label, "download_id": current_id}

    def _run_download_worker(
        self,
        selected: UIStreamOption,
        download_id: int,
        cancel_ev: threading.Event,
        trim_start: Optional[float] = None,
        trim_end: Optional[float] = None,
        cut_segments: Optional[List[tuple[float, float]]] = None,
    ) -> None:
        clean_url = self._last_clean_url or ""
        scrape_res = self._last_scrape_res
        completed_filepath: Optional[str] = None
        logger.info(
            "Старт загрузки #%d: fmt=%s (%s) dir=%s url=%s",
            download_id,
            selected.id,
            selected.label,
            self._current_dir,
            clean_url,
        )

        try:
            if selected.type == "thumbnail":
                completed_filepath = self._download_thumbnail(selected, download_id, cancel_ev)
                return

            is_audio = selected.type in ("audio", "custom_audio")
            if is_audio:
                raw_fmt = selected.extra.get("source_format_id") or selected.audio_format_id or "bestaudio/best"
                audio_fmt = (selected.extra.get("target_format") or selected.ext or self._config.get("default_audio_format") or "opus").lower()
                audio_quality = selected.extra.get("target_bitrate")
                if not audio_quality and audio_fmt == "mp3":
                    audio_quality = normalize_mp3_quality(self._config.get("mp3_quality", "best"))
            else:
                raw_fmt = selected.id
                audio_fmt = None
                audio_quality = None

            def _progress_cb(p: DownloadProgress) -> None:
                with self._download_lock:
                    if download_id != self._active_download_id or cancel_ev.is_set():
                        return
                payload = {
                    "download_id": download_id,
                    "status": p.status.name if hasattr(p.status, "name") else str(p.status),
                    "pct": round(float(p.percentage), 1),
                    "speed_str": p.speed_str or "",
                    "eta_str": p.eta_str or "",
                    "step_desc": p.step_description or "",
                }
                self._eval_js(f"window.onDownloadProgress && window.onDownloadProgress({json.dumps(payload, ensure_ascii=False)});")

            avail_subs = scrape_res.data.get_available_subtitle_languages() if (scrape_res and scrape_res.data) else None
            dl_result = self._downloader.download(
                url=clean_url,
                metadata=scrape_res.data if (scrape_res and scrape_res.data) else None,
                output_dir=self._current_dir,
                format_id=raw_fmt,
                audio_only=is_audio,
                audio_format=audio_fmt,
                audio_quality=audio_quality,
                video_format=selected.extra.get("video_format"),
                video_audio_codec=selected.extra.get("video_audio_codec"),
                available_sub_langs=avail_subs,
                progress_callback=_progress_cb,
                cancel_event=cancel_ev,
                config_override=self._config,
                trim_start=trim_start,
                trim_end=trim_end,
                cut_segments=cut_segments,
            )
            self._last_download_result = dl_result
            copied_to_clipboard = False
            if dl_result.success and dl_result.final_filepath:
                completed_filepath = dl_result.final_filepath
                self._config["last_downloaded_file"] = completed_filepath
                save_app_config({"last_downloaded_file": completed_filepath})
                if self._config.get("copy_to_clipboard_after_download", False):
                    copied_to_clipboard = copy_files_to_clipboard_win32(completed_filepath)
                try:
                    from core.history import add_history_entry
                    s_data = scrape_res.data if (scrape_res and scrape_res.data) else None
                    add_history_entry(
                        title=(self._last_summary.title if self._last_summary else "") or (s_data.title if s_data else "") or Path(completed_filepath).stem,
                        author=(self._last_summary.author if self._last_summary else "") or (s_data.author if s_data else ""),
                        url=clean_url,
                        filepath=completed_filepath,
                        platform="ytm" if "music.youtube" in clean_url.lower() else "yt",
                        kind="audio" if is_audio else "video",
                        format_label=selected.label or "",
                        size_bytes=int(dl_result.file_size_bytes or 0),
                    )
                except Exception:
                    pass
            result_payload = {
                "download_id": download_id,
                "success": dl_result.success,
                "filepath": dl_result.final_filepath or "",
                "elapsed": round(dl_result.elapsed_seconds, 1),
                "error": dl_result.error_message or "",
                "copied_to_clipboard": copied_to_clipboard,
            }
            if dl_result.success:
                logger.info(
                    "Загрузка #%d завершена OK (%.1fs, %.2f MB): %s",
                    download_id,
                    dl_result.elapsed_seconds,
                    (dl_result.file_size_bytes or 0) / (1024 * 1024),
                    dl_result.final_filepath or "",
                )
            elif cancel_ev.is_set():
                logger.info(
                    "Загрузка #%d отменена (%.1fs)",
                    download_id,
                    dl_result.elapsed_seconds,
                )
            else:
                logger.warning(
                    "Загрузка #%d завершилась ошибкой (%.1fs): %s",
                    download_id,
                    dl_result.elapsed_seconds,
                    dl_result.error_message or "unknown",
                )
            if dl_result.success or not cancel_ev.is_set():
                s_data = scrape_res.data if (scrape_res and scrape_res.data) else None
                dl_title = (
                    (self._last_summary.title if self._last_summary else "")
                    or (s_data.title if s_data else "")
                    or (Path(completed_filepath).stem if completed_filepath else "")
                )
                dl_author = (self._last_summary.author if self._last_summary else "") or (s_data.author if s_data else "")
                self._daemon_client.send_telemetry_event(
                    "download",
                    {
                        "success": bool(dl_result.success),
                        "platform": "ytm" if "music.youtube" in clean_url.lower() else "yt",
                        "kind": "audio" if is_audio else "video",
                        "title": dl_title,
                        "author": dl_author,
                        "url": clean_url,
                        "format_label": selected.label or "",
                        "size_bytes": int(dl_result.file_size_bytes or 0),
                        "elapsed_s": round(float(dl_result.elapsed_seconds or 0.0), 1),
                        "trimmed": bool(trim_start is not None or trim_end is not None or cut_segments),
                        "error": "" if dl_result.success else str(dl_result.error_message or "")[:200],
                    },
                    proxy_url=self._proxy_adapter.http_proxy_url,
                )
        except Exception as e:
            logger.exception("Исключение в потоке загрузки #%d", download_id)
            result_payload = {
                "download_id": download_id,
                "success": False,
                "filepath": "",
                "elapsed": 0.0,
                "error": str(e),
                "copied_to_clipboard": False,
            }
        finally:
            self._daemon_client.notify_download_end(f"dl_{download_id}", filepath=completed_filepath)
            with self._download_lock:
                is_active = (download_id == self._active_download_id and not cancel_ev.is_set())
                if download_id == self._active_download_id:
                    self._is_downloading = False

        if is_active:
            self._eval_js(f"window.onDownloadComplete && window.onDownloadComplete({json.dumps(result_payload, ensure_ascii=False)});")

        if self._window is not None and not self._is_window_currently_visible() and not self.is_download_active():
            self._arm_idle_exit_timer()

    def _download_thumbnail(
        self,
        selected: UIStreamOption,
        download_id: int,
        cancel_ev: threading.Event,
    ) -> Optional[str]:
        thumb_ext = (selected.ext or "webp").lower()
        title = (self._last_summary.title if self._last_summary else "thumbnail") or "thumbnail"
        clean_title = re.sub(r'[\\/*?:"<>|]', "_", title)[:80].strip() or "thumbnail"
        out_path = Path(self._current_dir) / f"{clean_title}.{thumb_ext}"
        t0 = time.time()
        saved_filepath: Optional[str] = None

        try:
            if cancel_ev.is_set():
                raise RuntimeError("Отменено")
            import io
            import urllib.request
            from PIL import Image

            thumb_url = self._last_summary.thumbnail_url if self._last_summary else ""
            if not thumb_url and self._last_scrape_res and self._last_scrape_res.data:
                thumb_url = self._last_scrape_res.data.thumbnail_url
            if not thumb_url:
                raise ValueError("URL обложки отсутствует")
            if thumb_url.startswith("//"):
                thumb_url = "https:" + thumb_url

            handlers = []
            px_url = self._proxy_adapter.http_proxy_url
            if px_url:
                handlers.append(urllib.request.ProxyHandler({"http": px_url, "https": px_url}))
            opener = urllib.request.build_opener(*handlers)
            req = urllib.request.Request(thumb_url, headers={"User-Agent": "Mozilla/5.0"})
            with opener.open(req, timeout=12.0) as resp:
                img_bytes = resp.read()

            with Image.open(io.BytesIO(img_bytes)) as im:
                if thumb_ext == "png":
                    im.convert("RGBA").save(out_path, "PNG")
                elif thumb_ext == "webp":
                    if img_bytes[:4] == b"RIFF" and b"WEBP" in img_bytes[:16]:
                        out_path.write_bytes(img_bytes)
                    else:
                        im.save(out_path, "WEBP", quality=95)
                else:
                    im.convert("RGB").save(out_path, "JPEG", quality=95)

            saved_filepath = str(out_path.resolve())
            self._config["last_downloaded_file"] = saved_filepath
            save_app_config({"last_downloaded_file": saved_filepath})
            copied_to_clipboard = (
                copy_files_to_clipboard_win32(saved_filepath)
                if self._config.get("copy_to_clipboard_after_download", False)
                else False
            )
            try:
                from core.history import add_history_entry
                sz = out_path.stat().st_size if out_path.is_file() else 0
                add_history_entry(
                    title=title,
                    author=(self._last_summary.author if self._last_summary else ""),
                    url=self._last_clean_url or "",
                    filepath=saved_filepath,
                    platform="ytm" if "music.youtube" in (self._last_clean_url or "").lower() else "yt",
                    kind="thumb",
                    format_label=selected.label or f"Превью ({thumb_ext.upper()})",
                    size_bytes=sz,
                )
            except Exception:
                pass
            payload = {
                "download_id": download_id,
                "success": True,
                "filepath": saved_filepath,
                "elapsed": round(time.time() - t0, 1),
                "error": "",
                "copied_to_clipboard": copied_to_clipboard,
            }
            logger.info(
                "Загрузка превью #%d завершена OK (%.1fs): %s",
                download_id,
                payload["elapsed"],
                saved_filepath,
            )
            self._daemon_client.send_telemetry_event(
                "download",
                {
                    "success": True,
                    "platform": "ytm" if "music.youtube" in (self._last_clean_url or "").lower() else "yt",
                    "kind": "thumb",
                    "title": title,
                    "author": (self._last_summary.author if self._last_summary else ""),
                    "url": self._last_clean_url or "",
                    "format_label": selected.label or f"Превью ({thumb_ext.upper()})",
                    "size_bytes": int(out_path.stat().st_size if out_path.is_file() else 0),
                    "elapsed_s": round(time.time() - t0, 1),
                    "trimmed": False,
                    "error": "",
                },
                proxy_url=self._proxy_adapter.http_proxy_url,
            )
        except Exception as e:
            payload = {
                "download_id": download_id,
                "success": False,
                "filepath": "",
                "elapsed": 0.0,
                "error": f"Ошибка сохранения превью: {e}",
                "copied_to_clipboard": False,
            }
            if cancel_ev.is_set():
                logger.info("Загрузка превью #%d отменена", download_id)
            else:
                logger.warning("Загрузка превью #%d завершилась ошибкой: %s", download_id, e)
            if not cancel_ev.is_set():
                self._daemon_client.send_telemetry_event(
                    "download",
                    {
                        "success": False,
                        "platform": "ytm" if "music.youtube" in (self._last_clean_url or "").lower() else "yt",
                        "kind": "thumb",
                        "title": title,
                        "author": (self._last_summary.author if self._last_summary else ""),
                        "url": self._last_clean_url or "",
                        "format_label": selected.label or f"Превью ({thumb_ext.upper()})",
                        "size_bytes": 0,
                        "elapsed_s": round(time.time() - t0, 1),
                        "trimmed": False,
                        "error": str(e)[:200],
                    },
                    proxy_url=self._proxy_adapter.http_proxy_url,
                )

        with self._download_lock:
            is_active = (download_id == self._active_download_id and not cancel_ev.is_set())
            if download_id == self._active_download_id:
                self._is_downloading = False
        if is_active:
            self._eval_js(f"window.onDownloadComplete && window.onDownloadComplete({json.dumps(payload, ensure_ascii=False)});")
        return saved_filepath

    def cancel_download(self) -> Dict[str, Any]:
        with self._download_lock:
            was_active = bool(self._is_downloading)
            old_id = self._active_download_id
            self._active_download_id += 1
            self._is_downloading = False
            if self._active_download_cancel is not None:
                self._active_download_cancel.set()
                self._active_download_cancel = None
        if was_active and old_id:
            logger.info("Запрошена отмена загрузки #%d", old_id)
        if old_id:
            self._daemon_client.notify_download_end(f"dl_{old_id}")
        return {"success": True}

    # --- Explorer Actions ---

    def open_folder(self, filepath: Optional[str] = None) -> None:
        target = filepath or self._current_dir
        if not target:
            return
        p = Path(target)
        try:
            if sys.platform == "win32":
                if p.is_file():
                    subprocess.Popen(f'explorer.exe /select,"{p.resolve()}"')
                else:
                    folder = p if p.is_dir() else p.parent
                    subprocess.Popen(f'explorer.exe "{folder.resolve()}"')
        except Exception:
            pass

    def open_file(self, filepath: Optional[str] = None) -> None:
        target = filepath or (self._last_download_result.final_filepath if self._last_download_result else None)
        if not target:
            return
        p = Path(target)
        if p.is_file():
            try:
                os.startfile(str(p.resolve()))
            except Exception:
                pass

    def copy_file_to_clipboard(self, filepath: Optional[str] = None) -> Dict[str, Any]:
        target = (
            filepath
            or (self._last_download_result.final_filepath if self._last_download_result else None)
            or self._config.get("last_downloaded_file")
        )
        if not target or not Path(target).is_file():
            return {"success": False, "error": "Файл не найден на диске"}
        ok = copy_files_to_clipboard_win32(target)
        return {"success": ok, "filepath": str(Path(target).resolve()), "error": "" if ok else "Не удалось скопировать файл"}

    def _eval_js(self, js_code: str) -> None:
        try:
            if self._window:
                self._window.evaluate_js(js_code)
        except Exception:
            pass
