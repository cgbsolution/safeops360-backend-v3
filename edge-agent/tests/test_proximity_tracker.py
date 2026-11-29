import numpy as np
import pytest

from edge_agent.config_model import Calibration, RuleBinding, ZoneConfig
from edge_agent.detector import Detection
from edge_agent.rules import FrameContext, ev_proximity
from edge_agent.tracker import ByteTracker, Track, hungarian, linear_assignment
from edge_agent.zones import Scale, Zone, ground_distance_px, pixel_distance


# ---------------------------------------------------------------- calibration maths -----------
def test_two_point_calibration_scale():
    cal = Calibration(p1=(0.2, 0.8), p2=(0.6, 0.8), distance_m=8.0)
    s = Scale.from_calibration(cal, (640, 360))
    assert s.metres_per_px == pytest.approx(8.0 / 256.0)    # |p1p2| = 0.4 * 640 px
    assert s.metres(96) == pytest.approx(3.0)


def test_calibration_uses_real_pixels_not_normalised_units():
    cal = Calibration(p1=(0.5, 0.2), p2=(0.5, 0.6), distance_m=4.0)   # vertical: 0.4 * 360 = 144 px
    assert Scale.from_calibration(cal, (640, 360)).metres_per_px == pytest.approx(4.0 / 144.0)
    assert Scale.from_calibration(cal, (1920, 1080)).metres_per_px == pytest.approx(4.0 / 432.0)


def test_ground_distance_to_vehicle_bottom_edge():
    person = (0.48, 0.5, 0.52, 0.80)          # foot (0.5, 0.8) -> (320, 288)
    vehicle = (0.10, 0.70, 0.30, 0.90)        # bottom edge y = 324 px, x 64..192
    d = ground_distance_px(person, vehicle, (640, 360))
    assert d == pytest.approx(pixel_distance((0.5, 0.8), (0.3, 0.9), (640, 360)))
    vehicle_under = (0.40, 0.70, 0.60, 0.90)  # horizontally overlapping -> pure vertical gap
    assert ground_distance_px(person, vehicle_under, (640, 360)) == pytest.approx(36.0)


def _track(tid, cls, bbox, conf=0.9):
    t = Track(track_id=tid, cls=cls, bbox=bbox, conf=conf, label=cls, first_t=0.0, last_t=1.0, score_ema=conf)
    t.history.append((0.0, bbox))
    t.history.append((1.0, bbox))
    return t


def _binding(zone_id=None, **p):
    params = {"proximityM": 3.0, "proximityPx": 120, "highBelowM": 1.5}
    params.update(p)
    return RuleBinding("b", "VEHICLE_PERSON_PROXIMITY", zone_id, 0.5, 0.5, 60, 2, None, ["person", "vehicle"], params)


def _ctx(tracks, cal=None, zones=None):
    return FrameContext(t=1.0, frame_wh=(640, 360), tracks=tracks, detections=[], zones=zones or {},
                        scale=Scale.from_calibration(cal, (640, 360)))


def test_proximity_rule_with_calibration_and_high_hint():
    cal = Calibration((0.2, 0.8), (0.6, 0.8), 8.0)
    obs = ev_proximity(_binding(), _ctx([_track(1, "person", (0.48, 0.5, 0.52, 0.80)),
                                         _track(2, "vehicle", (0.40, 0.70, 0.60, 0.90))], cal))
    o = obs["1"]
    assert o.hit and o.extras["distanceM"] == pytest.approx(36 * 8 / 256, abs=0.01)  # 1.125 m
    assert o.extras["severityHint"] == "HIGH"


def test_proximity_not_close_when_calibrated_far():
    cal = Calibration((0.2, 0.8), (0.6, 0.8), 8.0)
    obs = ev_proximity(_binding(), _ctx([_track(1, "person", (0.88, 0.5, 0.92, 0.80)),
                                         _track(2, "vehicle", (0.05, 0.70, 0.25, 0.90))], cal))
    assert not obs["1"].hit


