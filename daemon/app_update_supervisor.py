# -*- coding: utf-8 -*-
"""
daemon/app_update_supervisor.py
Full-automatic background supervisor for self-updating yt-dlp-wrapper v2 from GitHub Releases:
- Checks periodically (every 1h) when AppAutoUpdate is enabled, 0 active downloads, and not in a .git dev checkout.
- Downloads and verifies full portable.zip in background.
- Applies and restarts automatically as soon as 0 active downloads are running (never interrupts an active download).
- Also serves on-demand UI check/update/toggle commands thread-safely.
- Zero heavy imports (safe for Resident Daemon).
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from core.app_updater import (
    check_for_app_update,
    get_app_update_state,
    is_dev_checkout,
    prepare_app_update,
    spawn_apply_script,
)
from core.registry_store import RegistryStore, get_registry_store

logger = logging.getLogger("daemon.app_update_supervisor")

APP_CHECK_INTERVAL = 3600      # 1 hour (fast hotfix pickup)
APP_RETRY_BACKOFF = 15 * 60    # 15 min retry backoff after transient failure


class AppUpdateSupervisor:
    def __init__(
        self,
        store: Optional[RegistryStore] = None,
        proxy_fn: Optional[Callable[[], Optional[str]]] = None,
        active_downloads_fn: Optional[Callable[[], int]] = None,
        on_request_restart: Optional[Callable[[], None]] = None,
        on_after_work: Optional[Callable[[], None]] = None,
    ):
        self.store = store or get_registry_store()
        self.proxy_fn = proxy_fn
        self.active_downloads_fn = active_downloads_fn
        self.on_request_restart = on_request_restart
        self.on_after_work = on_after_work

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_attempt_ts: float = 0.0
        self._pending_staged: Optional[Dict[str, Any]] = None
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

    def has_pending_restart(self) -> bool:
        with self._lock:
            return self._pending_staged is not None

    def get_state(self) -> Dict[str, Any]:
        st = get_app_update_state(store=self.store)
        with self._lock:
            st["running"] = bool(self._job_state.get("running", False))
            st["stage"] = str(self._job_state.get("stage") or "idle")
            st["stage_message"] = str(self._job_state.get("message") or "")
            st["pending_restart"] = self._pending_staged is not None
        return st

    def get_job_status(self) -> Dict[str, Any]:
        with self._lock:
            job = dict(self._job_state)
        job["app_state"] = self.get_state()
        return job

    def toggle_auto_update(self) -> Dict[str, Any]:
        # App auto-update is permanently enabled and cannot be disabled.
        self.store.set_bool("Settings", "AppAutoUpdate", True)
        return self.get_state()

    def check_now(self) -> Dict[str, Any]:
        try:
            res = check_for_app_update(
                proxy_url=self._get_proxy_url(),
                store=self.store,
                fetch_checksum=False,
            )
            return {
                "ok": True,
                "error": "",
                "no_releases": bool(res.get("no_releases", False)),
                "state": self.get_state(),
            }
        except Exception as e:
            return {"ok": False, "error": str(e), "no_releases": False, "state": self.get_state()}

    def _apply_staged_and_restart(self, staged: Dict[str, Any], relaunch_ui: bool) -> None:
        version = str(staged.get("version") or "")
        payload_dir = Path(staged["payload_dir"])
        target_dir = Path(staged["target_dir"])
        staging_dir = Path(staged["staging_dir"])

        logger.info("Применение обновления приложения v%s (relaunch_ui=%s)...", version, relaunch_ui)
        with self._lock:
            self._pending_staged = None
            self._job_state["running"] = False
            self._job_state["stage"] = "restarting"
            self._job_state["message"] = f"Установка v{version} и перезапуск..."
            self._job_state["result"] = {
                "success": True,
                "updated": True,
                "restarting": True,
                "version": version,
                "message": f"Установка v{version} и перезапуск...",
                "error": "",
            }

        spawn_apply_script(
            payload_dir=payload_dir,
            target_dir=target_dir,
            staging_dir=staging_dir,
            relaunch_ui=relaunch_ui,
        )

        # Give UI a brief moment to read the 'restarting' status over Named Pipe before daemon stops
        if callable(self.on_request_restart):
            def _delayed_stop() -> None:
                time.sleep(0.45 if relaunch_ui else 0.15)
                try:
                    self.on_request_restart()
                except Exception as e:
                    logger.error("Ошибка остановки демона перед перезапуском: %s", e)

            threading.Thread(target=_delayed_stop, name="AppUpdateRestartTrigger", daemon=True).start()

    def start_update(self, force: bool = False, relaunch_ui: bool = True) -> Dict[str, Any]:
        with self._lock:
            if self._job_state["running"]:
                return {"started": False, "error": "Обновление программы уже выполняется"}
            if self._pending_staged is not None and self._active_downloads() == 0:
                staged = self._pending_staged
                self._apply_staged_and_restart(staged, relaunch_ui=relaunch_ui)
                return {"started": True}

            self._job_state = {
                "running": True,
                "stage": "checking",
                "message": "Проверка нового релиза на GitHub...",
                "result": None,
            }

        def _worker() -> None:
            def _on_progress(stage: str, msg: str) -> None:
                with self._lock:
                    self._job_state["stage"] = stage
                    self._job_state["message"] = msg

            restarting = False
            res: Dict[str, Any] = {}
            try:
                res = prepare_app_update(
                    proxy_url=self._get_proxy_url(),
                    store=self.store,
                    force=force,
                    progress_cb=_on_progress,
                )
                if res.get("success") and res.get("ready_to_apply"):
                    if self._active_downloads() > 0:
                        with self._lock:
                            self._pending_staged = {
                                "version": res.get("version", ""),
                                "payload_dir": res["payload_dir"],
                                "target_dir": res["target_dir"],
                                "staging_dir": res["staging_dir"],
                                "relaunch_ui": relaunch_ui,
                            }
                            self._last_attempt_ts = time.time()
                            self._job_state["running"] = False
                            self._job_state["stage"] = "waiting_idle"
                            self._job_state["message"] = (
                                f"v{res.get('version', '')} скачана — установится после завершения загрузок"
                            )
                            self._job_state["result"] = {
                                "success": True,
                                "updated": True,
                                "restarting": False,
                                "pending_restart": True,
                                "version": res.get("version", ""),
                                "message": self._job_state["message"],
                                "error": "",
                            }
                        return

                    restarting = True
                    with self._lock:
                        self._last_attempt_ts = time.time()
                    self._apply_staged_and_restart(res, relaunch_ui=relaunch_ui)
                    return
            except Exception as e:
                res = {
                    "success": False,
                    "updated": False,
                    "error": str(e),
                }
            finally:
                if not restarting and self._pending_staged is None:
                    with self._lock:
                        self._last_attempt_ts = time.time()
                        self._job_state["running"] = False
                        self._job_state["stage"] = "done" if res.get("success") else "error"
                        self._job_state["message"] = res.get("message") or res.get("error") or ""
                        self._job_state["result"] = {
                            "success": bool(res.get("success")),
                            "updated": bool(res.get("updated")),
                            "restarting": False,
                            "version": res.get("version", ""),
                            "message": res.get("message", ""),
                            "error": res.get("error", ""),
                        }
                if not restarting and callable(self.on_after_work):
                    try:
                        self.on_after_work()
                    except Exception:
                        pass

        threading.Thread(target=_worker, name="DaemonAppSelfUpdate", daemon=True).start()
        return {"started": True}

    def can_auto_update(self) -> bool:
        if self.is_updating():
            return False
        if is_dev_checkout():
            return False
        if self._active_downloads() > 0:
            return False

        now = time.time()
        if self._last_attempt_ts > 0 and (now - self._last_attempt_ts) < APP_RETRY_BACKOFF:
            return False

        last_check_ts = self.store.get_int("Settings", "AppLastCheckTs", 0)
        if last_check_ts > 0 and (now - last_check_ts) < APP_CHECK_INTERVAL:
            return False

        return True

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="AppUpdateSupervisorThread", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def _run_loop(self) -> None:
        # Short initial delay so startup stays snappy
        if self._stop_event.wait(20.0):
            return
        while not self._stop_event.is_set():
            try:
                staged_to_apply: Optional[Dict[str, Any]] = None
                with self._lock:
                    if self._pending_staged is not None and self._active_downloads() == 0:
                        staged_to_apply = self._pending_staged
                if staged_to_apply is not None:
                    self._apply_staged_and_restart(
                        staged_to_apply,
                        relaunch_ui=bool(staged_to_apply.get("relaunch_ui", False)),
                    )
                    return

                if self.can_auto_update():
                    logger.info("Фоновая проверка обновлений yt-dlp-wrapper на GitHub...")
                    self.start_update(force=False, relaunch_ui=False)
            except Exception as e:
                logger.debug("Ошибка цикла AppUpdateSupervisor: %s", e)
            self._stop_event.wait(5.0 if self.has_pending_restart() else 300.0)
