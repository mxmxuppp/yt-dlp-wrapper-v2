# -*- coding: utf-8 -*-
r"""
daemon/app_daemon.py
Resident background Daemon for yt-dlp-wrapper v2:
- Single owner of ProxyManager (_libbox.pyd) and CookieManager.
- Native Win32 Tray + event-driven WM_CLIPBOARDUPDATE pre-scraper (0% CPU idle).
- Single JSON Named Pipe IPC server (\\.\pipe\yt_dlp_wrapper_daemon).
- Zero heavy imports (no pywebview, pythonnet, yt_dlp, PIL, mutagen, tkinter, quickjs).
- Trims working set via EmptyWorkingSet after startup and background tasks.
"""

from __future__ import annotations

import os
import gc
import sys
import time
import logging
import threading
import subprocess
from dataclasses import asdict
from pathlib import Path
from typing import Optional, Dict, Any, List, Set

from core.paths import get_project_root
from core.registry_store import RegistryStore, get_registry_store
from core.telemetry import send_event_async, track_daily_heartbeat_if_due, track_daemon_start
from daemon.pipe_ipc import (
    DAEMON_PIPE_NAME,
    UI_PIPE_NAME,
    PipeServer,
    try_show_existing_ui,
    send_quit_to_ui,
)
from daemon.singleton import AppSingleton
from daemon.win32_tray import Win32DaemonTray
from daemon.clipboard_engine import ClipboardEngine, get_clipboard_text_win32, copy_files_to_clipboard_win32
from daemon.proxy_supervisor import ProxySupervisor, USER_INACTIVITY_THRESHOLD
from daemon.cookie_supervisor import CookieSupervisor
from daemon.ytdlp_supervisor import YtdlpSupervisor
from daemon.app_update_supervisor import AppUpdateSupervisor
from network.proxy_manager import ProxyManager
from auth.cookie_manager import CookieManager
from auth import cookhook
from ui.filters import filter_media_url
from system.windows_integration import get_target_silent_executable, get_main_py_path

logger = logging.getLogger("daemon.app_daemon")

# Passive status/polling IPC commands must NOT reset idle timers for background supervisors.
_PASSIVE_IPC_CMDS = frozenset({
    "PING",
    "GET_STATE",
    "PROXY_GET_STATE",
    "PROXY_SYNC_STATUS",
    "PROXY_MEASURE_PINGS",
    "COOKIE_EXTRACT_STATUS",
    "YTDLP_UPDATE_STATUS",
    "APP_UPDATE_STATUS",
    "TELEMETRY_EVENT",
})


def trim_current_process_memory() -> None:
    """Collects Python garbage and calls EmptyWorkingSet on the current process to keep background RAM minimal."""
    try:
        gc.collect()
    except Exception:
        pass
    if sys.platform != "win32":
        return
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi.EmptyWorkingSet.argtypes = [ctypes.c_void_p]
        psapi.EmptyWorkingSet.restype = ctypes.c_bool
        psapi.EmptyWorkingSet(k32.GetCurrentProcess())
    except Exception:
        pass


