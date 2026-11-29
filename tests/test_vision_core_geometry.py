"""SafeOps Vision core — zone geometry (pure)."""

from __future__ import annotations

import pytest

from app.services.vision import geometry as g

SQUARE = [[0.1, 0.2], [0.9, 0.2], [0.9, 0.95], [0.1, 0.95]]


def test_valid_square_round_trips_as_open_ring():
    assert g.validate_polygon(SQUARE) == SQUARE


def test_explicit_closing_point_is_dropped():
    assert g.validate_polygon(SQUARE + [SQUARE[0]]) == SQUARE


def test_consecutive_duplicates_are_collapsed():
    pts = [SQUARE[0], SQUARE[0], SQUARE[1], SQUARE[2], SQUARE[2], SQUARE[3]]
    assert g.validate_polygon(pts) == SQUARE


def test_dict_points_accepted():
    pts = [{"x": p[0], "y": p[1]} for p in SQUARE]
    assert g.validate_polygon(pts) == SQUARE


def test_rounded_to_six_decimals():
    out = g.validate_polygon([[0.1234567891, 0.1], [0.9, 0.1], [0.9, 0.9]])
    assert out[0][0] == 0.123457


@pytest.mark.parametrize("pts, msg", [
    ([[0.1, 0.1], [0.9, 0.1]], "at least 3"),
    ([[0.1, 0.1], [0.9, 0.1], [0.1, 0.1]], "at least 3"),          # closing point leaves 2
    ([[0.1, 0.1], [1.2, 0.1], [0.5, 0.9]], "normalised"),
    ([[-0.01, 0.1], [0.9, 0.1], [0.5, 0.9]], "normalised"),
    ([[0.1, "a"], [0.9, 0.1], [0.5, 0.9]], "pair of numbers"),
    ([[0.1, True], [0.9, 0.1], [0.5, 0.9]], "pair of numbers"),
    ([[0.1], [0.9, 0.1], [0.5, 0.9]], "pair of numbers"),
    ([[0.1, float("nan")], [0.9, 0.1], [0.5, 0.9]], "finite"),
    ("not a list", "list of"),
])
def test_rejects_bad_input(pts, msg):
    with pytest.raises(g.PolygonError, match=msg):
        g.validate_polygon(pts)


def test_bowtie_self_intersection_rejected():
    bowtie = [[0.1, 0.1], [0.9, 0.9], [0.9, 0.1], [0.1, 0.9]]
    with pytest.raises(g.PolygonError, match="cross"):
        g.validate_polygon(bowtie)


def test_spike_folding_back_rejected():
    # 0.5,0.5 → 0.9,0.5 → 0.7,0.5 folds back along the same line
    spike = [[0.1, 0.1], [0.5, 0.5], [0.9, 0.5], [0.7, 0.5], [0.1, 0.9]]
    with pytest.raises(g.PolygonError):
        g.validate_polygon(spike)


def test_vertex_touching_another_edge_rejected():
    # the 5th vertex lies exactly on the first edge
    pts = [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.5, 0.9], [0.5, 0.1]]
    with pytest.raises(g.PolygonError):
        g.validate_polygon(pts)


def test_concave_polygon_is_fine():
    l_shape = [[0.1, 0.1], [0.6, 0.1], [0.6, 0.4], [0.4, 0.4], [0.4, 0.9], [0.1, 0.9]]
    assert len(g.validate_polygon(l_shape)) == 6


def test_area_threshold():
    tiny = [[0.5, 0.5], [0.52, 0.5], [0.52, 0.52], [0.5, 0.52]]  # 0.0004
    with pytest.raises(g.PolygonError, match="too small"):
        g.validate_polygon(tiny)
    ok = [[0.5, 0.5], [0.53, 0.5], [0.53, 0.53], [0.5, 0.53]]  # 0.0009
    assert g.validate_polygon(ok)


def test_collinear_points_have_no_area():
    with pytest.raises(g.PolygonError):
        g.validate_polygon([[0.1, 0.1], [0.5, 0.5], [0.9, 0.9]])


def test_point_cap():
    import math
    many = [[0.5 + 0.4 * math.cos(2 * math.pi * i / 120), 0.5 + 0.4 * math.sin(2 * math.pi * i / 120)] for i in range(120)]
    with pytest.raises(g.PolygonError, match="at most"):
        g.validate_polygon(many)


def test_polygon_area_shoelace():
    assert g.polygon_area([(0, 0), (1, 0), (1, 1), (0, 1)]) == pytest.approx(1.0)
    assert g.polygon_area([(0, 0), (1, 0), (0, 1)]) == pytest.approx(0.5)


def test_segments_intersect_cases():
    assert g.segments_intersect((0, 0), (1, 1), (0, 1), (1, 0))          # crossing
    assert g.segments_intersect((0, 0), (1, 0), (0.5, 0), (0.5, 1))      # T-touch
    assert g.segments_intersect((0, 0), (1, 0), (0.5, 0), (2, 0))        # collinear overlap
    assert not g.segments_intersect((0, 0), (1, 0), (0, 1), (1, 1))      # parallel
    assert not g.segments_intersect((0, 0), (1, 0), (2, 0), (3, 0))      # collinear disjoint


def test_point_in_polygon_inside_outside_boundary():
    assert g.point_in_polygon(0.5, 0.5, SQUARE)
    assert not g.point_in_polygon(0.05, 0.5, SQUARE)
    assert not g.point_in_polygon(0.5, 0.99, SQUARE)
    assert g.point_in_polygon(0.1, 0.5, SQUARE)          # on an edge counts as inside
    assert g.point_in_polygon(0.9, 0.95, SQUARE)         # on a vertex


def test_point_in_concave_polygon_notch():
    l_shape = [[0.1, 0.1], [0.6, 0.1], [0.6, 0.4], [0.4, 0.4], [0.4, 0.9], [0.1, 0.9]]
    assert g.point_in_polygon(0.2, 0.8, l_shape)
    assert not g.point_in_polygon(0.5, 0.8, l_shape)     # inside the notch


def test_foot_point_is_bottom_centre():
    assert g.foot_point([0.41, 0.22, 0.52, 0.71]) == pytest.approx((0.465, 0.71))
    # the contract's bbox: foot inside the helmet zone
    x, y = g.foot_point([0.41, 0.22, 0.52, 0.71])
    assert g.point_in_polygon(x, y, SQUARE)


def test_foot_point_bad_bbox():
    with pytest.raises(ValueError):
        g.foot_point([0.1, 0.2, 0.3])


def test_calibration_validation():
    ok = g.validate_calibration({"p1": {"x": 0.2, "y": 0.8}, "p2": {"x": 0.6, "y": 0.8}, "distanceM": 5})
    assert ok == {"p1": {"x": 0.2, "y": 0.8}, "p2": {"x": 0.6, "y": 0.8}, "distanceM": 5.0}
    assert g.validate_calibration(None) is None
    for bad in (
        {"p1": {"x": 0.2, "y": 0.8}, "p2": {"x": 0.2, "y": 0.8}, "distanceM": 5},   # same point
        {"p1": {"x": 0.2, "y": 0.8}, "p2": {"x": 0.6, "y": 0.8}, "distanceM": 0},
        {"p1": {"x": 1.2, "y": 0.8}, "p2": {"x": 0.6, "y": 0.8}, "distanceM": 5},
        {"p1": {"x": 0.2, "y": 0.8}, "distanceM": 5},
        "x",
    ):
        with pytest.raises(g.CalibrationError):
            g.validate_calibration(bad)
