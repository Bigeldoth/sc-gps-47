"""Regression tests for the optional ship guidance layer."""
import math
import sys
from pathlib import Path
from typing import NamedTuple

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from flight_navigation import BearingStabilizer, compass_bearing_deg, heading_correction_deg, travel_limit_km


def test_bearing_smoothing_takes_short_arc_and_never_blends_targets_or_cruise():
    tracker = BearingStabilizer()
    target = {}
    tracker.update(359., 1., 0., target)
    tracker.update(1., 1.4, 0., target)
    assert 359 < tracker.value < 360
    tracker.update(2., 1.8, 0., target)
    assert 0 < tracker.value < 2
    tracker.update(5., 2., 0., {})
    assert tracker.value == 5
    tracker.update(6., 2.4, 100., tracker.target)
    assert tracker.value == 6
    tracker.update(7., 2.8, 0., tracker.target)
    assert tracker.value == 7
    tracker.update(8., 5., 0., tracker.target)
    assert tracker.value == 8
    tracker.update(None, 5.2, 0., target)
    assert tracker.value is tracker.target is None


def test_stationary_guard_tightens_without_penalizing_flight():
    for speed, limit_m in ((0, 3), (10, 7.2), (100, 42)):
        samples = [Sample(0, speed), Sample(.2, speed)]
        assert travel_limit_km(samples, 0, .2) == pytest.approx(limit_m / 1000)


class Sample(NamedTuple):
    t: float
    speed_m_s: float


@pytest.mark.parametrize("speed, allowed, rejected", [
    (0, 0.002, 1.8),
    (50, 0.012, 0.2),
    (100, 0.021, 0.65),
    (300, 0.058, 0.1),
    (1000, 0.198, 2.1),
])
def test_limit_scales_with_speed_and_allows_ocr_noise(speed, allowed, rejected):
    samples = [Sample(t, speed) for t in (0, 0.05, 0.1, 0.15, 0.2)]
    assert allowed <= travel_limit_km(samples, 0, 0.2) < rejected


def test_acceleration_braking_and_interpolated_capture_times():
    samples = [Sample(0, 0), Sample(0.1, 200), Sample(0.2, 0), Sample(0.3, 900)]
    # 0.05 s at an average 150 m/s, followed by 0.075 s at 125 m/s.
    distance_m = 0.05 * 150 + 0.075 * 125
    assert travel_limit_km(samples, 0.05, 0.175) == pytest.approx((distance_m * 1.1 + 20) / 1000)


def test_short_edge_gaps_hold_speed_and_ignore_older_outage():
    samples = [Sample(1.05, 100), Sample(1.15, 100)]
    assert travel_limit_km(samples, 1, 1.2) == pytest.approx(0.042)
    samples.insert(0, Sample(0, 1000))
    assert travel_limit_km(samples, 1.05, 1.15) == pytest.approx(0.031)


@pytest.mark.parametrize("start, end", [
    (1, 1), (1.1, 1), (None, 1), (1, math.nan), (0.8, 1.1), (1, 1.3),
    (0.95, 0.99), (1.11, 1.15),
])
def test_no_limit_for_stale_or_invalid_interval(start, end):
    assert travel_limit_km([Sample(1, 0), Sample(1.1, 0)], start, end) is None


@pytest.mark.parametrize("samples", [
    [], [Sample(1, 0)], [Sample(1, 1), Sample(1.26, 1)],
    [Sample(1, 0), Sample(1.1, 0), Sample(1.1, 0), Sample(1.2, 0)],
    [Sample(1, 0), Sample(1.15, 0), Sample(1.12, 0), Sample(1.2, 0)],
    [Sample(1, 0), Sample(math.nan, 0), Sample(1.2, 0)],
    [Sample(1, -1), Sample(1.2, 0)], [Sample(1, 0), Sample(1.2, math.inf)],
])
def test_bad_speed_stream_leaves_ocr_fallback_available(samples):
    assert travel_limit_km(samples, 1, 1.2) is None


def surface(x, y, z, zone="Stanton_2b_Daymar"):
    return {"x": x, "y": y, "z": z, "ooc": zone, "kind": "surface"}


@pytest.mark.parametrize("zone", ["Zone:nvxl", "7one:nvxil", "7Fone:nyvxl", "Zone:nyx1"])
def test_nyx_hud_matches_same_surface_only(zone):
    position = surface(0, 1000, 0, zone)
    assert compass_bearing_deg(position, surface(-1, 1000, 0, "nyx1")) == pytest.approx(90)
    assert compass_bearing_deg(position, surface(-1, 1000, 0, "nyx2")) is None


@pytest.mark.parametrize("target, bearing", [
    (surface(0, 300, 1), 0),
    (surface(-1, 300, 1), 45),
    (surface(-1, 300, 0), 90),
    (surface(0, 300, -1), 180),
    (surface(1, 300, 0), 270),
])
def test_equator_uses_negative_x_for_east_on_positive_y_meridian(target, bearing):
    position = surface(0, 300, 0, "STANTON 2b-Daymar")
    assert compass_bearing_deg(position, target) == pytest.approx(bearing)


@pytest.mark.parametrize("latitude", [-75, -30, 0, 30, 75])
def test_east_rotates_with_observer_and_altitude_is_irrelevant(latitude):
    angle = math.radians(latitude)
    position = surface(310 * math.cos(angle), 0, 310 * math.sin(angle))
    target = surface(300 * math.cos(angle), 1, 300 * math.sin(angle))
    assert compass_bearing_deg(position, target) == pytest.approx(90)


def test_great_circle_turns_poleward_between_two_northern_points():
    # 45 degrees north, 90 degrees of longitude east.
    angle = math.degrees(math.atan2(1, math.sin(math.pi / 4)))
    assert compass_bearing_deg(surface(300, 0, 300), surface(0, 300, 300)) == pytest.approx(angle)


@pytest.mark.parametrize("position, target", [
    (surface(0, 0, 300), surface(300, 0, 0)),
    (surface(0, 300, 0), surface(0, -300, 0)),
    (surface(0, 300, 0), surface(0, 310, 0)),
    (surface(0, 300, 0), surface(0, 300, 0)),
    (surface(0, 10, 0), surface(200, 300, 0)),
    (surface(0, 300, 0), surface(1, 2, 3)),
    (surface(0, None, 0), surface(2, 300, 0)),
    (surface(0, 300, 0), surface(math.nan, 300, 0)),
    (surface(0, 300, 0), surface(1, 300, 0, "Stanton_2c_Daymar")),
    (surface(0, 300, 0), surface(1, 300, 0, None)),
    (surface(0, 300, 0), dict(surface(1, 300, 0), kind="space")),
    (surface(0, 300, 0), None),
])
def test_uncertain_frame_or_undefined_direction_hides_ship_turn(position, target):
    assert compass_bearing_deg(position, target) is None


@pytest.mark.parametrize("name", [None, "Unknown", "SolarSystem_Stanton", "Root", "jumppoint_nyx_castra"])
def test_non_planetary_frames_are_ignored_even_when_matching(name):
    assert compass_bearing_deg(surface(0, 300, 0, name), surface(1, 300, 0, name)) is None


@pytest.mark.parametrize("bearing, heading, expected", [
    (125, 80, 45), (1, 359, 2), (359, 1, -2), (180, 0, -180), (0, 360, 0),
    (None, 20, None), (90, None, None), (math.inf, 0, None), (50, math.nan, None),
])
def test_shortest_turn_and_missing_instruments(bearing, heading, expected):
    assert heading_correction_deg(bearing, heading) == expected
