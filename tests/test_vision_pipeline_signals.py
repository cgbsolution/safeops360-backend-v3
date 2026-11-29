"""Signal Engine XVIS-001…006: compute() on synthetic rows (offline)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from app.routers.signals import _MODULE_READ
from app.services.signal_engine.domain import LabelBook
from app.services.signal_engine.registry import RULES_BY_CODE
from app.services.signal_engine.rules.vision import (
    Xvis001PpeTrend,
    Xvis002RepeatZone,
    Xvis003PermitGap,
    Xvis004Simops,
    Xvis005TrainingLink,
    Xvis006CameraBlind,
)

NOW = datetime(2026, 11, 30, 12, 0)  # naive UTC, as RuleContext.now
AW = NOW.replace(tzinfo=timezone.utc)
LB = LabelBook(sites={"nw": "NW — North Works"}, site_codes={"nw": "NW"}, areas={"a1": "Bay 4", "a2": "Yard"})


def cand(i: int, *, days_ago: float = 1, rule: str = "PPE_HELMET_MISSING", area: str = "a1", status: str = "ACCEPTED",
         flags=(), zone: str | None = "z1", capa: str | None = None, ctx=None) -> dict:
    return {"id": f"c{i}", "number": f"VC-2026-NW-{i:04d}", "plantId": "nw", "areaId": area, "zoneId": zone,
            "ruleCode": rule, "status": status, "firstSeenAt": AW - timedelta(days=days_ago),
            "contextFlags": list(flags), "observationId": f"o{i}", "obsNumber": f"SO-{i}", "capaId": capa,
            "contextJson": ctx or {}}


def test_all_six_rules_are_registered_and_visible_to_vision_readers():
    for code in ("XVIS-001", "XVIS-002", "XVIS-003", "XVIS-004", "XVIS-005", "XVIS-006"):
        r = RULES_BY_CODE[code]
        assert "VISION" in r.source_modules
    assert _MODULE_READ["VISION"] == "VISION.READ"


# ── XVIS-001 ─────────────────────────────────────────────────────────────────
def coverage(area: str, hours_cur: float, hours_prior: float) -> list[dict]:
    return [{"areaId": area, "day": (AW - timedelta(days=3)).date(), "onlineSeconds": int(hours_cur * 3600)},
            {"areaId": area, "day": (AW - timedelta(days=20)).date(), "onlineSeconds": int(hours_prior * 3600)}]


def test_ppe_trend_fires_on_a_rising_rate_per_camera_hour():
    r = Xvis001PpeTrend()
    data = {"candidates": [cand(i, days_ago=2) for i in range(8)] + [cand(100 + i, days_ago=20) for i in range(2)],
            "coverage": coverage("a1", 100, 100)}
    [sig] = r.compute(data, r.default_thresholds, NOW, LB)
    assert sig.signalKey == "PPE_TREND::a1" and sig.facts["current"] == 8 and sig.facts["prior"] == 2
    assert sig.facts["perHour"] and sig.facts["rateCurrent"] == 8.0
    assert "per 100 camera-hours" in r.render_narrative(sig)
    assert all(e.sourceModule == "VISION" for e in sig.evidence)


def test_ppe_trend_normalises_by_coverage():
    r = Xvis001PpeTrend()
    # 8 vs 2 findings, but coverage went up fourfold: the RATE is flat → no signal
    data = {"candidates": [cand(i, days_ago=2) for i in range(8)] + [cand(100 + i, days_ago=20) for i in range(2)],
            "coverage": coverage("a1", 400, 100)}
    assert r.compute(data, r.default_thresholds, NOW, LB) == []


def test_ppe_trend_small_numbers_are_not_a_trend():
    r = Xvis001PpeTrend()
    data = {"candidates": [cand(i, days_ago=2) for i in range(4)], "coverage": []}
    assert r.compute(data, r.default_thresholds, NOW, LB) == []


def test_ppe_trend_without_coverage_falls_back_to_counts_and_says_so():
    r = Xvis001PpeTrend()
    data = {"candidates": [cand(i, days_ago=2) for i in range(6)], "coverage": []}
    [sig] = r.compute(data, r.default_thresholds, NOW, LB)
    assert not sig.facts["perHour"] and "raw count" in r.render_narrative(sig)


# ── XVIS-002 ─────────────────────────────────────────────────────────────────
def test_repeat_zone_needs_three_accepted_and_no_capa():
    r = Xvis002RepeatZone()
    data = {"candidates": [cand(i, rule="ZONE_INTRUSION") for i in range(3)], "zones": {"z1": "Press guard"}}
    [sig] = r.compute(data, r.default_thresholds, NOW, LB)
    assert sig.signalKey == "REPEAT_ZONE::z1" and "Press guard" in r.render_narrative(sig)
    assert {e.sourceModule for e in sig.evidence} == {"VISION", "OBSERVATION"}
    with_capa = {"candidates": [cand(0, capa="capa-1"), cand(1), cand(2)], "zones": {}}
    assert r.compute(with_capa, r.default_thresholds, NOW, LB) == []
    two = {"candidates": [cand(0), cand(1)], "zones": {}}
    assert r.compute(two, r.default_thresholds, NOW, LB) == []


# ── XVIS-003 ─────────────────────────────────────────────────────────────────
def test_permit_gap_groups_by_area_and_rule():
    r = Xvis003PermitGap()
    data = {"candidates": [
        cand(1, rule="HOT_WORK_NO_PERMIT", flags=["NO_ACTIVE_PERMIT"]),
        cand(2, rule="HOT_WORK_NO_PERMIT", flags=["NO_ACTIVE_PERMIT"], status="PENDING_REVIEW"),
        cand(3, rule="GUARD_ZONE_ENTRY_NO_LOTO", flags=["NO_ACTIVE_ISOLATION"], area="a2"),
        cand(4, rule="HOT_WORK_NO_PERMIT", flags=["PERMIT_VALID_FIREWATCH_UNCONFIRMED"]),  # not a gap
    ]}
    sigs = {s.signalKey: s for s in r.compute(data, r.default_thresholds, NOW, LB)}
    assert set(sigs) == {"PERMIT_GAP::a1::HOT_WORK_NO_PERMIT", "PERMIT_GAP::a2::GUARD_ZONE_ENTRY_NO_LOTO"}
    hot = sigs["PERMIT_GAP::a1::HOT_WORK_NO_PERMIT"]
    assert hot.facts["count"] == 2 and hot.facts["accepted"] == 1 and hot.severity == "HIGH"
    assert "hot-work permit" in r.render_narrative(hot)
    assert "LOTO" in r.render_narrative(sigs["PERMIT_GAP::a2::GUARD_ZONE_ENTRY_NO_LOTO"])


# ── XVIS-004 ─────────────────────────────────────────────────────────────────
def test_simops_lists_the_overlapping_permits_as_evidence():
    r = Xvis004Simops()
    ctx = {"ptw": {"livePermits": [{"id": "p1", "number": "PTW-NW-1"}, {"id": "p2", "number": "PTW-NW-2"}]}}
    data = {"candidates": [cand(1, flags=["SIMOPS_OVERLAP"], ctx=ctx), cand(2, flags=[])]}
    [sig] = r.compute(data, r.default_thresholds, NOW, LB)
    assert sig.signalKey == "SIMOPS::a1" and sig.facts["count"] == 1
    assert {e.sourceRecordRef for e in sig.evidence if e.sourceModule == "PTW"} == {"PTW-NW-1", "PTW-NW-2"}
    assert "PTW-NW-1" in r.render_narrative(sig)


# ── XVIS-005 ─────────────────────────────────────────────────────────────────
def test_training_link_needs_ppe_lapses_and_overdue_ppe_training_at_the_plant():
    r = Xvis005TrainingLink()
    ppe = [cand(i) for i in range(5)]
    overdue = [{"id": "ta1", "plantId": "nw", "ref": "TA-1", "competency": "PPE use and care"}]
    [sig] = r.compute({"candidates": ppe, "overdue": overdue}, r.default_thresholds, NOW, LB)
    assert sig.signalKey == "TRAINING_LINK::a1" and sig.facts["overdue"] == 1
    assert any(e.sourceModule == "TRAINING" for e in sig.evidence)
    assert r.compute({"candidates": ppe, "overdue": []}, r.default_thresholds, NOW, LB) == []
    assert r.compute({"candidates": ppe[:4], "overdue": overdue}, r.default_thresholds, NOW, LB) == []
    other_plant = [{**overdue[0], "plantId": "sw"}]
    assert r.compute({"candidates": ppe, "overdue": other_plant}, r.default_thresholds, NOW, LB) == []


# ── XVIS-006 ─────────────────────────────────────────────────────────────────
def test_camera_blind_over_24h_where_permits_run():
    r = Xvis006CameraBlind()
    cams = [
        {"id": "k1", "name": "Bay 4 North", "plantId": "nw", "areaId": "a1", "status": "OFFLINE",
         "lastFrameAt": AW - timedelta(hours=30), "createdAt": AW - timedelta(days=90)},
        {"id": "k2", "name": "Yard", "plantId": "nw", "areaId": "a2", "status": "OFFLINE",
         "lastFrameAt": AW - timedelta(hours=30), "createdAt": AW - timedelta(days=90)},       # no permits there
        {"id": "k3", "name": "Bay 4 South", "plantId": "nw", "areaId": "a1", "status": "OFFLINE",
         "lastFrameAt": AW - timedelta(hours=3), "createdAt": AW - timedelta(days=90)},        # only 3 h
    ]
    permits = [{"id": "p1", "number": "PTW-NW-7", "areaId": "a1", "status": "ACTIVE"}]
    [sig] = r.compute({"cameras": cams, "permits": permits}, r.default_thresholds, NOW, LB)
    assert sig.signalKey == "CAMERA_BLIND::k1" and sig.severity == "HIGH" and sig.facts["hours"] == 30
    assert "PTW-NW-7" in r.render_narrative(sig)


def test_rule_thresholds_and_windows_are_declared():
    for r in (Xvis001PpeTrend(), Xvis002RepeatZone(), Xvis003PermitGap(), Xvis004Simops(), Xvis005TrainingLink(),
              Xvis006CameraBlind()):
        assert r.code.startswith("XVIS-") and r.name and r.description and r.window_days > 0
        assert r.default_thresholds
    assert isinstance(date.today(), date)
