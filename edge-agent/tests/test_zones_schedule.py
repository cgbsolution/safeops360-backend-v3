from datetime import datetime, timezone

import pytest

from edge_agent.config_model import ZoneConfig
from edge_agent.schedule import Schedule
from edge_agent.zones import Zone, foot_point

SQUARE = [(0.2, 0.2), (0.8, 0.2), (0.8, 0.8), (0.2, 0.8)]


# ---------------------------------------------------------------- foot point in polygon -------
def test_foot_point_is_bottom_centre():
    assert foot_point((0.1, 0.2, 0.3, 0.9)) == pytest.approx((0.2, 0.9))


def test_foot_point_inside_vs_box_centre():
    z = Zone(ZoneConfig("z", "z", "RESTRICTED", SQUARE))
    # box centre is ABOVE the zone, but the feet are inside -> in zone
    assert z.contains_foot((0.45, 0.05, 0.55, 0.5))
    # box centre is inside the zone, but the feet are below it -> NOT in zone
    assert not z.contains_foot((0.45, 0.5, 0.55, 0.95))


def test_foot_point_boundary_counts_as_inside():
    z = Zone(ZoneConfig("z", "z", "RESTRICTED", SQUARE))
    assert z.contains_foot((0.4, 0.1, 0.6, 0.8))        # foot exactly on the bottom edge
    assert not z.contains_foot((0.4, 0.1, 0.6, 0.8001))


def test_concave_polygon():
    L = [(0.1, 0.1), (0.9, 0.1), (0.9, 0.3), (0.3, 0.3), (0.3, 0.9), (0.1, 0.9)]
    z = Zone(ZoneConfig("z", "z", "PEDESTRIAN_LANE", L))
    assert z.contains_point((0.2, 0.8))
    assert not z.contains_point((0.6, 0.6))  # inside the bounding box, outside the L


def test_overlap_share_of_zone():
    z = Zone(ZoneConfig("z", "z", "EXIT_KEEP_CLEAR", SQUARE))  # area 0.36
    assert z.overlap_share_of_zone((0.2, 0.2, 0.5, 0.8)) == pytest.approx(0.5)
    assert z.overlap_share_of_zone((0.0, 0.0, 0.1, 0.1)) == 0.0


# ---------------------------------------------------------------- schedules -------------------
IST = "Asia/Kolkata"


def at_ist(y, m, d, hh, mm):
    from zoneinfo import ZoneInfo

    return datetime(y, m, d, hh, mm, tzinfo=ZoneInfo(IST)).astimezone(timezone.utc)


def test_day_window():
    s = Schedule.from_json({"days": [1, 2, 3, 4, 5], "windows": [{"start": "06:00", "end": "22:00"}]})
    assert s.is_active(at_ist(2026, 11, 30, 6, 0), IST)        # Monday 06:00 (start inclusive)
    assert s.is_active(at_ist(2026, 11, 30, 21, 59), IST)
    assert not s.is_active(at_ist(2026, 11, 30, 22, 0), IST)   # end exclusive
    assert not s.is_active(at_ist(2026, 11, 30, 5, 59), IST)
    assert not s.is_active(at_ist(2026, 12, 5, 10, 0), IST)    # Saturday


def test_midnight_wrap_belongs_to_start_day():
    # Friday night shift 22:00 -> 06:00
    s = Schedule.from_json({"days": [5], "windows": [{"start": "22:00", "end": "06:00"}]})
    assert s.is_active(at_ist(2026, 12, 4, 23, 30), IST)       # Fri 23:30
    assert s.is_active(at_ist(2026, 12, 5, 5, 59), IST)        # Sat 05:59 (wrapped part of Friday's window)
    assert not s.is_active(at_ist(2026, 12, 5, 6, 0), IST)     # Sat 06:00
    assert not s.is_active(at_ist(2026, 12, 5, 23, 0), IST)    # Sat night: Saturday is not a listed day
    assert not s.is_active(at_ist(2026, 12, 4, 5, 0), IST)     # Fri 05:00 belongs to Thursday's window


def test_timezone_is_plant_local():
    s = Schedule.from_json({"days": [1], "windows": [{"start": "09:00", "end": "10:00"}]})
    # 03:45 UTC Monday = 09:15 IST Monday
    assert s.is_active(datetime(2026, 11, 30, 3, 45, tzinfo=timezone.utc), IST)
    assert not s.is_active(datetime(2026, 11, 30, 9, 15, tzinfo=timezone.utc), IST)


def test_null_schedule_and_whole_day():
    assert Schedule.from_json(None) is None
    s = Schedule.from_json({"days": [7], "windows": []})
    assert s.is_active(at_ist(2026, 12, 6, 0, 0), IST)  # Sunday, whole day
    assert not s.is_active(at_ist(2026, 12, 7, 0, 0), IST)


def test_bad_schedule_rejected():
    with pytest.raises(ValueError):
        Schedule.from_json({"days": [0], "windows": []})
    with pytest.raises(ValueError):
        Schedule.from_json({"days": [1], "windows": [{"start": "25:00", "end": "26:00"}]})
