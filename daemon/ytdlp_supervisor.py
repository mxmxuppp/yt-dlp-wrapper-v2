# -*- coding: utf-8 -*-
"""
daemon/ytdlp_supervisor.py
Background idle supervisor for self-updating yt-dlp + yt-dlp-ejs overlays:
- Runs once every 24h when 0 active downloads, >= 15 min user inactivity, and YtdlpAutoUpdate is enabled.
- Zero heavy imports (never imports yt_dlp, quickjs, mutagen, PIL, or _ffmpeg inside Daemon).
- Also serves on-demand UI update/check/rollback commands thread-safely.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Dict, Optional

from core.registry_store import RegistryStore, get_registry_store
from core.ytdlp_updater import (
    check_for_update,
    get_ytdlp_state,
    perform_update,
    rollback_to_bundled,
)

logger = logging.getLogger("daemon.ytdlp_supervisor")

YTDLP_CHECK_INTERVAL = 24 * 3600  # 24 hours
YTDLP_RETRY_BACKOFF = 3600        # 1 hour retry backoff after transient network failure


class YtdlpSupervisor:
    def __init__(
        self,
        store: Optional[RegistryStore] = None,
        proxy_fn: Optional[Callable[[], Optional[str]]] = None,
        active_downloads_fn: Optional[Callable[[], int]] = None,
        user_idle_fn: Optional[Callable[[], bool]] = None,
        on_after_work: Optional[Callable[[], None]] = None,
    ):
        self.store = store or get_registry_store()
        self.proxy_fn = proxy_fn
        self.active_downloads_fn = active_downloads_fn
        self.user_idle_fn = user_idle_fn
        self.on_after_work = on_after_work

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_attempt_ts: float = 0.0
        self._job_state: Dict[str, Any] = {
            "running": False,
            "stage": "idle",
            "message": "",
            "result": None,
        }

    def _get_proxy_url(self) -> Optional[str]:
        if callable(self.proxy_fn):
            try:
                return self.proxy_fn()
            except Exception:
                return None
        return None

    def _active_downloads(self) -> int:
        if callable(self.active_downloads_fn):
            try:
                return int(self.active_downloads_fn())
            except Exception:
                return 0
        return 0

    def is_updating(self) -> bool:
        with self._lock:
            return bool(self._job_state.get("running", False))

    def get_state(self) -> Dict[str, Any]:
        st = get_ytdlp_state(store=self.store)
        with self._lock:
            st["running"] = bool(self._job_state.get("running", False))
            st["stage"] = str(self._job_state.get("stage") or "idle")
            st["stage_message"] = str(self._job_state.get("message") or "")
        return st

    def get_job_status(self) -> Dict[str, Any]:
        with self._lock:
            job = dict(self._job_state)
        job["ytdlp_state"] = self.get_state()
        return job

    def toggle_auto_update(self) -> Dict[str, Any]:
        cur = self.store.get_bool("Settings", "YtdlpAutoUpdate", True)
        self.store.set_bool("Settings", "YtdlpAutoUpdate", not cur)
        return self.get_state()

    def check_now(self) -> Dict[str, Any]:
        try:
            res = check_for_update(proxy_url=self._get_proxy_url(), store=self.store)
            res.pop("ytdlp_release", None)
            res.pop("ejs_release", None)
            return {"ok": True, "error": "", "state": self.get_state()}
        except Exception as e:
            return {"ok": False, "error": str(e), "state": self.get_state()}

    def rollback(self) -> Dict[str, Any]:
        if self.is_updating():
            return {"ok": False, "error": "Дождитесь завершения текущего обновления", "state": self.get_state()}
        res = rollback_to_bundled(store=self.store)
        return {"ok": bool(res.get("success")), "message": res.get("message", ""), "state": self.get_state()}

    def start_update(self, force: bool = False) -> Dict[str, Any]:
        with self._lock:
            if self._job_state["running"]:
                return {"started": False, "error": "Обновление yt-dlp уже выполняется"}
            self._job_state = {
                "running": True,
                "stage": "checking",
                "message": "Проверка свежей версии yt-dlp...",
                "result": None,
            }

        def _worker() -> None:
            def _on_progress(stage: str, msg: str) -> None:
                with self._lock:
                    self._job_state["stage"] = stage
                    self._job_state["message"] = msg

            try:
                res = perform_update(
                    proxy_url=self._get_proxy_url(),
                    store=self.store,
                    force=force,
                    progress_cb=_on_progress,
                )
            except Exception as e:
                res = {
                    "success": False,
                    "updated": False,
                    "error": str(e),
                    "state": get_ytdlp_state(store=self.store),
                }
            finally:
                with self._lock:
                    self._last_attempt_ts = time.time()
                    self._job_state["running"] = False
                    self._job_state["stage"] = "done" if res.get("success") else "error"
                    self._job_state["message"] = res.get("message") or res.get("error") or ""
                    self._job_state["result"] = {
                        "success": bool(res.get("success")),
                        "updated": bool(res.get("updated")),
                        "version": res.get("version", ""),
                        "ejs_version": res.get("ejs_version", ""),
                        "message": res.get("message", ""),
                        "error": res.get("error", ""),
                    }
                if callable(self.on_after_work):
                    try:
                        self.on_after_work()
                    except Exception:
                        pass

        threading.Thread(target=_worker, name="DaemonYtdlpUpdate", daemon=True).start()
        return {"started": True}

    def can_auto_update(self) -> bool:
        if self.is_updating():
            return False
        if not self.store.get_bool("Settings", "YtdlpAutoUpdate", True):
            return False
        if self._active_downloads() > 0:
            return False
        if callable(self.user_idle_fn) and not self.user_idle_fn():
            return False

        now = time.time()
        if self._last_attempt_ts > 0 and (now - self._last_attempt_ts) < YTDLP_RETRY_BACKOFF:
            return False

        last_check_ts = self.store.get_int("Settings", "YtdlpLastCheckTs", 0)
        if last_check_ts > 0 and (now - last_check_ts) < YTDLP_CHECK_INTERVAL:
            return False

        return True

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="YtdlpSupervisorThread", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                if self.can_auto_update():
                    logger.info("Фоновая проверка/обновление yt-dlp при простое пользователя...")
                    self.start_update(force=False)
            except Exception as e:
                logger.debug("Ошибка цикла YtdlpSupervisor: %s", e)
            self._stop_event.wait(300.0)