class AppDaemon:
    """Resident background service orchestrator."""

    def __init__(
        self,
        verbose: bool = False,
        store: Optional[RegistryStore] = None,
        pipe_name: str = DAEMON_PIPE_NAME,
        ui_pipe_name: str = UI_PIPE_NAME,
        enable_tray: bool = True,
        singleton: Optional[AppSingleton] = None,
    ):
        self.verbose = verbose or ("--verbose" in sys.argv or "-v" in sys.argv)
        self.store = store or get_registry_store()
        self.pipe_name = pipe_name
        self.ui_pipe_name = ui_pipe_name
        self.enable_tray = enable_tray
        self.singleton = singleton or AppSingleton()

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._is_running = False
        self._active_downloads: Set[str] = set()
        self._last_downloaded_file: str = self.store.get_str("Settings", "LastDownloadedFile", "")

        # Single-owner managers
        self.proxy_manager = ProxyManager(store=self.store, auto_start=False)
        self.cookie_manager = CookieManager(store=self.store)

        self.proxy_supervisor = ProxySupervisor(
            proxy_manager=self.proxy_manager,
            active_downloads_fn=self.get_active_downloads_count,
            on_status_change=self._refresh_tray_status,
            on_after_work=trim_current_process_memory,
        )
        self.cookie_supervisor = CookieSupervisor(
            cookie_manager=self.cookie_manager,
            active_downloads_fn=self.get_active_downloads_count,
            user_idle_fn=self._is_user_idle,
            proxy_url_fn=self._get_scraper_proxy_url,
            on_status_change=self._refresh_tray_status,
            on_after_work=trim_current_process_memory,
        )
        self.ytdlp_supervisor = YtdlpSupervisor(
            store=self.store,
            proxy_fn=self._get_scraper_proxy_url,
            active_downloads_fn=self.get_active_downloads_count,
            user_idle_fn=self._is_user_idle,
            on_after_work=trim_current_process_memory,
        )
        self.app_update_supervisor = AppUpdateSupervisor(
            store=self.store,
            proxy_fn=self._get_scraper_proxy_url,
            active_downloads_fn=self.get_active_downloads_count,
            on_request_restart=self.stop,
            on_after_work=trim_current_process_memory,
        )
        self.clipboard_engine = ClipboardEngine(
            proxy_fn=self._get_scraper_proxy_url,
            cookie_manager=self.cookie_manager,
            direct_allowed_fn=self.proxy_manager.is_direct_allowed,
            on_after_scrape=trim_current_process_memory,
        )

        # Async background job state (sync & cookhook progress polled by UI over pipe)
        self._sync_state: Dict[str, Any] = {"running": False, "stage": "idle", "current": 0, "total": 0, "working": 0, "result": None}
        self._cookhook_state: Dict[str, Any] = {"running": False, "events": [], "result": None}
        self._cached_profiles: List[Any] = []
        self._cached_profiles_ts: float = 0.0
        self._cached_shortcuts: List[Any] = []
        self._telemetry_timer: Optional[threading.Timer] = None

        self.pipe_server = PipeServer(
            pipe_name=self.pipe_name,
            handler=self._handle_ipc_command,
            thread_name="DaemonPipeServer",
        )

        self.tray: Optional[Win32DaemonTray] = None
        if self.enable_tray:
            self.tray = Win32DaemonTray(
                on_open_ui=self.open_ui_from_tray,
                on_open_settings=self.open_settings_from_tray,
                on_download_audio=self.download_audio_from_tray,
                on_download_video=self.download_video_from_tray,
                on_copy_last_download=self.copy_last_download_from_tray,
                get_last_download_path=self.get_last_download_path,
                on_toggle_proxy=self.toggle_proxy_from_tray,
                on_clipboard_update=self.clipboard_engine.on_clipboard_event,
                on_exit=self.stop,
            )

    @property
    def is_running(self) -> bool:
        return self._is_running

    def wait(self, timeout: Optional[float] = None) -> bool:
        return self._stop_event.wait(timeout=timeout)

    def get_active_downloads_count(self) -> int:
        with self._lock:
            return len(self._active_downloads)

    def _is_user_idle(self) -> bool:
        return (time.time() - self.proxy_supervisor.last_user_activity) >= USER_INACTIVITY_THRESHOLD

    def _get_scraper_proxy_url(self) -> Optional[str]:
        if self.proxy_manager.enabled and self.proxy_manager.has_any_nodes():
            if self.proxy_manager.ensure_running():
                return self.proxy_manager.http_proxy_url
        return None

    # --- Lifecycle ---

    def start(self) -> bool:
        with self._lock:
            if self._is_running:
                return True

            if not self.singleton.acquire():
                logger.info("Демон уже запущен.")
                return False

            if not self.pipe_server.start():
                logger.error("Не удалось запустить Named Pipe IPC сервер.")
                self.singleton.release()
                return False

            if self.tray:
                self._refresh_tray_status()
                self.tray.start()

            self.proxy_supervisor.start()
            self.cookie_supervisor.start()
            self.ytdlp_supervisor.start()
            self.app_update_supervisor.start()
            self._refresh_tray_status()

            self._stop_event.clear()
            self._is_running = True
            logger.info("Resident Daemon v2 запущен (pipe=%s).", self.pipe_name)
            track_daemon_start(proxy_fn=self._get_scraper_proxy_url, store=self.store)
            self._schedule_telemetry_heartbeat()
            trim_current_process_memory()
            return True

    def _schedule_telemetry_heartbeat(self, interval_seconds: float = 6 * 3600.0) -> None:
        with self._lock:
            if self._telemetry_timer is not None:
                try:
                    self._telemetry_timer.cancel()
                except Exception:
                    pass
                self._telemetry_timer = None
            if not self._is_running:
                return
            t = threading.Timer(interval_seconds, self._on_telemetry_heartbeat_tick)
            t.name = "TelemetryHeartbeatTimer"
            t.daemon = True
            self._telemetry_timer = t
            t.start()

    def _on_telemetry_heartbeat_tick(self) -> None:
        if not self._is_running:
            return
        try:
            track_daily_heartbeat_if_due(proxy_fn=self._get_scraper_proxy_url, store=self.store)
        finally:
            if self._is_running:
                self._schedule_telemetry_heartbeat()

    def stop(self) -> None:
        with self._lock:
            if not self._is_running:
                self._stop_event.set()
                return
            self._is_running = False

        logger.info("Остановка Resident Daemon v2...")
        with self._lock:
            if self._telemetry_timer is not None:
                try:
                    self._telemetry_timer.cancel()
                except Exception:
                    pass
                self._telemetry_timer = None
        try:
            send_quit_to_ui(pipe_name=self.ui_pipe_name)
        except Exception:
            pass
        if self.tray:
            self.tray.stop()
        self.clipboard_engine.stop()
        self.app_update_supervisor.stop()
        self.ytdlp_supervisor.stop()
        self.cookie_supervisor.stop()
        self.proxy_supervisor.stop()
        self.pipe_server.stop()
        self.singleton.release()
        self._stop_event.set()
        logger.info("Resident Daemon v2 остановлен.")

    def _refresh_tray_status(self) -> None:
        if not self.tray:
            return
        pm = self.proxy_manager
        if pm.is_syncing and pm.sync_mode == "manual" and not pm.is_running:
            proxy_str = "Прокси: SYNC..."
        elif not pm.enabled:
            proxy_str = "Прокси: OFF"
        elif not pm.has_any_nodes():
            proxy_str = "Прокси: NO NODES"
        elif pm.is_running:
            if pm.shared_port_enabled and pm.runner.active_shared_port:
                port_suffix = f" | :{pm.shared_port} {pm.shared_country}"
            else:
                port_suffix = ""
            sync_suffix = " [SYNC]" if (pm.is_syncing and pm.sync_mode == "manual") else ""
            proxy_str = f"Прокси: ON ({pm.current_country}{port_suffix}){sync_suffix}"
        else:
            proxy_str = "Прокси: OFF"

        cm = self.cookie_manager
        cookie_str = f"YT: {cm.youtube_status.upper()}" if cm.total_count > 0 else "Нет кук"
        self.tray.update_status(proxy_status=proxy_str, cookie_status=cookie_str)

    # --- Tray Actions ---

    def open_ui_from_tray(self, shift_held: bool = False) -> None:
        url = None
        try:
            clip = get_clipboard_text_win32()
            if clip:
                filt = filter_media_url(clip)
                if filt.is_valid and filt.clean_url:
                    url = filt.clean_url
        except Exception:
            pass
        self.open_ui_window(url=url, shift=shift_held)

    def open_settings_from_tray(self) -> None:
        self.open_ui_window(open_settings=True)

    def download_audio_from_tray(self, url: str) -> None:
        self.open_ui_window(url=url, mode="audio", auto_download=True, shift=True)

    def download_video_from_tray(self, url: str) -> None:
        self.open_ui_window(url=url, mode="video", auto_download=True, shift=True)

    def toggle_proxy_from_tray(self) -> None:
        self._cmd_proxy_toggle()

    def get_last_download_path(self) -> Optional[str]:
        with self._lock:
            path = self._last_downloaded_file
        if not path:
            path = self.store.get_str("Settings", "LastDownloadedFile", "")
            if path:
                with self._lock:
                    self._last_downloaded_file = path
        if path and Path(path).is_file():
            return path
        return None

    def copy_last_download_from_tray(self) -> bool:
        path = self.get_last_download_path()
        if not path:
            return False
        ok = copy_files_to_clipboard_win32(path)
        if ok:
            logger.info("Последняя загрузка скопирована в буфер обмена: %s", path)
        return ok

    def open_ui_window(
        self,
        url: Optional[str] = None,
        target_dir: Optional[str] = None,
        open_settings: bool = False,
        mode: Optional[str] = None,
        auto_download: bool = False,
        shift: bool = False,
    ) -> None:
        """Wakes cached UI window in 0-15ms via Named Pipe, or spawns pythonw.exe main.py --ui."""
        self.proxy_supervisor.record_user_activity()
        if sys.platform == "win32":
            try:
                import ctypes
                u32 = ctypes.windll.user32
                u32.AllowSetForegroundWindow.argtypes = [ctypes.c_uint32]
                u32.AllowSetForegroundWindow.restype = ctypes.c_int
                u32.AllowSetForegroundWindow(0xFFFFFFFF)  # ASFW_ANY
            except Exception:
                pass
        if try_show_existing_ui(
            url=url,
            current_dir=target_dir,
            open_settings=open_settings,
            mode=mode,
            auto_download=auto_download,
            shift=shift,
            pipe_name=self.ui_pipe_name,
        ):
            return

        silent_py = get_target_silent_executable()
        main_py = get_main_py_path()
        cmd = [str(silent_py), str(main_py), "--ui"]
        if self.verbose:
            cmd.append("--verbose")
        if url:
            cmd.extend(["--url", str(url)])
        if target_dir:
            cmd.extend(["--open-dir", str(target_dir)])
        if open_settings:
            cmd.append("--settings")
        if mode:
            cmd.extend(["--mode", str(mode)])
        if shift or auto_download:
            cmd.append("--shift")

        try:
            creationflags = (0x08000000 | 0x00000008) if sys.platform == "win32" else 0
            subprocess.Popen(cmd, cwd=str(get_project_root()), creationflags=creationflags)
        except Exception as e:
            logger.error("Не удалось запустить окно UI: %s", e)

    # --- Unified JSON Named Pipe RPC Handler ---

    def _handle_ipc_command(self, req: Dict[str, Any]) -> Dict[str, Any]:
        cmd = str(req.get("cmd") or "").upper()
        if cmd not in _PASSIVE_IPC_CMDS:
            self.proxy_supervisor.record_user_activity()

        if cmd == "PING":
            return {"status": "ok", "pong": True, "pid": os.getpid()}

        if cmd == "GET_STATE":
            return {"status": "ok", "data": self._get_full_state()}

        if cmd == "GET_METADATA":
            url = str(req.get("url") or "")
            meta = self.clipboard_engine.get_metadata(url)
            return {"status": "ok", "data": meta.to_dict() if meta else None}

        if cmd == "OPEN_UI":
            args = req.get("args") or []
            url = req.get("url")
            target_dir = req.get("dir")
            open_settings = bool(req.get("open_settings") or ("--settings" in args))
            mode = req.get("mode")
            shift = bool(req.get("shift") or ("--shift" in args))
            for i, a in enumerate(args):
                if a == "--url" and i + 1 < len(args) and not url:
                    url = args[i + 1]
                elif a == "--mode" and i + 1 < len(args) and not mode:
                    mode = args[i + 1]
            self.open_ui_window(
                url=url,
                target_dir=target_dir,
                open_settings=open_settings,
                mode=mode,
                auto_download=bool(mode or shift),
                shift=shift,
            )
            return {"status": "ok"}

        if cmd == "DOWNLOAD_START":
            tid = str(req.get("task_id") or time.time())
            with self._lock:
                self._active_downloads.add(tid)
                active_cnt = len(self._active_downloads)
            logger.info("UI загрузка старт: %s (active=%d)", tid, active_cnt)
            return {"status": "ok"}

        if cmd == "DOWNLOAD_END":
            tid = str(req.get("task_id") or "")
            filepath = str(req.get("filepath") or "").strip()
            with self._lock:
                self._active_downloads.discard(tid)
                active_cnt = len(self._active_downloads)
                if filepath:
                    self._last_downloaded_file = filepath
            logger.info(
                "UI загрузка завершена: %s (active=%d, file=%s)",
                tid,
                active_cnt,
                Path(filepath).name if filepath else "-",
            )
            if filepath:
                try:
                    self.store.set_str("Settings", "LastDownloadedFile", filepath)
                except Exception:
                    pass
            return {"status": "ok"}

        if cmd == "COPY_LAST_DOWNLOAD":
            path = self.get_last_download_path()
            ok = self.copy_last_download_from_tray() if path else False
            return {"status": "ok", "ok": ok, "filepath": path or ""}

        if cmd == "TELEMETRY_EVENT":
            ev_name = str(req.get("event") or "").strip()
            ev_data = req.get("data") if isinstance(req.get("data"), dict) else None
            if ev_name:
                send_event_async(
                    ev_name,
                    data=ev_data,
                    proxy_fn=self._get_scraper_proxy_url,
                    store=self.store,
                )
            return {"status": "ok"}

        # --- Proxy RPCs (Dual-Lane + Multi-Profile) ---
        if cmd == "PROXY_GET_STATE":
            return {"status": "ok", "data": self.proxy_manager.get_state_dict()}

        if cmd == "PROXY_ENSURE":
            ok = self.proxy_manager.ensure_running()
            self._refresh_tray_status()
            return {"status": "ok", "ok": ok, "data": self.proxy_manager.get_state_dict()}

        if cmd == "PROXY_TOGGLE":
            return {"status": "ok", "data": self._cmd_proxy_toggle()}

        if cmd == "PROXY_ROTATE":
            lane = str(req.get("lane") or "download").lower()
            excl = set(req.get("exclude_tags") or [])
            c = self.proxy_manager.rotate_next(lane=lane, exclude_tags=excl or None)
            self._refresh_tray_status()
            return {"status": "ok", "country": c, "lane": lane, "data": self.proxy_manager.get_state_dict()}

        if cmd == "PROXY_ROTATE_SAFE":
            lane = str(req.get("lane") or "download").lower()
            excl_t = set(req.get("exclude_tags") or [])
            c = self.proxy_manager.rotate_safe_region(
                exclude_countries=req.get("exclude_countries"),
                exclude_tags=excl_t or None,
                lane=lane,
            )
            self._refresh_tray_status()
            return {"status": "ok", "country": c, "lane": lane, "data": self.proxy_manager.get_state_dict()}

        if cmd == "PROXY_ROTATE_SAME_OR_NEXT":
            lane = str(req.get("lane") or "download").lower()
            exclude = set(req.get("exclude_tags") or [])
            tag, c = self.proxy_manager.rotate_same_location_or_next(exclude_tags=exclude, lane=lane)
            self._refresh_tray_status()
            return {"status": "ok", "tag": tag, "country": c, "lane": lane, "data": self.proxy_manager.get_state_dict()}

        if cmd == "PROXY_SWITCH_NODE":
            lane = str(req.get("lane") or "download").lower()
            ok = self.proxy_manager.switch_lane_node(str(req.get("tag") or ""), lane=lane)
            self._refresh_tray_status()
            return {"status": "ok", "ok": ok, "lane": lane, "data": self.proxy_manager.get_state_dict()}

        if cmd == "PROXY_CYCLE_REGION":
            lane = str(req.get("lane") or "download").lower()
            regions = self.proxy_manager.get_available_regions(lane=lane)
            if not regions:
                return {"status": "ok", "ok": False, "country": None, "lane": lane, "data": self.proxy_manager.get_state_dict()}
            cur = self.proxy_manager.shared_country if lane == "shared" else self.proxy_manager.current_country
            next_c = regions[(regions.index(cur) + 1) % len(regions)] if cur in regions else regions[0]
            ok = self.proxy_manager.switch_to_region(next_c, lane=lane)
            self._refresh_tray_status()
            return {"status": "ok", "ok": ok, "country": next_c, "lane": lane, "data": self.proxy_manager.get_state_dict()}

        if cmd == "PROXY_SET_SOURCE":
            self.proxy_manager.set_source_config(
                source_type=str(req.get("source_type") or "url"),
                subscription_url=req.get("subscription_url"),
                profile_id=req.get("profile_id"),
            )
            return {"status": "ok", "data": self.proxy_manager.get_state_dict()}

        if cmd == "PROXY_TOGGLE_DIRECT":
            svc = str(req.get("service") or "youtube")
            cur = self.proxy_manager.is_direct_allowed(svc)
            self.proxy_manager.set_direct_allowed(svc, not cur)
            return {"status": "ok", "data": self.proxy_manager.get_state_dict()}

        if cmd == "PROXY_TOGGLE_SHARED_PORT":
            ok, err = self.proxy_manager.set_shared_port_enabled(not self.proxy_manager.shared_port_enabled)
            self._refresh_tray_status()
            return {"status": "ok", "ok": ok, "error": err, "data": self.proxy_manager.get_state_dict()}

        if cmd == "PROXY_SET_SHARED_PORT":
            ok, err = self.proxy_manager.set_shared_port(req.get("port"))
            self._refresh_tray_status()
            return {"status": "ok", "ok": ok, "error": err, "data": self.proxy_manager.get_state_dict()}

        if cmd == "PROXY_MEASURE_PINGS":
            lane = str(req.get("lane") or "download").lower()
            return {"status": "ok", "data": self.proxy_manager.measure_current_pings(lane=lane)}

        if cmd == "PROXY_DOWNLOAD_FEEDBACK":
            self.proxy_manager.record_download_feedback(
                node_tag=req.get("node_tag"),
                speed_kbps=req.get("speed_kbps"),
                ok=bool(req.get("ok", True)),
                error_kind=str(req.get("error_kind") or ""),
            )
            return {"status": "ok"}

        if cmd == "PROXY_GET_CUSTOM":
            return {"status": "ok", "text": self.proxy_manager.get_custom_proxies_text(profile_id=req.get("profile_id"))}

        if cmd == "PROXY_SET_CUSTOM":
            comp_bytes = self.proxy_manager.set_custom_proxies_text(
                str(req.get("text") or ""),
                profile_id=req.get("profile_id"),
            )
            return {"status": "ok", "compressed_bytes": comp_bytes}

        if cmd == "PROXY_GET_FILTERS":
            pid = req.get("profile_id")
            return {
                "status": "ok",
                "filters": self.proxy_manager.get_node_filters(profile_id=pid),
                "data": self.proxy_manager.get_state_dict(),
            }

        if cmd == "PROXY_SET_FILTERS":
            ok, err, filters = self.proxy_manager.update_node_filters(
                req.get("filters") or {},
                profile_id=req.get("profile_id"),
            )
            return {
                "status": "ok",
                "ok": ok,
                "error": err,
                "filters": filters,
                "data": self.proxy_manager.get_state_dict(),
            }

        if cmd == "PROXY_APPLY_FILTER_PRESET":
            ok, err, filters = self.proxy_manager.apply_filter_preset(
                str(req.get("preset") or ""),
                profile_id=req.get("profile_id"),
            )
            return {
                "status": "ok",
                "ok": ok,
                "error": err,
                "filters": filters,
                "data": self.proxy_manager.get_state_dict(),
            }

        if cmd == "PROXY_RESET_FILTERS":
            filters = self.proxy_manager.reset_node_filters(profile_id=req.get("profile_id"))
            return {
                "status": "ok",
                "ok": True,
                "filters": filters,
                "data": self.proxy_manager.get_state_dict(),
            }

        if cmd == "PROXY_TEST_FILTERS":
            lane = str(req.get("lane") or "download").lower()
            res = self.proxy_manager.test_current_node_filters(lane=lane)
            return {"status": "ok", "data": res}

        # --- Multi-Profile Management RPCs ---
        if cmd == "PROXY_LIST_PROFILES":
            return {
                "status": "ok",
                "profiles": self.proxy_manager.list_profiles(),
                "data": self.proxy_manager.get_state_dict(),
            }

        if cmd == "PROXY_CREATE_PROFILE":
            ok, err, prof = self.proxy_manager.create_profile(
                name=str(req.get("name") or ""),
                source_type=str(req.get("source_type") or "url"),
                subscription_url=req.get("subscription_url"),
                custom_text=req.get("custom_text"),
                filters=req.get("filters"),
                preset=req.get("preset"),
                auto_refresh=bool(req.get("auto_refresh", True)),
                refresh_interval_min=int(req.get("refresh_interval_min") or 45),
            )
            return {
                "status": "ok",
                "ok": ok,
                "error": err,
                "profile_id": prof.id if prof else "",
                "data": self.proxy_manager.get_state_dict(),
            }

        if cmd == "PROXY_UPDATE_PROFILE":
            ok, err = self.proxy_manager.update_profile(
                profile_id=str(req.get("profile_id") or ""),
                name=req.get("name"),
                source_type=req.get("source_type"),
                subscription_url=req.get("subscription_url"),
                auto_refresh=req.get("auto_refresh"),
                refresh_interval_min=req.get("refresh_interval_min"),
            )
            return {
                "status": "ok",
                "ok": ok,
                "error": err,
                "data": self.proxy_manager.get_state_dict(),
            }

        if cmd == "PROXY_DUPLICATE_PROFILE":
            ok, err, dup = self.proxy_manager.duplicate_profile(
                profile_id=str(req.get("profile_id") or ""),
                new_name=req.get("new_name"),
            )
            return {
                "status": "ok",
                "ok": ok,
                "error": err,
                "profile_id": dup.id if dup else "",
                "data": self.proxy_manager.get_state_dict(),
            }

        if cmd == "PROXY_DELETE_PROFILE":
            ok, err = self.proxy_manager.delete_profile(str(req.get("profile_id") or ""))
            self._refresh_tray_status()
            return {
                "status": "ok",
                "ok": ok,
                "error": err,
                "data": self.proxy_manager.get_state_dict(),
            }

        if cmd == "PROXY_SET_ACTIVE_PROFILE":
            ok, err = self.proxy_manager.set_active_profile(str(req.get("profile_id") or ""))
            self._refresh_tray_status()
            return {
                "status": "ok",
                "ok": ok,
                "error": err,
                "data": self.proxy_manager.get_state_dict(),
            }

        if cmd == "PROXY_SET_SHARED_PROFILE":
            ok, err = self.proxy_manager.set_shared_profile(req.get("profile_id"))
            self._refresh_tray_status()
            return {
                "status": "ok",
                "ok": ok,
                "error": err,
                "data": self.proxy_manager.get_state_dict(),
            }

        if cmd == "PROXY_SYNC_START":
            return self._cmd_proxy_sync_start(req)

        if cmd == "PROXY_SYNC_STATUS":
            with self._lock:
                st = dict(self._sync_state)
            st["proxy_state"] = self.proxy_manager.get_state_dict()
            return {"status": "ok", "data": st}

        if cmd == "PROXY_SYNC_CANCEL":
            self.proxy_manager.cancel_sync()
            with self._lock:
                self._sync_state["running"] = False
                self._sync_state["stage"] = "cancelled"
            self._refresh_tray_status()
            return {"status": "ok", "data": self.proxy_manager.get_state_dict()}

        # --- Cookie & CookHook RPCs ---
        if cmd == "COOKIE_GET_STATE":
            return {"status": "ok", "data": self._get_cookie_state()}

        if cmd == "COOKIE_GET_NETSCAPE":
            return {
                "status": "ok",
                "is_ready": self.cookie_manager.is_ready,
                "youtube_status": self.cookie_manager.youtube_status,
                "netscape": self.cookie_manager.get_netscape_text(),
            }

        if cmd == "COOKIE_EXTRACT_START":
            return self._cmd_cookie_extract_start(
                allow_restart=bool(req.get("allow_restart", False)),
                source_mode=str(req.get("source_mode") or "browser"),
            )

        if cmd == "COOKIE_WEBVIEW_LOGIN_START":
            return self._cmd_cookie_webview_login_start()

        if cmd == "COOKIE_LOGOUT":
            cookhook.logout_youtube_session(store=self.store)
            self.cookie_manager.load()
            self._refresh_tray_status()
            return {"status": "ok", "ok": True, "cookie_state": self._get_cookie_state()}

        if cmd == "COOKIE_CLEANUP_LEGACY":
            res = cookhook.cleanup_legacy_cdp_artifacts(
                store=self.store,
                allow_uac=bool(req.get("allow_uac", True)),
                scan_system=bool(req.get("scan_system", True)),
            )
            return {"status": "ok", "ok": True, "result": res, "cookie_state": self._get_cookie_state()}

        if cmd == "COOKIE_EXTRACT_STATUS":
            offset = int(req.get("offset", 0))
            with self._lock:
                events = list(self._cookhook_state["events"][offset:])
                running = self._cookhook_state["running"]
                result = self._cookhook_state["result"]
                total_events = len(self._cookhook_state["events"])
            return {
                "status": "ok",
                "running": running,
                "events": events,
                "next_offset": total_events,
                "result": result,
                "cookie_state": self._get_cookie_state(),
            }

        if cmd == "COOKIE_GET_PROFILES":
            force = bool(req.get("force_refresh", False))
            now = time.monotonic()
            if not self._cached_profiles or force or (now - self._cached_profiles_ts) > 120.0:
                self._cached_profiles = cookhook.scan_all_browser_profiles()
                self._cached_profiles_ts = now
            return {"status": "ok", "profiles": self._serialize_profiles()}

        if cmd == "COOKIE_PIN_PROFILE":
            exe_path = str(req.get("exe_path") or "").lower()
            prof_name = str(req.get("profile_name") or "").lower()
            if not self._cached_profiles:
                self._cached_profiles = cookhook.scan_all_browser_profiles()
                self._cached_profiles_ts = time.monotonic()
            target = next(
                (p for p in self._cached_profiles if str(p.exe_path).lower() == exe_path and (p.profile_name.lower() == prof_name or p.profile_dir_name.lower() == prof_name)),
                None,
            )
            if target:
                cookhook.pin_browser_profile(target, store=self.store)
                return {
                    "status": "ok",
                    "ok": True,
                    "cookie_state": self._get_cookie_state(),
                    "profiles": self._serialize_profiles(),
                }
            return {
                "status": "ok",
                "ok": False,
                "error": "Профиль не найден",
                "cookie_state": self._get_cookie_state(),
                "profiles": self._serialize_profiles(),
            }

        if cmd == "COOKIE_UNPIN_PROFILE":
            cookhook.unpin_browser_profile(store=self.store)
            return {
                "status": "ok",
                "ok": True,
                "cookie_state": self._get_cookie_state(),
                "profiles": self._serialize_profiles(),
            }

        if cmd in ("COOKIE_GET_SHORTCUTS", "COOKIE_PATCH_SHORTCUT", "COOKIE_PATCH_ALL_SHORTCUTS"):
            return {
                "status": "ok",
                "ok": False,
                "shortcuts": [],
                "error": "Патчинг ярлыков отключён — используется безопасный встроенный вход WebView2 и изолированное копирование.",
                "error_code": "DEPRECATED",
            }

        if cmd == "COOKIE_GET_ACCOUNT_INFO":
            acct = self.cookie_manager.get_account_info(proxy_url=self._get_scraper_proxy_url())
            yt_info = self.cookie_manager.get_youtube_info()
            return {
                "status": "ok",
                "info": {
                    "youtube_account": asdict(acct) if acct else None,
                    "youtube": asdict(yt_info),
                    "metadata": self.cookie_manager.metadata,
                    "total_cookies": self.cookie_manager.total_count,
                },
            }

        # --- yt-dlp Self-Update RPCs ---
        if cmd == "YTDLP_GET_STATE":
            return {"status": "ok", "data": self.ytdlp_supervisor.get_state()}

        if cmd == "YTDLP_TOGGLE_AUTO_UPDATE":
            return {"status": "ok", "data": self.ytdlp_supervisor.toggle_auto_update()}

        if cmd == "YTDLP_CHECK":
            res = self.ytdlp_supervisor.check_now()
            return {"status": "ok", **res}

        if cmd == "YTDLP_UPDATE_START":
            res = self.ytdlp_supervisor.start_update(force=bool(req.get("force", False)))
            return {"status": "ok", **res}

        if cmd == "YTDLP_UPDATE_STATUS":
            return {"status": "ok", "data": self.ytdlp_supervisor.get_job_status()}

        if cmd == "YTDLP_ROLLBACK":
            res = self.ytdlp_supervisor.rollback()
            return {"status": "ok", **res}

        # --- App Self-Update RPCs ---
        if cmd == "APP_UPDATE_GET_STATE":
            return {"status": "ok", "data": self.app_update_supervisor.get_state()}

        if cmd == "APP_UPDATE_TOGGLE_AUTO":
            return {"status": "ok", "data": self.app_update_supervisor.toggle_auto_update()}

        if cmd == "APP_UPDATE_CHECK":
            res = self.app_update_supervisor.check_now()
            return {"status": "ok", **res}

        if cmd == "APP_UPDATE_START":
            res = self.app_update_supervisor.start_update(
                force=bool(req.get("force", False)),
                relaunch_ui=bool(req.get("relaunch_ui", True)),
            )
            return {"status": "ok", **res}

        if cmd == "APP_UPDATE_STATUS":
            return {"status": "ok", "data": self.app_update_supervisor.get_job_status()}

        if cmd == "APP_SHUTDOWN_FOR_HANDOFF":
            def _delayed_handoff_stop() -> None:
                time.sleep(0.2)
                self.stop()

            threading.Thread(target=_delayed_handoff_stop, name="DaemonHandoffStop", daemon=True).start()
            return {"status": "ok", "ok": True}

        if cmd == "RESET_STATE":
            try:
                if self.proxy_manager.is_running:
                    self.proxy_manager.stop()
            except Exception:
                pass
            try:
                self.proxy_manager.load()
            except Exception:
                pass
            try:
                self.cookie_manager.load()
            except Exception:
                pass
            with self._lock:
                self._last_downloaded_file = ""
                self._cached_profiles = []
                self._cached_profiles_ts = 0.0
                self._cached_shortcuts = []
            try:
                self.clipboard_engine.clear()
            except Exception:
                pass
            self._refresh_tray_status()
            return {"status": "ok", "data": self._get_full_state()}

        return {"status": "error", "error": f"Unknown command: {cmd}"}

    def _cmd_proxy_toggle(self) -> Dict[str, Any]:
        self.proxy_manager.toggle_enabled()
        self._refresh_tray_status()
        return self.proxy_manager.get_state_dict()

    def _cmd_proxy_sync_start(self, req: Dict[str, Any]) -> Dict[str, Any]:
        pm = self.proxy_manager
        # Preempt a gentle background sync immediately when the user triggers a manual turbo refresh.
        if pm.is_syncing and pm.sync_mode == "background":
            pm.cancel_sync()
            deadline = time.monotonic() + 2.0
            while pm.is_syncing and time.monotonic() < deadline:
                time.sleep(0.05)

        target_pid = req.get("profile_id") or pm.active_profile_id
        with self._lock:
            if self._sync_state.get("running") or pm.is_syncing:
                return {"status": "ok", "started": False, "error": "Обновление уже выполняется"}
            has_deep = pm.has_active_deep_filters(pm.get_node_filters(profile_id=target_pid))
            self._sync_state = {
                "running": True,
                "mode": "manual",
                "profile_id": target_pid,
                "stage": "fetching",
                "current": 0,
                "total": 0,
                "working": 0,
                "has_deep_filters": has_deep,
                "result": None,
            }

        def _worker():
            def _on_stage(stage: str, cur: int, tot: int, wrk: int) -> None:
                with self._lock:
                    upd: Dict[str, Any] = {
                        "stage": stage,
                        "current": cur,
                        "total": tot,
                    }
                    if stage in ("tcp", "pinging", "speed") or wrk > 0:
                        upd["working"] = wrk
                    self._sync_state.update(upd)

            res = pm.sync_nodes(
                source_type=req.get("source_type"),
                subscription_url=req.get("subscription_url"),
                profile_id=target_pid,
                mode="manual",
                stage_callback=_on_stage,
            )
            with self._lock:
                self._sync_state.update({"running": False, "stage": "done", "result": res})
            self._refresh_tray_status()
            trim_current_process_memory()

        threading.Thread(target=_worker, name="DaemonProxySync", daemon=True).start()
        return {"status": "ok", "started": True, "profile_id": target_pid}

    def _cmd_cookie_extract_start(self, allow_restart: bool, source_mode: str = "browser") -> Dict[str, Any]:
        with self._lock:
            if self._cookhook_state["running"]:
                return {"status": "ok", "started": False, "error": "Сбор кук уже выполняется"}
            self._cookhook_state = {"running": True, "events": [], "result": None}

        def _worker():
            def _cb(ev: cookhook.CookhookEvent):
                with self._lock:
                    evs = self._cookhook_state["events"]
                    evs.append({
                        "type": str(ev.event_type),
                        "message": ev.message,
                    })
                    if len(evs) > 200:
                        del evs[:-200]

            res = None
            err_msg = ""
            try:
                res = cookhook.extract_cookies(
                    allow_restart=allow_restart,
                    headless=True,
                    event_cb=_cb,
                    store=self.store,
                    proxy_url=self._get_scraper_proxy_url(),
                    source_mode=source_mode,
                )
            except Exception as exc:
                err_msg = str(exc)
                _cb(cookhook.CookhookEvent(cookhook.CookhookEventType.STEP_ERROR, f"Сбой сбора кук: {exc}"))
            finally:
                try:
                    self.cookie_manager.load()
                except Exception:
                    pass
                with self._lock:
                    self._cookhook_state["running"] = False
                    if res is not None:
                        self._cookhook_state["result"] = {
                            "success": res.success,
                            "total_cookies": res.total_cookies,
                            "error": res.error or "",
                            "error_code": res.error_code or "",
                        }
                    else:
                        self._cookhook_state["result"] = {
                            "success": False,
                            "total_cookies": 0,
                            "error": err_msg or "Непредвиденная ошибка сбора кук",
                            "error_code": "EXCEPTION",
                        }
                self._refresh_tray_status()
                trim_current_process_memory()

        threading.Thread(target=_worker, name="DaemonCookHook", daemon=True).start()
        return {"status": "ok", "started": True}

    def _cmd_cookie_webview_login_start(self) -> Dict[str, Any]:
        with self._lock:
            if self._cookhook_state["running"]:
                return {"status": "ok", "started": False, "error": "Авторизация уже выполняется"}
            self._cookhook_state = {"running": True, "events": [], "result": None}

        def _worker():
            def _cb(ev: cookhook.CookhookEvent):
                with self._lock:
                    evs = self._cookhook_state["events"]
                    evs.append({
                        "type": str(ev.event_type),
                        "message": ev.message,
                    })
                    if len(evs) > 200:
                        del evs[:-200]

            res = None
            err_msg = ""
            try:
                res = cookhook.login_youtube_webview(
                    proxy_url=self._get_scraper_proxy_url(),
                    event_cb=_cb,
                    store=self.store,
                )
            except Exception as exc:
                err_msg = str(exc)
                _cb(cookhook.CookhookEvent(cookhook.CookhookEventType.STEP_ERROR, f"Ошибка окна входа: {exc}"))
            finally:
                try:
                    self.cookie_manager.load()
                except Exception:
                    pass
                with self._lock:
                    self._cookhook_state["running"] = False
                    if res is not None:
                        self._cookhook_state["result"] = {
                            "success": res.success,
                            "total_cookies": res.total_cookies,
                            "error": res.error or "",
                            "error_code": res.error_code or "",
                        }
                    else:
                        self._cookhook_state["result"] = {
                            "success": False,
                            "total_cookies": 0,
                            "error": err_msg or "Ошибка окна входа WebView2",
                            "error_code": "EXCEPTION",
                        }
                self._refresh_tray_status()
                trim_current_process_memory()

        threading.Thread(target=_worker, name="DaemonWebViewLogin", daemon=True).start()
        return {"status": "ok", "started": True}

    def _get_cookie_state(self) -> Dict[str, Any]:
        from auth.webview_session import has_webview_session

        cm = self.cookie_manager
        meta = cm.metadata
        pinned = cookhook.get_pinned_profile(store=self.store)
        pinned_str = (
            f"{pinned.get('browser_name', 'Браузер')} [{pinned.get('profile_display_name') or pinned.get('profile_name', 'Default')}]"
            if pinned
            else "Авто-поиск"
        )
        wv_active = has_webview_session()
        auth_source = meta.get("auth_source") or ("webview" if wv_active else ("browser" if cm.total_count > 0 else ""))

        if auth_source == "webview" and wv_active:
            auth_mode_label = "Встроенная сессия (WebView2)"
            auto_refresh_label = "Активно в фоне (без браузера)"
        elif pinned and str(pinned.get("engine") or "").lower() == "gecko":
            auth_mode_label = f"Браузер: {pinned_str}"
            auto_refresh_label = "Мгновенно в фоне (Firefox)"
        elif pinned:
            auth_mode_label = f"Браузер: {pinned_str}"
            auto_refresh_label = "Авто-подхват при закрытии браузера"
        elif cm.total_count > 0:
            auth_mode_label = meta.get("browser") or "Браузер"
            auto_refresh_label = "Авто-подхват при закрытии браузера"
        else:
            auth_mode_label = "Не настроена"
            auto_refresh_label = "Ожидает входа"

        legacy = cookhook.get_legacy_artifacts_status(store=self.store)

        return {
            "youtube_status": cm.youtube_status.upper(),
            "auth_source": auth_source,
            "auth_mode_label": auth_mode_label,
            "auto_refresh_label": auto_refresh_label,
            "has_webview_session": wv_active,
            "pinned_browser": pinned_str,
            "has_pinned": bool(pinned),
            "cdp_status": auto_refresh_label,
            "cdp_active": bool(wv_active or cm.is_ready),
            "total_cookies": cm.total_count,
            "youtube_cookies": meta.get("youtube_cookies", cm.total_count),
            "session_date": meta.get("updated_at") or "",
            "session_timestamp": int(meta.get("timestamp") or 0),
            "browser": meta.get("browser") or "",
            "last_error": meta.get("last_error") or "",
            "legacy_cleanup_needed": bool(legacy.get("has_legacy")),
            "legacy_junctions": int(legacy.get("junctions_count", 0)),
            "legacy_shortcuts": int(legacy.get("shortcuts_count", 0)),
            "is_ready": cm.is_ready,
        }

    def _get_full_state(self) -> Dict[str, Any]:
        return {
            "proxy": self.proxy_manager.get_state_dict(),
            "cookies": {
                "yt": self.cookie_manager.youtube_status,
                "total": self.cookie_manager.total_count,
                "is_ready": self.cookie_manager.is_ready,
            },
            "active_downloads": self.get_active_downloads_count(),
        }

    def _serialize_profiles(self) -> List[Dict[str, Any]]:
        pinned = cookhook.get_pinned_profile(store=self.store)
        p_path = pinned.get("browser_path", "").lower() if pinned else ""
        p_name = pinned.get("profile_name", "").lower() if pinned else ""
        p_dir = pinned.get("profile_dir_name", "").lower() if pinned else ""
        out = []
        for p in self._cached_profiles:
            is_cur = str(p.exe_path).lower() == p_path and (
                p.profile_name.lower() == p_name or p.profile_dir_name.lower() in (p_dir, p_name)
            )
            out.append({
                "browser_name": p.browser_name,
                "profile_name": p.profile_name,
                "profile_display_name": p.profile_display_name,
                "display_title": p.display_title,
                "exe_path": str(p.exe_path),
                "is_pinned": is_cur,
            })
        return out

    def _serialize_shortcuts(self, items: Optional[List[Any]] = None) -> List[Dict[str, Any]]:
        src = items if items is not None else cookhook.scan_shortcuts()
        return [
            {
                "id": sc.item_id,
                "kind": sc.kind,
                "browser_name": sc.browser_name,
                "path": sc.display_path,
                "is_patched": sc.is_patched,
                "cdp_port": sc.cdp_port,
                "has_cdp_user_data": sc.has_cdp_user_data,
                "location_label": sc.container,
            }
            for sc in src
        ]
