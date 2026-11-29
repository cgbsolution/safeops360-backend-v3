"""Zone geometry (shapely), all in normalised 0..1 image coordinates.

A person (or vehicle) is "in" a zone when its **foot point** - the bottom-centre of its bounding
box - lies inside the polygon or on its boundary. Area overlap (EXIT_BLOCKED, HOT_WORK flames) uses
the box polygon instead.

Distances for VEHICLE_PERSON_PROXIMITY use the camera's two-point calibration
`{p1, p2, distanceM}`: two image points (normalised) a known real distance apart, ideally on the
floor at the depth where people and vehicles meet. metres-per-pixel = distanceM / |p1 p2| (pixels,
using the real frame size). This is a flat-floor, no-perspective approximation, accurate near the
calibration line and increasingly rough away from it; without calibration the rule falls back to a
pixel threshold.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence

from shapely.geometry import Point, Polygon, box
from shapely.prepared import prep

from edge_agent.config_model import Calibration, ZoneConfig

BBox = tuple[float, float, float, float]


def foot_point(bbox: BBox) -> tuple[float, float]:
    x1, _, x2, y2 = bbox
    return ((x1 + x2) / 2.0, y2)


class Zone:
    def __init__(self, cfg: ZoneConfig):
        self.cfg = cfg
        self.zone_id = cfg.zone_id
        self.zone_type = cfg.zone_type
        self.polygon = Polygon(cfg.polygon)
        self._prepared = prep(self.polygon)
        self.area = self.polygon.area

    def contains_point(self, xy: tuple[float, float]) -> bool:
        return self._prepared.covers(Point(xy))

    def contains_foot(self, bbox: BBox) -> bool:
        return self.contains_point(foot_point(bbox))

    def overlap_share_of_zone(self, bbox: BBox) -> float:
        """Share of the zone's area covered by the box (EXIT_BLOCKED `overlapPct`)."""
        if self.area <= 0:
            return 0.0
        return self.polygon.intersection(box(*bbox)).area / self.area

    def intersects_box(self, bbox: BBox) -> bool:
        return self._prepared.intersects(box(*bbox))


def build_zones(cfgs: Sequence[ZoneConfig]) -> dict[str, Zone]:
    return {z.zone_id: Zone(z) for z in cfgs}


def pixel_distance(a: tuple[float, float], b: tuple[float, float], frame_wh: tuple[int, int]) -> float:
    w, h = frame_wh
    return math.hypot((a[0] - b[0]) * w, (a[1] - b[1]) * h)


@dataclass
class Scale:
    metres_per_px: float | None

    @classmethod
    def from_calibration(cls, cal: Calibration | None, frame_wh: tuple[int, int]) -> "Scale":
        if cal is None:
            return cls(None)
        px = pixel_distance(cal.p1, cal.p2, frame_wh)
        if px <= 0:
            return cls(None)
        return cls(cal.distance_m / px)

    def metres(self, px: float) -> float | None:
        return None if self.metres_per_px is None else px * self.metres_per_px


def closest_point_on_bottom_edge(bbox: BBox, p: tuple[float, float]) -> tuple[float, float]:
    """Nearest point to `p` on a vehicle box's bottom edge (its ground contact line)."""
    x1, _, x2, y2 = bbox
    return (min(max(p[0], x1), x2), y2)


def ground_distance_px(person: BBox, vehicle: BBox, frame_wh: tuple[int, int]) -> float:
    fp = foot_point(person)
    return pixel_distance(fp, closest_point_on_bottom_edge(vehicle, fp), frame_wh)
