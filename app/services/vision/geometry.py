"""Normalised-image geometry for zones (pure: no DB, no I/O).

Coordinates are normalised to the camera frame: x and y in [0, 1], origin at
the top-left, y growing downwards (image convention). A zone polygon is stored
as an OPEN ring `[[x, y], ...]` (the closing point is implied), which is the
shape the edge config payload carries (docs/vision/ARCHITECTURE.md §4).

`validate_polygon` is the one gate every zone write passes through:
  • 3 to MAX_POINTS points, each a pair of finite numbers in [0, 1];
  • a repeated closing point is dropped ("close if needed"), consecutive
    duplicate points are collapsed;
  • no self-intersection (every pair of non-adjacent edges is tested, and
    adjacent edges may not fold back over each other);
  • area > MIN_AREA (0.0005 of the frame, ~ a 2.2 % × 2.2 % square).
It returns the normalised ring (rounded to 6 decimals) or raises PolygonError
with a sentence the UI can show as-is.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

MIN_AREA = 0.0005
MAX_POINTS = 100
EPS = 1e-9
DECIMALS = 6

Point = tuple[float, float]


class PolygonError(ValueError):
    """A zone polygon failed validation; str(e) is user-facing."""


class CalibrationError(ValueError):
    """A two-point distance calibration failed validation; str(e) is user-facing."""


# ── primitives ───────────────────────────────────────────────────────────────
def _num(v: Any) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise PolygonError("Every polygon point must be a pair of numbers [x, y]")
    f = float(v)
    if not math.isfinite(f):
        raise PolygonError("Polygon coordinates must be finite numbers")
    return f


def _as_point(p: Any) -> Point:
    if isinstance(p, dict):
        if "x" not in p or "y" not in p:
            raise PolygonError("Every polygon point must be a pair of numbers [x, y]")
        x, y = _num(p["x"]), _num(p["y"])
    elif isinstance(p, Sequence) and not isinstance(p, (str, bytes)) and len(p) == 2:
        x, y = _num(p[0]), _num(p[1])
    else:
        raise PolygonError("Every polygon point must be a pair of numbers [x, y]")
    if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
        raise PolygonError("Polygon coordinates must be normalised to the frame (0 to 1)")
    return (x, y)


def _same(a: Point, b: Point) -> bool:
    return abs(a[0] - b[0]) <= EPS and abs(a[1] - b[1]) <= EPS


def polygon_area(points: Sequence[Point]) -> float:
    """Unsigned shoelace area of an open ring."""
    n = len(points)
    if n < 3:
        return 0.0
    s = 0.0
    for i in range(n):
        x1, y1 = points[i]
        x2, y2 = points[(i + 1) % n]
        s += x1 * y2 - x2 * y1
    return abs(s) / 2.0


def _orient(a: Point, b: Point, c: Point) -> int:
    v = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    if abs(v) <= EPS:
        return 0
    return 1 if v > 0 else -1


def _on_segment(a: Point, b: Point, p: Point) -> bool:
    """p is collinear with a-b and lies within its bounding box."""
    return (min(a[0], b[0]) - EPS <= p[0] <= max(a[0], b[0]) + EPS
            and min(a[1], b[1]) - EPS <= p[1] <= max(a[1], b[1]) + EPS)


def segments_intersect(p1: Point, p2: Point, p3: Point, p4: Point) -> bool:
    """True when segment p1-p2 and segment p3-p4 share at least one point
    (proper crossing, touching, or collinear overlap)."""
    o1, o2 = _orient(p1, p2, p3), _orient(p1, p2, p4)
    o3, o4 = _orient(p3, p4, p1), _orient(p3, p4, p2)
    if o1 != o2 and o3 != o4 and 0 not in (o1, o2, o3, o4):
        return True
    if o1 == 0 and _on_segment(p1, p2, p3):
        return True
    if o2 == 0 and _on_segment(p1, p2, p4):
        return True
    if o3 == 0 and _on_segment(p3, p4, p1):
        return True
    if o4 == 0 and _on_segment(p3, p4, p2):
        return True
    return False


def _adjacent_fold(a: Point, b: Point, c: Point) -> bool:
    """Edges a-b and b-c share b; they are invalid when they are collinear and
    point back over each other (a spike), i.e. c lies on a-b or a lies on b-c."""
    if _orient(a, b, c) != 0:
        return False
    # collinear: overlap iff the direction reverses at b
    dx1, dy1 = b[0] - a[0], b[1] - a[1]
    dx2, dy2 = c[0] - b[0], c[1] - b[1]
    return dx1 * dx2 + dy1 * dy2 < 0


def is_simple(points: Sequence[Point]) -> bool:
    """No two edges of the open ring intersect except adjacent edges at their
    shared vertex (and adjacent edges don't fold back)."""
    n = len(points)
    edges = [(points[i], points[(i + 1) % n]) for i in range(n)]
    for i in range(n):
        a, b = edges[i]
        c = edges[(i + 1) % n][1]
        if _adjacent_fold(a, b, c):
            return False
        for j in range(i + 1, n):
            if j == i + 1 or (i == 0 and j == n - 1):
                continue  # adjacent edges share a vertex by construction
            if segments_intersect(a, b, edges[j][0], edges[j][1]):
                return False
    return True


# ── the gate ─────────────────────────────────────────────────────────────────
def validate_polygon(raw: Any) -> list[list[float]]:
    """Validate and normalise a zone polygon; returns an open ring of [x, y]."""
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise PolygonError("A polygon is a list of [x, y] points")
    if len(raw) > MAX_POINTS + 1:
        raise PolygonError(f"A polygon may have at most {MAX_POINTS} points")
    pts = [_as_point(p) for p in raw]
    # collapse consecutive duplicates, then drop an explicit closing point
    ring: list[Point] = []
    for p in pts:
        if not ring or not _same(ring[-1], p):
            ring.append(p)
    if len(ring) > 1 and _same(ring[0], ring[-1]):
        ring.pop()
    if len(ring) < 3:
        raise PolygonError("A polygon needs at least 3 distinct points")
    if len(ring) > MAX_POINTS:
        raise PolygonError(f"A polygon may have at most {MAX_POINTS} points")
    if not is_simple(ring):
        raise PolygonError("The polygon's edges cross each other; redraw it without self-intersections")
    area = polygon_area(ring)
    if area <= MIN_AREA:
        raise PolygonError(
            f"The polygon is too small ({area:.5f} of the frame; it must be larger than {MIN_AREA})"
        )
    return [[round(x, DECIMALS), round(y, DECIMALS)] for x, y in ring]


# ── runtime helpers (shared with the zone-editor preview and tests) ──────────
def point_in_polygon(x: float, y: float, polygon: Sequence[Sequence[float]]) -> bool:
    """Ray casting. A point ON the boundary counts as inside (a foot exactly on
    the painted line is in the zone)."""
    pts = [(float(p[0]), float(p[1])) for p in polygon]
    n = len(pts)
    if n < 3:
        return False
    for i in range(n):
        a, b = pts[i], pts[(i + 1) % n]
        if _orient(a, b, (x, y)) == 0 and _on_segment(a, b, (x, y)):
            return True
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = pts[i]
        xj, yj = pts[j]
        if (yi > y) != (yj > y):
            x_cross = (xj - xi) * (y - yi) / (yj - yi) + xi
            if x < x_cross:
                inside = not inside
        j = i
    return inside


def foot_point(bbox: Sequence[float]) -> tuple[float, float]:
    """Bottom-centre of a normalised [x1, y1, x2, y2] box: where a person stands."""
    if len(bbox) != 4:
        raise ValueError("bbox must be [x1, y1, x2, y2]")
    x1, y1, x2, y2 = (float(v) for v in bbox)
    return ((x1 + x2) / 2.0, max(y1, y2))


def validate_calibration(raw: Any) -> dict[str, Any] | None:
    """Two-point distance calibration `{p1:{x,y}, p2:{x,y}, distanceM}` for the
    proximity rules; None clears it."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise CalibrationError("Calibration must be {p1:{x,y}, p2:{x,y}, distanceM}")
    try:
        p1 = _as_point(raw.get("p1"))
        p2 = _as_point(raw.get("p2"))
    except PolygonError as e:
        raise CalibrationError("Calibration points must be {x, y} normalised to the frame (0 to 1)") from e
    if math.dist(p1, p2) < 0.01:
        raise CalibrationError("The two calibration points must be further apart")
    d = raw.get("distanceM")
    if isinstance(d, bool) or not isinstance(d, (int, float)) or not math.isfinite(float(d)):
        raise CalibrationError("distanceM must be a number of metres")
    if not (0.1 <= float(d) <= 1000):
        raise CalibrationError("distanceM must be between 0.1 and 1000 metres")
    return {
        "p1": {"x": round(p1[0], DECIMALS), "y": round(p1[1], DECIMALS)},
        "p2": {"x": round(p2[0], DECIMALS), "y": round(p2[1], DECIMALS)},
        "distanceM": float(d),
    }


__all__ = [
    "MIN_AREA", "MAX_POINTS", "PolygonError", "CalibrationError",
    "validate_polygon", "polygon_area", "segments_intersect", "is_simple",
    "point_in_polygon", "foot_point", "validate_calibration",
]