def test_proximity_pixel_fallback_without_calibration():
    tracks = [_track(1, "person", (0.48, 0.5, 0.52, 0.80)), _track(2, "vehicle", (0.40, 0.70, 0.60, 0.90))]
    o = ev_proximity(_binding(proximityPx=30), _ctx(tracks))["1"]
    assert not o.hit and o.extras["distanceM"] is None           # 36 px > 30 px
    o = ev_proximity(_binding(proximityPx=40), _ctx(tracks))["1"]
    assert o.hit and o.extras["distanceM"] is None and "severityHint" not in o.extras


def test_proximity_lane_conflict_with_moving_vehicle():
    lane = Zone(ZoneConfig("lane", "lane", "VEHICLE_LANE", [(0.0, 0.6), (1.0, 0.6), (1.0, 1.0), (0.0, 1.0)]))
    person = _track(1, "person", (0.05, 0.5, 0.09, 0.95))
    veh = Track(track_id=2, cls="vehicle", bbox=(0.7, 0.7, 0.9, 0.9), conf=0.9, label="truck", first_t=0, last_t=1.0,
                score_ema=0.9)
    veh.history.extend([(0.0, (0.5, 0.7, 0.7, 0.9)), (1.0, (0.7, 0.7, 0.9, 0.9))])  # moving 0.2/s
    o = ev_proximity(_binding(zone_id="lane", proximityPx=10), _ctx([person, veh], zones={"lane": lane}))["1"]
    assert o.hit and o.extras["laneConflict"] is True


# ---------------------------------------------------------------- tracker ---------------------
def test_hungarian_matches_bruteforce():
    rng = np.random.default_rng(3)
    import itertools

    for _ in range(20):
        n, m = int(rng.integers(1, 5)), int(rng.integers(1, 5))
        c = rng.random((n, m))
        pairs = hungarian(c)
        got = sum(c[r, k] for r, k in pairs)
        k = min(n, m)
        if n <= m:
            best = min(sum(c[i, p[i]] for i in range(n)) for p in itertools.permutations(range(m), n))
        else:
            best = min(sum(c[p[j], j] for j in range(m)) for p in itertools.permutations(range(n), m))
        assert len(pairs) == k and got == pytest.approx(best)


def test_linear_assignment_threshold():
    cost = np.array([[0.1, 0.9], [0.95, 0.99]])
    m, ur, uc = linear_assignment(cost, 0.8)
    assert m == [(0, 0)] and ur == [1] and uc == [1]


def _walk(n, x0=0.1, dx=0.05, y=0.3, w=0.07, h=0.3, conf=0.9):
    return [Detection("person", conf, (x0 + i * dx, y, x0 + i * dx + w, y + h)) for i in range(n)]


def test_tracker_keeps_id_for_fast_walker_at_3fps():
    tr = ByteTracker(fps=3.0)
    ids = set()
    for i, d in enumerate(_walk(12, dx=0.05)):   # moves ~0.7 box widths per sample
        out = tr.update([d], i / 3.0)
        ids |= {t.track_id for t in out}
    assert ids == {1}


def test_tracker_survives_low_score_occlusion_and_short_gap():
    tr = ByteTracker(fps=3.0)
    dets = _walk(15, dx=0.02)
    seen = []
    for i, d in enumerate(dets):
        if 5 <= i <= 6:
            d = Detection(d.cls, 0.25, d.bbox_norm)   # occluded: low score (ByteTrack 2nd association)
        if i in (9, 10):
            out = tr.update([], i / 3.0)              # missed entirely for 2 samples
        else:
            out = tr.update([d], i / 3.0)
        seen += [t.track_id for t in out]
    assert set(seen) == {1}


def test_tracker_separates_classes_and_people():
    tr = ByteTracker(fps=3.0)
    for i in range(6):
        out = tr.update([Detection("person", 0.9, (0.1, 0.3, 0.17, 0.6)),
                         Detection("person", 0.9, (0.7, 0.3, 0.77, 0.6)),
                         Detection("vehicle", 0.9, (0.1, 0.3, 0.17, 0.6))], i / 3.0)
    assert len({t.track_id for t in out}) == 3
    assert sorted(t.cls for t in out) == ["person", "person", "vehicle"]
