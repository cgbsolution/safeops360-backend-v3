"""The SafeOps Vision demo seed's scenario and guards (offline — the seed itself is never run here)."""

from __future__ import annotations

import io
import sys

import pytest

from scripts import seed_vision_demo as seed
from tests._vision_pipeline_data import CATALOGUE


def test_plan_is_sixty_findings_on_nw_and_sw_only():
    cases = seed.build_plan()
    assert len(cases) == 60
    assert {c.plant for c in cases} == {"NW", "SW"}
    assert all(seed.CAMERAS[c.camera]["plant"] == c.plant for c in cases)
    assert len(seed.CAMERAS) == 10
    assert all(c.rule in CATALOGUE for c in cases)
    assert [c.hours_ago for c in cases] == sorted((c.hours_ago for c in cases), reverse=True)  # oldest first
    assert max(c.hours_ago for c in cases) <= 14 * 24


def test_every_case_has_a_binding_and_a_zone():
    bound = {(cam, zone, rule) for cam, zone, rule, _ in seed.BINDINGS}
    for c in seed.build_plan():
        assert (c.camera, c.zone, c.rule) in bound, c.key
        if c.zone:
            assert c.zone in seed.CAMERAS[c.camera]["zones"], c.key


def test_two_rules_reach_auto_promote_thresholds():
    cases = seed.build_plan()
    opts = {(cam, zone, rule): o for cam, zone, rule, o in seed.BINDINGS}

    def reviewed(cam, rule):
        rs = [c for c in cases if c.camera == cam and c.rule == rule and c.outcome in ("ACCEPT", "REJECT")]
        acc = sum(c.outcome == "ACCEPT" for c in rs)
        return len(rs), acc / len(rs)

    n, p = reviewed("NW-01", "PPE_HELMET_MISSING")
    assert n >= opts[("NW-01", "helmet", "PPE_HELMET_MISSING")]["autoPromoteMinReviews"] and p >= 0.9
    assert opts[("NW-01", "helmet", "PPE_HELMET_MISSING")]["autoPromoteEnabled"] is True        # → ON
    assert any(c.outcome == "AUTO" for c in cases)
    n, p = reviewed("SW-02", "EXIT_BLOCKED")
    assert n >= opts[("SW-02", "exit", "EXIT_BLOCKED")]["autoPromoteMinReviews"] and p >= 0.9
    assert not opts[("SW-02", "exit", "EXIT_BLOCKED")].get("autoPromoteEnabled")                 # → ELIGIBLE
    assert CATALOGUE["PPE_HELMET_MISSING"]["auto"] and CATALOGUE["EXIT_BLOCKED"]["auto"]


def test_spread_covers_every_reject_reason_and_context_case():
    s = seed.plan_summary(seed.build_plan())
    assert set(s["rejectReasons"]) == {"FALSE_DETECTION", "WRONG_CLASS", "AUTHORISED_ACTIVITY", "OUTSIDE_ZONE",
                                       "DUPLICATE", "POOR_IMAGE", "NOT_A_SAFETY_ISSUE", "OTHER"}
    assert set(s["contexts"]) == {"HOT_PERMIT_FIREWATCH", "HOT_PERMIT_NO_FIREWATCH", "SIMOPS"}
    keys = {c.key for c in seed.build_plan()}
    assert {"hot-nopermit", "hot-firewatch", "hot-nofirewatch", "guard-loto", "guard-noloto", "simops"} <= keys
    assert {"MERGE", "SUPPRESSED", "PENDING", "AUTO", "ACCEPT_EDITED"} <= set(s["outcomes"])
    reasons_need_notes = [c for c in seed.build_plan() if c.reject_reason == "OTHER"]
    assert all(c.note for c in reasons_need_notes)


def test_accepted_ppe_findings_stay_out_of_tier_uplifted_areas():
    for c in seed.build_plan():
        if c.outcome in ("ACCEPT", "AUTO") and c.rule.startswith("PPE_"):
            assert seed.CAMERAS[c.camera]["area"] != "Process Area A", c.key


def test_refuses_without_the_explicit_opt_in(monkeypatch):
    monkeypatch.delenv("ALLOW_DEMO_SEED", raising=False)
    monkeypatch.setattr(sys, "argv", ["seed_vision_demo"])
    with pytest.raises(SystemExit) as e:
        seed.main()
    assert "ALLOW_DEMO_SEED=1" in str(e.value)


def test_refusal_helper():
    with pytest.raises(SystemExit, match="refused"):
        seed._refuse("attempted a write outside NW/SW")


def test_placeholder_keyframe_is_a_labelled_synthetic_jpeg():
    from PIL import Image

    data = seed.placeholder_jpeg(["Rule: PPE_HELMET_MISSING"], [0.2, 0.2, 0.4, 0.7])
    img = Image.open(io.BytesIO(data))
    assert img.format == "JPEG" and img.size == (1280, 720)
    assert seed.BLUR == "synthetic-placeholder"
