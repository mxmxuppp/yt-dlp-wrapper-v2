# -*- coding: utf-8 -*-
"""
ui/window_animator.py
Interruptible critically-damped spring animator for vertical Win32 window resizing:
- Adapts window height smoothly to actual rendered DOM content.
- 100% retargetable mid-flight: preserves current height & velocity (C1 continuity)
  when a new target arrives before the previous animation settles.
- Syncs frames to Windows DWM VBlank via DwmFlush() (60/120/144Hz native).
- Clamps height to monitor work area (never slides behind taskbar) and aborts
  immediately if the user manually resizes, moves, minimizes, or maximizes the window.
"""

from __future__ import annotations

import ctypes
import math
import sys
import threading
import time
from typing import Optional, Tuple


def step_velocity_eased_motion(
    pos: float,
    vel: float,
    target: float,
    dt: float,
    max_speed: float = 3200.0,
    accel: float = 64000.0,
    decel: float = 38000.0,
) -> Tuple[float, float]:
    """
    Interruptible constant-pixel-speed motion with smooth ease-in and parabolic ease-out:
    - Duration scales proportionally with pixel distance (fixed cruise speed in px/s).
    - Exact braking envelope `v = sqrt(2 * decel * dist)` lands smoothly with zero overshoot.
    - 100% interruptible mid-flight: preserves position & velocity seamlessly on retarget.
    """
    if dt <= 0.0 or max_speed <= 0.0:
        return pos, vel

    substeps = max(1, int(math.ceil(dt / 0.004)))
    sub_dt = dt / substeps
    p = pos
    v = vel

    for _ in range(substeps):
        err = target - p
        dist = abs(err)
        if dist < 0.05 and abs(v) < 1.0:
            return target, 0.0

        direction = 1.0 if err > 0.0 else -1.0
        v_brake = math.sqrt(2.0 * decel * dist)
        v_desired = direction * min(max_speed, v_brake)

        dv = v_desired - v
        max_dv = accel * sub_dt
        if abs(dv) <= max_dv:
            v_next = v_desired
        else:
            v_next = v + math.copysign(max_dv, dv)

        p_next = p + 0.5 * (v + v_next) * sub_dt

        if (err > 0.0 and p_next > target and v >= 0.0) or (err < 0.0 and p_next < target and v <= 0.0):
            if abs(v_next) <= v_brake + max_dv:
                return target, 0.0

        p = p_next
        v = v_next

    return p, v


def clamp_window_geometry(
    y: int,
    target_h: int,
    min_h: int,
    work_top: int,
    work_bottom: int,
    max_work_ratio: float = 0.85,
) -> Tuple[int, int, int]:
    """
    Clamps target outer window height to [min_h, work_area * max_work_ratio]
    and shifts `y` upward if growing downward would push the bottom past `work_bottom`.
    Returns (new_y, clamped_h, max_h).
    """
    work_h = max(min_h, work_bottom - work_top)
    max_h = max(min_h, int(work_h * max_work_ratio))
    clamped_h = max(min_h, min(int(target_h), max_h))

    new_y = y
    if new_y + clamped_h > work_bottom:
        new_y = max(work_top, work_bottom - clamped_h)
    if new_y < work_top:
        new_y = work_top

    return new_y, clamped_h, max_h


