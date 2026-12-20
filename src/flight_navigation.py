"""Local compass and speed plausibility checks for telemetry-assisted navigation."""
import math
from itertools import pairwise

from navigation import _normalize_zone, _surface_is_body_relative, normalize_angle_signed


# At the default 20 Hz allow two periods of capture/receipt skew at an edge.
# Longer gaps inside the interval invalidate the speed constraint entirely.
_MAX_EDGE_S = 0.10
_MAX_GAP_S = 0.25
# Allow a few metres for OCR quantisation and rotation about the ship's
# pivot. Increase the timing allowance in motion, up to the original 20 m.
_REST_MARGIN_M = 3.0
_TIMING_ALLOWANCE_S = 0.20
_POSITION_MARGIN_M = 20.0
_TRAVEL_MARGIN = 0.10


def sample_at_capture(snapshot, t_capture):
    """Pair a screenshot with the nearest local receipt, within two 20 Hz ticks."""
    if snapshot.status != "connected" or not snapshot.samples or t_capture is None:
        return None
    sample = min(snapshot.samples, key=lambda s: abs(s.t - t_capture))
    return sample if t_capture - _MAX_EDGE_S <= sample.t <= t_capture + _MAX_EDGE_S else None


def travel_limit_km(samples, start_t, end_t) -> float | None:
    """Conservative displacement limit between two OCR capture times.

    Integrate speed (m/s) over the capture interval in monotonic seconds.
    Compare raw coordinates from the same frame against the last accepted
    raw fix. A turn can make displacement much shorter than the path length.
    Return None to use the ordinary OCR checks when coverage is insufficient.
    """
    if start_t is None or end_t is None or not samples or len(samples) < 2:
        return None
    if not math.isfinite(start_t) or not math.isfinite(end_t) or end_t <= start_t:
        return None

    first, last = samples[0], samples[-1]
    if first.t >= end_t or last.t <= start_t:
        return None
    if first.t > start_t + _MAX_EDGE_S or last.t < end_t - _MAX_EDGE_S:
        return None

    # Hold the nearest speed only at an uncovered edge. Interior endpoints
    # are interpolated so an OCR worker's latency cannot extend the integral.
    distance_m = max(0.0, first.t - start_t) * first.speed_m_s
    distance_m += max(0.0, end_t - last.t) * last.speed_m_s
    for left, right in pairwise(samples):
        gap = right.t - left.t
        if not math.isfinite(gap) or gap <= 0:
            return None
        if right.t <= start_t or left.t >= end_t:
            continue
        if gap > _MAX_GAP_S:
            return None
        if not all(math.isfinite(v) and v >= 0 for v in (left.speed_m_s, right.speed_m_s)):
            return None
        start = max(start_t, left.t)
        end = min(end_t, right.t)
        slope = (right.speed_m_s - left.speed_m_s) / gap
        start_speed = left.speed_m_s + slope * (start - left.t)
        end_speed = left.speed_m_s + slope * (end - left.t)
        distance_m += 0.5 * (start_speed + end_speed) * (end - start)

    average_speed = distance_m / (end_t - start_t)
    margin = min(_POSITION_MARGIN_M, _REST_MARGIN_M + average_speed * _TIMING_ALLOWANCE_S)
    limit_m = distance_m * (1.0 + _TRAVEL_MARGIN) + margin
    return limit_m / 1000.0 if math.isfinite(limit_m) else None


def compass_bearing_deg(position, target) -> float | None:
    """Clockwise local azimuth of a surface POI in a body-centred OOC.

    Assume +Z is planetary north. East is +Z cross up, pointing toward
    -X on the +Y meridian as in SpaceDrive's existing OOC convention.
    Unknown frames and ill-conditioned projections defer to classic guidance.
    """
    if not position or not target or target.get("kind") != "surface":
        return None
    # Fuzzy OCR matching can conflate similarly named moons. Require both
    # frame names here even if legacy navigation has already locked a zone.
    zone = _normalize_zone(position.get("ooc"))
    if not zone or zone.startswith(("unknown", "root", "solarsystem", "jumppoint")):
        return None
    if zone != _normalize_zone(target.get("ooc")):
        return None
    for point in (position, target):
        for axis in ("x", "y", "z"):
            value = point.get(axis)
            if not isinstance(value, (int, float)) or not math.isfinite(value):
                return None
    if not _surface_is_body_relative(position, target):
        return None

    x, y, z = position["x"], position["y"], position["z"]
    equatorial = math.hypot(x, y)
    if equatorial < 0.001:  # Within one metre of a pole, east is unstable.
        return None
    radius = math.hypot(equatorial, z)
    cos_lon, sin_lon = x / equatorial, y / equatorial
    cos_lat, sin_lat = equatorial / radius, z / radius

    # Both local unit vectors are tangent to the sphere. Dotting the target
    # directly with them removes its radial component and the observer offset.
    tx, ty, tz = target["x"], target["y"], target["z"]
    east = -sin_lon * tx + cos_lon * ty
    north = cos_lat * tz - sin_lat * (cos_lon * tx + sin_lon * ty)
    if math.hypot(east, north) < 0.001:  # Radial target or antipode.
        return None
    return math.degrees(math.atan2(east, north)) % 360.0


def heading_correction_deg(bearing, heading) -> float | None:
    """Shortest turn in [-180, 180) degrees, positive to the right."""
    if bearing is None or heading is None:
        return None
    if not math.isfinite(bearing) or not math.isfinite(heading):
        return None
    return normalize_angle_signed(bearing - heading)


class BearingStabilizer:
    """Smooth only the direction to the target, once per accepted GPS fix.

    The heading never enters this filter. At cruise, on a new target or
    after loss of tracking, take the new azimuth immediately.
    """
    def __init__(self):
        self.reset()

    def reset(self):
        self.value = self.raw = self.timestamp = None
        self.target = None
        self.at_rest = False

    def update(self, bearing, timestamp, speed, target):
        if bearing is None:
            self.reset()
            return
        resting = speed is not None and 0 <= speed < 1.0
        value = bearing
        if self.value is not None and self.target is target and resting and self.at_rest:
            elapsed = timestamp - self.timestamp
            change = normalize_angle_signed(bearing - self.value)
            if 0 < elapsed < 2 and abs(change) < 10:
                # Shortest arc across north. Ignore sub-pixel jitter but
                # preserve slow drift as soon as the error exceeds 0.1°.
                gain = -math.expm1(-elapsed / 0.85) if abs(change) > 0.1 else 0.0
                value = (self.value + gain * change) % 360.0
        self.target = target
        self.raw, self.value = bearing, value
        self.timestamp, self.at_rest = timestamp, resting
