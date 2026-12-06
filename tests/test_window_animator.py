# -*- coding: utf-8 -*-
"""
Unit tests for ui/window_animator.py:
- Constant-pixel-speed velocity-eased motion convergence (upward & downward, zero overshoot).
- Distance proportionality: short pixel jumps finish strictly faster than tall jumps.
- Interruptible mid-flight retargeting (reverse & extend) with C1 continuity.
- Monitor work-area clamping and bottom-edge upward shift.
"""

from __future__ import annotations

import pytest

from ui.window_animator import (
    WindowFadeAnimator,
    WindowHeightAnimator,
    clamp_window_geometry,
    step_velocity_eased_motion,
)


def _simulate_steps_to_settle(start: float, target: float, dt: float = 1.0 / 120.0) -> int:
    pos, vel = start, 0.0
    for step in range(1, 400):
        pos, vel = step_velocity_eased_motion(pos, vel, target, dt)
        if abs(pos - target) < 0.5 and abs(vel) < 4.0:
            return step
    return 400


class TestVelocityEasedMotion:
    def test_converges_upward_monotonically_without_overshoot(self):
        pos, vel = 220.0, 0.0
        target = 580.0
        dt = 1.0 / 60.0
        prev_pos = pos

        for _ in range(90):
            pos, vel = step_velocity_eased_motion(pos, vel, target, dt)
            assert pos >= prev_pos - 1e-9
            assert pos <= target + 1e-6
            prev_pos = pos

        assert abs(pos - target) < 0.05
        assert abs(vel) < 0.05

    def test_converges_downward_monotonically_without_overshoot(self):
        pos, vel = 620.0, 0.0
        target = 210.0
        dt = 1.0 / 60.0
        prev_pos = pos

        for _ in range(90):
            pos, vel = step_velocity_eased_motion(pos, vel, target, dt)
            assert pos <= prev_pos + 1e-9
            assert pos >= target - 1e-6
            prev_pos = pos

        assert abs(pos - target) < 0.05
        assert abs(vel) < 0.05

    def test_short_distance_finishes_strictly_faster_than_long_distance(self):
        steps_50px = _simulate_steps_to_settle(220.0, 270.0)
        steps_200px = _simulate_steps_to_settle(220.0, 420.0)
        steps_450px = _simulate_steps_to_settle(220.0, 670.0)
        assert steps_50px < steps_200px < steps_450px
        # Sanity: 450px finishes quickly (~200-240ms at 120Hz = 24-30 frames)
        assert steps_450px < 40

    def test_interruptible_mid_flight_reversal_preserves_continuity(self):
        pos, vel = 220.0, 0.0
        dt = 1.0 / 120.0

        # Accelerate downward for 6 frames (50ms)
        for _ in range(6):
            pos, vel = step_velocity_eased_motion(pos, vel, 620.0, dt)

        assert 220.0 < pos < 620.0
        assert vel > 500.0

        # Reverse target mid-flight to 240.0
        pos_before = pos
        vel_before = vel
        pos, vel = step_velocity_eased_motion(pos, vel, 240.0, dt)

        # No teleport/jump; velocity smoothly decelerates
        assert abs(pos - pos_before) < 40.0
        assert vel < vel_before

        for _ in range(180):
            pos, vel = step_velocity_eased_motion(pos, vel, 240.0, dt)

        assert abs(pos - 240.0) < 0.05
        assert abs(vel) < 0.05

    def test_interruptible_mid_flight_extension(self):
        pos, vel = 220.0, 0.0
        dt = 1.0 / 60.0

        for _ in range(3):
            pos, vel = step_velocity_eased_motion(pos, vel, 380.0, dt)

        assert vel > 0.0
        for _ in range(90):
            pos, vel = step_velocity_eased_motion(pos, vel, 640.0, dt)

        assert abs(pos - 640.0) < 0.05
        assert abs(vel) < 0.05


class TestClampWindowGeometry:
    def test_clamps_to_min_and_max_work_ratio(self):
        y, h, max_h = clamp_window_geometry(
            y=200, target_h=80, min_h=160, work_top=0, work_bottom=1040, max_work_ratio=0.85
        )
        assert y == 200
        assert h == 160
        assert max_h == int(1040 * 0.85)

        y2, h2, _ = clamp_window_geometry(
            y=50, target_h=1400, min_h=160, work_top=0, work_bottom=1040, max_work_ratio=0.85
        )
        assert h2 == int(1040 * 0.85)
        assert y2 == 50

    def test_shifts_y_upward_when_growing_past_taskbar(self):
        y, h, _ = clamp_window_geometry(
            y=700, target_h=500, min_h=160, work_top=0, work_bottom=1040, max_work_ratio=0.85
        )
        assert h == 500
        assert y == 540
        assert y + h == 1040

    def test_never_shifts_above_work_top(self):
        y, h, _ = clamp_window_geometry(
            y=10, target_h=900, min_h=160, work_top=40, work_bottom=1040, max_work_ratio=0.85
        )
        assert h == int(1000 * 0.85)
        assert y >= 40


class TestAnimatorLifecycle:
    def test_animators_safe_without_hwnd(self):
        anim = WindowHeightAnimator()
        anim.set_target_client_height(300.0, dpr=1.0, immediate=False)
        anim.stop()

        fade = WindowFadeAnimator()
        fade.fade_hide(0)
        fade.fade_show(0)
        fade.cancel()