class WindowHeightAnimator:
    """Thread-safe interruptible Win32 vertical window height animator."""

    def __init__(
        self,
        max_speed_px_s: float = 3200.0,
        accel_px_s2: float = 64000.0,
        decel_px_s2: float = 38000.0,
        min_logical_height: int = 160,
        max_work_ratio: float = 0.85,
    ) -> None:
        self._max_speed = float(max_speed_px_s)
        self._accel = float(accel_px_s2)
        self._decel = float(decel_px_s2)
        self._dpr: float = 1.0
        self._min_logical_height = int(min_logical_height)
        self._max_work_ratio = float(max_work_ratio)

        self._hwnd: Optional[int] = None
        self._lock = threading.Lock()
        self._animating = False
        self._stop_requested = False

        self._cur_h: float = 0.0
        self._vel_h: float = 0.0
        self._target_h: float = 0.0

        self._cur_y: float = 0.0
        self._vel_y: float = 0.0
        self._target_y: float = 0.0

        self._last_applied_x: int = 0
        self._last_applied_y: int = 0
        self._last_applied_w: int = 0
        self._last_applied_h: int = 0

        self._thread: Optional[threading.Thread] = None
        self._win32_ready = False

    def _init_win32(self) -> bool:
        if sys.platform != "win32":
            return False
        if self._win32_ready:
            return True
        from ctypes import wintypes

        u32 = ctypes.windll.user32
        u32.IsWindow.argtypes = [wintypes.HWND]
        u32.IsWindow.restype = wintypes.BOOL
        u32.IsWindowVisible.argtypes = [wintypes.HWND]
        u32.IsWindowVisible.restype = wintypes.BOOL
        u32.IsIconic.argtypes = [wintypes.HWND]
        u32.IsIconic.restype = wintypes.BOOL
        u32.IsZoomed.argtypes = [wintypes.HWND]
        u32.IsZoomed.restype = wintypes.BOOL
        u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u32.GetWindowRect.restype = wintypes.BOOL
        u32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u32.GetClientRect.restype = wintypes.BOOL
        u32.SetWindowPos.argtypes = [
            wintypes.HWND, wintypes.HWND,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.UINT,
        ]
        u32.SetWindowPos.restype = wintypes.BOOL
        u32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        u32.MonitorFromWindow.restype = wintypes.HMONITOR
        u32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        u32.GetAsyncKeyState.restype = ctypes.c_short

        self._win32_ready = True
        return True

    def set_hwnd(self, hwnd: int) -> None:
        with self._lock:
            self._hwnd = int(hwnd) if hwnd else None

    def stop(self) -> None:
        with self._lock:
            self._animating = False
            self._stop_requested = True
            self._vel_h = 0.0
            self._vel_y = 0.0

    def _get_window_metrics(self, hwnd: int) -> Optional[Tuple[int, int, int, int, int, int, int]]:
        """
        Returns (x, y, w, h, nc_h, work_top, work_bottom) for hwnd, or None if unavailable.
        """
        from ctypes import wintypes

        u32 = ctypes.windll.user32
        h = wintypes.HWND(hwnd)

        wr = wintypes.RECT()
        cr = wintypes.RECT()
        if not u32.GetWindowRect(h, ctypes.byref(wr)):
            return None
        if not u32.GetClientRect(h, ctypes.byref(cr)):
            return None

        x = int(wr.left)
        y = int(wr.top)
        w = int(wr.right - wr.left)
        outer_h = int(wr.bottom - wr.top)
        client_h = int(cr.bottom - cr.top)
        nc_h = max(0, outer_h - client_h)

        # Monitor work area (excludes taskbar)
        work_top = 0
        work_bottom = 1080
        try:
            class MONITORINFO(ctypes.Structure):
                _fields_ = [
                    ("cbSize", wintypes.DWORD),
                    ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT),
                    ("dwFlags", wintypes.DWORD),
                ]

            hmon = u32.MonitorFromWindow(h, 2)  # MONITOR_DEFAULTTONEAREST
            if hmon:
                mi = MONITORINFO()
                mi.cbSize = ctypes.sizeof(MONITORINFO)
                u32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
                u32.GetMonitorInfoW.restype = wintypes.BOOL
                if u32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                    work_top = int(mi.rcWork.top)
                    work_bottom = int(mi.rcWork.bottom)
        except Exception:
            pass

        return x, y, w, outer_h, nc_h, work_top, work_bottom

    def set_target_client_height(
        self,
        css_height: float,
        dpr: float = 1.0,
        immediate: bool = False,
    ) -> None:
        if sys.platform != "win32" or css_height <= 0:
            return
        if not self._init_win32():
            return

        with self._lock:
            hwnd = self._hwnd
        if not hwnd:
            return

        from ctypes import wintypes

        u32 = ctypes.windll.user32
        h = wintypes.HWND(hwnd)
        if not u32.IsWindow(h) or u32.IsZoomed(h) or u32.IsIconic(h):
            return

        metrics = self._get_window_metrics(hwnd)
        if not metrics:
            return
        x, y, w, cur_h, nc_h, work_top, work_bottom = metrics

        safe_dpr = max(0.5, min(float(dpr or 1.0), 4.0))
        target_outer_h = int(round(float(css_height) * safe_dpr)) + nc_h
        min_outer_h = int(round(self._min_logical_height * safe_dpr))

        # Use current anchor y (or active animation's target_y if already animating)
        with self._lock:
            self._dpr = safe_dpr
            base_y = int(round(self._cur_y)) if self._animating else y

        new_y, clamped_h, _ = clamp_window_geometry(
            y=base_y,
            target_h=target_outer_h,
            min_h=min_outer_h,
            work_top=work_top,
            work_bottom=work_bottom,
            max_work_ratio=self._max_work_ratio,
        )

        is_visible = bool(u32.IsWindowVisible(h))
        SWP_NOZORDER = 0x0004
        SWP_NOACTIVATE = 0x0010
        SWP_ASYNCWINDOWPOS = 0x4000

        if immediate or not is_visible:
            with self._lock:
                self._animating = False
                self._vel_h = 0.0
                self._vel_y = 0.0
                self._cur_h = float(clamped_h)
                self._target_h = float(clamped_h)
                self._cur_y = float(new_y)
                self._target_y = float(new_y)
                self._last_applied_x = x
                self._last_applied_y = new_y
                self._last_applied_w = w
                self._last_applied_h = clamped_h
            u32.SetWindowPos(
                h, None, x, new_y, w, clamped_h,
                SWP_NOZORDER | SWP_NOACTIVATE | SWP_ASYNCWINDOWPOS,
            )
            return

        start_thread = False
        with self._lock:
            self._stop_requested = False
            if self._animating:
                # Interruptible retargeting: keep current pos & velocity untouched!
                self._target_h = float(clamped_h)
                self._target_y = float(new_y)
            else:
                if abs(cur_h - clamped_h) < 2 and abs(y - new_y) < 2:
                    return
                self._cur_h = float(cur_h)
                self._vel_h = 0.0
                self._target_h = float(clamped_h)
                self._cur_y = float(y)
                self._vel_y = 0.0
                self._target_y = float(new_y)
                self._last_applied_x = x
                self._last_applied_y = y
                self._last_applied_w = w
                self._last_applied_h = cur_h
                self._animating = True
                if self._thread is None or not self._thread.is_alive():
                    start_thread = True

        if start_thread:
            t = threading.Thread(target=self._animation_loop, name="WindowHeightSpring", daemon=True)
            with self._lock:
                self._thread = t
            t.start()

    def _animation_loop(self) -> None:
        from ctypes import wintypes

        u32 = ctypes.windll.user32
        dwmapi = None
        try:
            dwmapi = ctypes.windll.dwmapi
            dwmapi.DwmFlush.argtypes = []
            dwmapi.DwmFlush.restype = ctypes.c_long
        except Exception:
            dwmapi = None

        SWP_NOZORDER = 0x0004
        SWP_NOACTIVATE = 0x0010
        SWP_ASYNCWINDOWPOS = 0x4000
        VK_LBUTTON = 0x01

        prev_time = time.perf_counter()

        while True:
            # Wait for next compositor VBlank
            flushed = False
            if dwmapi is not None:
                try:
                    if dwmapi.DwmFlush() == 0:
                        flushed = True
                except Exception:
                    flushed = False
            if not flushed:
                time.sleep(0.008)

            now = time.perf_counter()
            dt = min(max(now - prev_time, 0.001), 0.05)
            prev_time = now

            with self._lock:
                if not self._animating or self._stop_requested or not self._hwnd:
                    self._animating = False
                    return
                hwnd = self._hwnd
                last_x = self._last_applied_x
                last_w = self._last_applied_w
                last_h = self._last_applied_h

            h = wintypes.HWND(hwnd)
            if not u32.IsWindow(h) or not u32.IsWindowVisible(h) or u32.IsIconic(h) or u32.IsZoomed(h):
                with self._lock:
                    self._animating = False
                    self._vel_h = 0.0
                    self._vel_y = 0.0
                return

            wr = wintypes.RECT()
            if not u32.GetWindowRect(h, ctypes.byref(wr)):
                with self._lock:
                    self._animating = False
                return

            cur_x = int(wr.left)
            cur_w = int(wr.right - wr.left)
            actual_h = int(wr.bottom - wr.top)

            # Abort immediately if the user is manually dragging or resizing the window
            lbutton_down = bool(u32.GetAsyncKeyState(VK_LBUTTON) & 0x8000)
            if lbutton_down and (
                cur_x != last_x
                or cur_w != last_w
                or abs(actual_h - last_h) > 4
            ):
                with self._lock:
                    self._animating = False
                    self._vel_h = 0.0
                    self._vel_y = 0.0
                return

            with self._lock:
                if not self._animating or self._stop_requested:
                    self._animating = False
                    return

                dpr_scale = self._dpr
                self._cur_h, self._vel_h = step_velocity_eased_motion(
                    self._cur_h,
                    self._vel_h,
                    self._target_h,
                    dt,
                    max_speed=self._max_speed * dpr_scale,
                    accel=self._accel * dpr_scale,
                    decel=self._decel * dpr_scale,
                )
                self._cur_y, self._vel_y = step_velocity_eased_motion(
                    self._cur_y,
                    self._vel_y,
                    self._target_y,
                    dt,
                    max_speed=self._max_speed * dpr_scale,
                    accel=self._accel * dpr_scale,
                    decel=self._decel * dpr_scale,
                )

                settled = (
                    abs(self._cur_h - self._target_h) < 0.5
                    and abs(self._vel_h) < 4.0
                    and abs(self._cur_y - self._target_y) < 0.5
                    and abs(self._vel_y) < 4.0
                )

                if settled:
                    apply_h = int(round(self._target_h))
                    apply_y = int(round(self._target_y))
                    self._cur_h = float(apply_h)
                    self._cur_y = float(apply_y)
                    self._vel_h = 0.0
                    self._vel_y = 0.0
                    self._animating = False
                else:
                    apply_h = int(round(self._cur_h))
                    apply_y = int(round(self._cur_y))

                changed = (apply_h != self._last_applied_h) or (apply_y != self._last_applied_y)
                if changed:
                    self._last_applied_x = cur_x
                    self._last_applied_y = apply_y
                    self._last_applied_w = cur_w
                    self._last_applied_h = apply_h

            if changed:
                u32.SetWindowPos(
                    h, None, cur_x, apply_y, cur_w, apply_h,
                    SWP_NOZORDER | SWP_NOACTIVATE | SWP_ASYNCWINDOWPOS,
                )

            if settled:
                return


