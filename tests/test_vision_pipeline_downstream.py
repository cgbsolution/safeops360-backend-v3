"""SafeOps Vision downstream pieces: scorecard indicators, heatmap shifts, ageing,
Daily Brief cards, patrol schedule maths, COCO export, FlowSpec, scheduler jobs (offline)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services.scorecard import payload, rollup
from app.services.vision import analytics, dataset, digest, patrol

T = datetime(2026, 11, 30, 4, 30, tzinfo=timezone.utc)  # 10:00 IST
SHIFTS = [{"code": "A", "startHour": 6, "endHour": 14}, {"code": "B", "startHour": 14, "endHour": 22},
          {"code": "C", "startHour": 22, "endHour": 6}, {"code": "G", "startHour": 9, "endHour": 17}]


# ── scorecard ────────────────────────────────────────────────────────────────
def test_camera_ppe_compliance_is_never_zero_for_missing_coverage():
    assert rollup.camera_ppe_compliance_pct(0, 0) is None
    assert rollup.camera_ppe_compliance_pct(5, None) is None
    assert rollup.camera_ppe_compliance_pct(0, 120) == 100.0
    assert rollup.camera_ppe_compliance_pct(6, 120) == 95.0           # 1 − 6/120
    assert rollup.camera_ppe_compliance_pct(500, 120) == 0.0          # floored, a real (bad) measurement


def test_site_without_vision_gets_null_indicators_but_no_banner_gaps():
    v, gaps, src = {}, [], {}
    rollup.apply_vision(v, gaps, src, {"hasVision": False})
    assert v["cameraPpeCompliancePct"] is None and v["visionReviewMedianHours"] is None   # "—", never 0
    assert gaps == []                                                    # no clutter on non-Vision sites
    assert src["visionInputs"] == {"ppeAccepted": 0, "coverageHours": 0.0, "reviewHours": []}


def test_apply_vision_records_cannot_be_computed_gaps_with_matching_labels():
    v, gaps, src = {}, [], {}
    rollup.apply_vision(v, gaps, src, {"hasVision": True, "coverageHours": 0.0, "ppeAccepted": 0, "reviewHours": []})
    assert v["cameraPpeCompliancePct"] is None and v["visionReviewMedianHours"] is None
    labels = {g.indicator: g.reason for g in gaps}
    assert labels["Camera-observed PPE compliance"].startswith("cannot be computed — no camera coverage hours")
    ind = {i.key: i for i in payload.INDICATORS}
    assert ind["cameraPpeCompliancePct"].label in labels                # renders inline against its tile
    assert ind["visionReviewMedianHours"].label in labels
    assert ind["visionReviewMedianHours"].unit == "hours" and ind["cameraPpeCompliancePct"].unit == "pct"


def test_apply_vision_with_data():
    v, gaps, src = {}, [], {}
    rollup.apply_vision(v, gaps, src, {"hasVision": True, "coverageHours": 200.0, "ppeAccepted": 4,
                                       "reviewHours": [1.0, 3.0, 2.0, 10.0]})
    assert v["cameraPpeCompliancePct"] == 98.0 and v["visionReviewMedianHours"] == 2.5 and gaps == []
    assert src["visionInputs"]["ppeAccepted"] == 4


def test_quarter_rederives_from_summed_inputs_not_averaged_rates():
    def row(ppe, hours, rev, pct):
        return SimpleNamespace(sources={"visionInputs": {"ppeAccepted": ppe, "coverageHours": hours, "reviewHours": rev}},
                               cameraPpeCompliancePct=pct, visionReviewMedianHours=None)
    agg: dict = {}
    payload._aggregate_vision([row(10, 100, [1.0], 90.0), row(0, 0, [], None), row(2, 300, [5.0, 9.0], 99.3)], agg)
    assert agg["cameraPpeCompliancePct"] == 97.0                    # 1 − 12/400, not mean(90, 99.3)
    assert agg["visionReviewMedianHours"] == 5.0                    # median of pooled [1, 5, 9]
    none: dict = {}
    payload._aggregate_vision([row(0, 0, [], None)], none)
    assert none["cameraPpeCompliancePct"] is None


def test_median_hours():
    assert rollup.median_hours([]) is None
    assert rollup.median_hours([4.0]) == 4.0
    assert rollup.median_hours([1, 2, 3, 4]) == 2.5


def test_exporters_format_the_hours_unit():
    from app.services.scorecard import export_pdf

    assert export_pdf._fmt(4.5, "hours") == "4.5 h"
    assert export_pdf._fmt(None, "hours") == "—"
    pptx = pytest.importorskip("pptx", reason="python-pptx not installed in this venv")
    assert pptx
    from app.services.scorecard import export_pptx

    assert export_pptx._fmt(4.5, "hours") == "4.5 h"


# ── heatmap / ageing ─────────────────────────────────────────────────────────
@pytest.mark.parametrize("hour,shift", [(6, "A"), (8, "A"), (9, "G"), (13, "G"), (14, "B"), (16, "B"), (17, "B"),
                                         (21, "B"), (22, "C"), (2, "C"), (5, "C")])
def test_shift_for_hour_most_recent_start_wins(hour, shift):
    assert analytics.shift_for_hour(hour, SHIFTS) == shift


def test_shift_gap_is_reported_not_misassigned():
    assert analytics.shift_for_hour(7, [{"code": "B", "startHour": 14, "endHour": 22}]) is None


def test_heatmap_counts_in_plant_local_time():
    times = [(T, True), (T + timedelta(minutes=10), False), (T + timedelta(hours=12), False)]  # 10:00, 10:10, 22:00 IST
    hm = analytics.heatmap_cells(times, SHIFTS, "Asia/Kolkata")
    cells = {(c["shift"], c["hour"]): c for c in hm["cells"]}
    assert cells[("G", 10)]["count"] == 2 and cells[("G", 10)]["accepted"] == 1
    assert cells[("C", 22)]["count"] == 1
    assert hm["total"] == 3 and hm["byShift"]["G"] == 2


@pytest.mark.parametrize("age,bucket", [(timedelta(minutes=10), "lt1h"), (timedelta(hours=1), "1to4h"),
                                         (timedelta(hours=3, minutes=59), "1to4h"), (timedelta(hours=4), "4to24h"),
                                         (timedelta(hours=30), "gt24h")])
def test_age_buckets(age, bucket):
    assert analytics.age_bucket(T - age, T) == bucket


def test_age_bounds_match_the_buckets():
    after, before = analytics.age_bounds("1to4h", T)
    assert after == T - timedelta(hours=4) and before == T - timedelta(hours=1)
    after, before = analytics.age_bounds("gt24h", T)
    assert after is None and before == T - timedelta(hours=24)
    with pytest.raises(ValueError):
        analytics.age_bounds("week", T)


def test_overview_hrefs_point_into_filtered_lists():
    assert analytics.href("/vision/review", plantId="p1", view="pending", age=None) == "/vision/review?plantId=p1&view=pending"
    assert analytics.plant_midnight(T, "Asia/Kolkata") == datetime(2026, 11, 29, 18, 30, tzinfo=timezone.utc)


# ── Daily Brief ──────────────────────────────────────────────────────────────
def test_digest_window_is_0600_to_0629_plant_local():
    six = datetime(2026, 11, 30, 0, 30, tzinfo=timezone.utc)   # 06:00 IST
    assert digest.in_window(six, "Asia/Kolkata")
    assert digest.in_window(six + timedelta(minutes=29), "Asia/Kolkata")
    assert not digest.in_window(six + timedelta(minutes=30), "Asia/Kolkata")
    assert not digest.in_window(six - timedelta(minutes=1), "Asia/Kolkata")


def test_digest_cards():
    s = digest.PlantStats("p1", "NW — North Works", accepted_by_severity={"HIGH": 2, "MEDIUM": 3}, pending=4,
                          oldest_pending_hours=30, cameras_offline=["Bay 4"], suspended=["PPE_HELMET_MISSING"])
    cards = digest.build_cards(s, "2026-11-30")
    assert [c.dedupe_key.rsplit(":", 1)[1] for c in cards] == ["accepted", "pending", "offline", "suspended"]
    assert all(c.dedupe_key.startswith("vision:digest:p1:2026-11-30:") for c in cards)
    assert cards[0].severity == "attention" and "2 high, 3 medium" in cards[0].body_text
    assert cards[1].severity == "attention"                    # oldest > 24 h
    assert digest.build_cards(digest.PlantStats("p1", "NW"), "2026-11-30") == []


# ── patrol schedule maths ────────────────────────────────────────────────────
def test_next_patrol_run_is_the_next_local_slot():
    nxt = patrol.next_run_at(["09:30", "15:00"], None, SHIFTS, "Asia/Kolkata", T)        # 10:00 IST now
    assert nxt == datetime(2026, 11, 30, 9, 30, tzinfo=timezone.utc)                     # 15:00 IST
    nxt = patrol.next_run_at(["09:30"], None, SHIFTS, "Asia/Kolkata", T)
    assert nxt == datetime(2026, 12, 1, 4, 0, tzinfo=timezone.utc)                       # tomorrow 09:30 IST
    nxt = patrol.next_run_at([], ["B"], SHIFTS, "Asia/Kolkata", T)                        # shift B start + 1 h
    assert nxt == datetime(2026, 11, 30, 9, 30, tzinfo=timezone.utc)
    assert patrol.next_run_at(["nope"], None, SHIFTS, "Asia/Kolkata", T) is None
    assert patrol.parse_hhmm("24:00") is None and patrol.parse_hhmm("7:05") == (7, 5)


# ── dataset export ───────────────────────────────────────────────────────────
def test_coco_bbox_and_dataset_shape():
    assert dataset.coco_bbox([0.1, 0.2, 0.5, 0.6], 1000, 500) == [100.0, 100.0, 400.0, 200.0]
    assert dataset.coco_bbox([0.5, 0.6, 0.1, 0.2], 1000, 500) == [100.0, 100.0, 400.0, 200.0]   # unordered corners
    assert dataset.coco_bbox(None, 1000, 500) is None and dataset.coco_bbox([0, 0, 0, 0], 10, 10) is None
    items = [
        {"evidenceId": "e1", "url": "https://x/1", "expiresAt": "t", "width": 1000, "height": 500, "capturedAt": "c",
         "ruleCode": "PPE_HELMET_MISSING", "decision": "ACCEPTED", "rejectReason": None, "candidateNumber": "VC-1",
         "bbox": [0.1, 0.2, 0.5, 0.6]},
        {"evidenceId": "e2", "url": "https://x/2", "expiresAt": "t", "width": 1000, "height": 500, "capturedAt": "c",
         "ruleCode": "PPE_HELMET_MISSING", "decision": "REJECTED", "rejectReason": "FALSE_DETECTION",
         "candidateNumber": "VC-2", "bbox": [0.1, 0.2, 0.5, 0.6]},
    ]
    coco = dataset.build_coco(items, rule_codes=["PPE_HELMET_MISSING", "ZONE_INTRUSION"], generated_at=T)
    assert len(coco["images"]) == 2 and len(coco["annotations"]) == 1      # negatives carry no box
    assert coco["images"][1]["vision"]["rejectReason"] == "FALSE_DETECTION"
    assert {c["name"] for c in coco["categories"]} == {"PPE_HELMET_MISSING", "ZONE_INTRUSION"}
    assert "trackId" not in str(coco) and "reviewer" not in str(coco)


# ── registrations ────────────────────────────────────────────────────────────
def test_flow_spec_and_permission_are_registered():
    from app.routers.flow_analytics import _FLOW_PERMISSION, _INSIGHT_MODULE
    from app.services.analytics.specs import SPECS

    spec = SPECS["vision"]
    assert spec.model.__tablename__ == "VisionCandidate" and spec.date_column == "firstSeenAt"
    assert set(spec.open_states) == {"PENDING_ENRICHMENT", "PENDING_REVIEW"}
    assert _FLOW_PERMISSION["vision"] == "VISION.READ" and "vision" in _INSIGHT_MODULE


def test_scheduler_jobs_are_registered_with_the_contract_intervals():
    from app.services.scheduler import JOBS

    assert JOBS["vision_pipeline_tick"].interval_seconds == 60
    assert JOBS["vision_patrol_tick"].interval_seconds == 300
    assert JOBS["vision_daily_rollup"].interval_seconds == 86400
    assert JOBS["vision_daily_digest"].interval_seconds == 900


def test_observation_list_has_a_source_filter_and_video_attachments():
    import inspect

    from app.routers import observations

    assert "source" in inspect.signature(observations.list_observations).parameters
    assert "VIDEO" in observations.VALID_OBS_CATEGORIES
    from app.schemas.observation import ObservationOut

    assert "sourceChannel" in ObservationOut.model_fields
