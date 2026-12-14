import math

import pytest
from guide_robot_teleop.lib.drive import Deadman, DriveLimits, stick_to_velocity

LIMITS = DriveLimits(max_linear=0.4, max_angular=1.0, reverse_scale=0.5, deadzone=0.1, expo=0.0)


def test_center_and_deadzone_are_still():
    assert stick_to_velocity(0.0, 0.0, 1.0, LIMITS) == (0.0, 0.0)
    assert stick_to_velocity(0.05, -0.09, 1.0, LIMITS) == (0.0, 0.0)


def test_full_forward_and_reverse_scale():
    assert stick_to_velocity(0.0, 1.0, 1.0, LIMITS) == pytest.approx((0.4, 0.0))
    assert stick_to_velocity(0.0, -1.0, 1.0, LIMITS) == pytest.approx((-0.2, 0.0))


def test_right_turns_clockwise_and_speed_scales():
    linear, angular = stick_to_velocity(1.0, 0.0, 0.5, LIMITS)
    assert linear == 0.0
    assert angular == pytest.approx(-0.5)


def test_outside_circle_is_clamped_and_garbage_stops():
    linear, angular = stick_to_velocity(3.0, 3.0, 1.0, LIMITS)
    assert abs(linear) <= 0.4 and abs(angular) <= 1.0
    assert stick_to_velocity(math.nan, 1.0, 1.0, LIMITS) == (0.0, 0.0)
    assert stick_to_velocity(0.0, 1.0, math.inf, LIMITS) == (0.0, 0.0)
    assert stick_to_velocity(0.0, 1.0, 7.0, LIMITS) == pytest.approx((0.4, 0.0))


def test_expo_is_gentler_near_center():
    soft = DriveLimits(max_linear=1.0, deadzone=0.0, expo=1.0)
    assert stick_to_velocity(0.0, 0.5, 1.0, soft)[0] == pytest.approx(0.125)


def test_deadman_idle_publishes_nothing():
    assert Deadman().output(100.0) is None


def test_deadman_stale_command_stops_then_releases_mux():
    d = Deadman(timeout_s=0.3, zero_hold_s=0.5)
    d.update(0.3, 0.1, now=10.0)
    assert d.output(10.2) == (0.3, 0.1)
    assert d.output(10.4) == (0.0, 0.0)      # протухла -- стоп
    assert d.output(10.7) == (0.0, 0.0)      # держим нули
    assert d.output(10.9) is None            # отдаём mux


def test_deadman_release_holds_zero_then_none():
    d = Deadman(timeout_s=0.3, zero_hold_s=0.5)
    d.update(0.3, 0.0, now=1.0)
    d.update(0.0, 0.0, now=1.1)
    assert d.output(1.15) == (0.0, 0.0)
    assert d.output(1.55) == (0.0, 0.0)
    assert d.output(1.7) is None


def test_deadman_stop_is_immediate():
    d = Deadman(timeout_s=0.3, zero_hold_s=0.5)
    d.update(0.3, 0.0, now=1.0)
    d.stop(now=1.05)
    assert d.output(1.06) == (0.0, 0.0)
    assert not d.moving(1.06)
    assert d.output(1.6) is None


def test_holding_stick_at_center_keeps_publishing_zero():
    d = Deadman(timeout_s=0.3, zero_hold_s=0.5)
    for i in range(40):
        d.update(0.0, 0.0, now=1.0 + i * 0.05)
    assert d.output(3.0) == (0.0, 0.0)