class WindowFadeAnimator:
    """
    Smooth, interruptible hardware-accelerated DWM opacity fade for hide/show transitions
    (replaces taskbar minimize-fly animations with clean close/open fades).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seq: int = 0
        self._alpha: float = 255.0

    @staticmethod
    def _set_layered(hwnd: int, enabled: bool) -> None:
        from ctypes import wintypes

        u32 = ctypes.windll.user32
        GWL_EXSTYLE = -20
        WS_EX_LAYERED = 0x00080000
        h = wintypes.HWND(hwnd)

        get_wl = getattr(u32, "GetWindowLongPtrW", u32.GetWindowLongW)
        set_wl = getattr(u32, "SetWindowLongPtrW", u32.SetWindowLongW)
        get_wl.argtypes = [wintypes.HWND, ctypes.c_int]
        get_wl.restype = ctypes.c_ssize_t
        set_wl.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
        set_wl.restype = ctypes.c_ssize_t

        style = get_wl(h, GWL_EXSTYLE)
        new_style = (style | WS_EX_LAYERED) if enabled else (style & ~WS_EX_LAYERED)
        if new_style != style:
            set_wl(h, GWL_EXSTYLE, new_style)

    @staticmethod
    def _apply_alpha(hwnd: int, alpha: int) -> None:
        from ctypes import wintypes

        u32 = ctypes.windll.user32
        LWA_ALPHA = 0x00000002
        u32.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_ubyte, wintypes.DWORD]
        u32.SetLayeredWindowAttributes.restype = wintypes.BOOL
        u32.SetLayeredWindowAttributes(wintypes.HWND(hwnd), 0, max(0, min(255, int(alpha))), LWA_ALPHA)

    @staticmethod
    def _flush_frame() -> None:
        try:
            dwmapi = ctypes.windll.dwmapi
            dwmapi.DwmFlush.argtypes = []
            dwmapi.DwmFlush.restype = ctypes.c_long
            if dwmapi.DwmFlush() == 0:
                return
        except Exception:
            pass
        time.sleep(0.008)

    def cancel(self) -> None:
        with self._lock:
            self._seq += 1

    def fade_hide(
        self,
        hwnd: int,
        duration_s: float = 0.14,
        on_hidden=None,
    ) -> None:
        if sys.platform != "win32" or not hwnd:
            return
        with self._lock:
            self._seq += 1
            my_seq = self._seq
            start_alpha = self._alpha

        def _worker() -> None:
            from ctypes import wintypes

            u32 = ctypes.windll.user32
            u32.IsWindow.argtypes = [wintypes.HWND]
            u32.IsWindow.restype = wintypes.BOOL
            u32.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
            u32.ShowWindowAsync.restype = wintypes.BOOL

            h = wintypes.HWND(hwnd)
            if not u32.IsWindow(h):
                return

            try:
                self._set_layered(hwnd, True)
                self._apply_alpha(hwnd, int(round(start_alpha)))

                t0 = time.perf_counter()
                while True:
                    self._flush_frame()
                    with self._lock:
                        if my_seq != self._seq:
                            return
                    elapsed = time.perf_counter() - t0
                    p = min(1.0, elapsed / max(0.02, duration_s))
                    eased = 1.0 - (1.0 - p) ** 3  # easeOutCubic
                    cur = start_alpha * (1.0 - eased)
                    with self._lock:
                        if my_seq != self._seq:
                            return
                        self._alpha = cur
                    self._apply_alpha(hwnd, int(round(cur)))
                    if p >= 1.0:
                        break

                with self._lock:
                    if my_seq != self._seq:
                        return
                    self._alpha = 0.0

                u32.ShowWindowAsync(h, 0)  # SW_HIDE (clean hide without taskbar minimize fly)
                time.sleep(0.02)
                with self._lock:
                    if my_seq != self._seq:
                        return
                if callable(on_hidden):
                    on_hidden()
            except Exception:
                try:
                    u32.ShowWindowAsync(h, 0)
                except Exception:
                    pass

        threading.Thread(target=_worker, name="WindowFadeHide", daemon=True).start()

    def fade_show(
        self,
        hwnd: int,
        duration_s: float = 0.16,
    ) -> None:
        if sys.platform != "win32" or not hwnd:
            return
        from ctypes import wintypes

        u32 = ctypes.windll.user32
        u32.IsWindow.argtypes = [wintypes.HWND]
        u32.IsWindow.restype = wintypes.BOOL
        u32.IsWindowVisible.argtypes = [wintypes.HWND]
        u32.IsWindowVisible.restype = wintypes.BOOL
        u32.IsIconic.argtypes = [wintypes.HWND]
        u32.IsIconic.restype = wintypes.BOOL
        u32.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.ShowWindowAsync.restype = wintypes.BOOL
        u32.SetWindowPos.argtypes = [
            wintypes.HWND, wintypes.HWND,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.UINT,
        ]
        u32.SetWindowPos.restype = wintypes.BOOL
        u32.BringWindowToTop.argtypes = [wintypes.HWND]
        u32.BringWindowToTop.restype = wintypes.BOOL
        u32.SetForegroundWindow.argtypes = [wintypes.HWND]
        u32.SetForegroundWindow.restype = wintypes.BOOL

        h = wintypes.HWND(hwnd)
        if not u32.IsWindow(h):
            return

        was_visible = bool(u32.IsWindowVisible(h))
        was_iconic = bool(u32.IsIconic(h))

        with self._lock:
            self._seq += 1
            my_seq = self._seq
            start_alpha = 0.0 if (not was_visible or was_iconic) else self._alpha
            self._alpha = start_alpha

        try:
            if start_alpha < 254.0:
                self._set_layered(hwnd, True)
                self._apply_alpha(hwnd, int(round(start_alpha)))

            if was_iconic:
                u32.ShowWindowAsync(h, 9)  # SW_RESTORE
            elif not was_visible:
                u32.ShowWindowAsync(h, 5)  # SW_SHOW

            SWP_NOSIZE = 0x0001
            SWP_NOMOVE = 0x0002
            SWP_SHOWWINDOW = 0x0040
            SWP_ASYNCWINDOWPOS = 0x4000
            u32.SetWindowPos(h, wintypes.HWND(-1), 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_ASYNCWINDOWPOS)
            u32.SetWindowPos(h, wintypes.HWND(-2), 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW | SWP_ASYNCWINDOWPOS)
            u32.BringWindowToTop(h)
            u32.SetForegroundWindow(h)
        except Exception:
            pass

        if start_alpha >= 254.0:
            try:
                self._set_layered(hwnd, False)
            except Exception:
                pass
            return

        def _worker() -> None:
            try:
                t0 = time.perf_counter()
                while True:
                    self._flush_frame()
                    with self._lock:
                        if my_seq != self._seq:
                            return
                    elapsed = time.perf_counter() - t0
                    p = min(1.0, elapsed / max(0.02, duration_s))
                    eased = 1.0 - (1.0 - p) ** 3  # easeOutCubic
                    cur = start_alpha + (255.0 - start_alpha) * eased
                    with self._lock:
                        if my_seq != self._seq:
                            return
                        self._alpha = cur
                    self._apply_alpha(hwnd, int(round(cur)))
                    if p >= 1.0:
                        break

                with self._lock:
                    if my_seq != self._seq:
                        return
                    self._alpha = 255.0
                self._set_layered(hwnd, False)
            except Exception:
                try:
                    self._apply_alpha(hwnd, 255)
                    self._set_layered(hwnd, False)
                except Exception:
                    pass

        threading.Thread(target=_worker, name="WindowFadeShow", daemon=True).start()
