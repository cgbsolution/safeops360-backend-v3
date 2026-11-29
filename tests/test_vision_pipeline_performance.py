"""SafeOps Vision precision definition, auto-promote gating and auto-suspend (offline)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services.vision import performance as perf
from app.services.vision.performance import ReviewLite as R

T = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


def accepts(n: int, at: datetime = T) -> list[R]:
    return [R("ACCEPT", decided_at=at)] * n


def rejects(n: int, reason: str = "FALSE_DETECTION", at: datetime = T) -> list[R]:
    return [R("REJECT", reason, decided_at=at)] * n


# ── precision ────────────────────────────────────────────────────────────────
def test_precision_counts_detection_errors_only():
    t = perf.tally(accepts(8) + [R("ACCEPT_EDITED")] + rejects(1, "FALSE_DETECTION") + rejects(1, "POOR_IMAGE")
                   + rejects(3, "AUTHORISED_ACTIVITY") + rejects(2, "DUPLICATE"))
    assert (t.accepted, t.rejected, t.excluded) == (9, 2, 5)
    assert t.reviewed == 11
    assert t.precision == round(9 / 11, 4)
    assert t.by_reason["AUTHORISED_ACTIVITY"] == 3


@pytest.mark.parametrize("reason", sorted(perf.PRECISION_REJECT_REASONS))
def test_every_detection_error_reason_counts_against_precision(reason):
    assert perf.tally(accepts(1) + rejects(1, reason)).precision == 0.5


@pytest.mark.parametrize("reason", sorted(perf.EXCLUDED_REJECT_REASONS))
def test_correct_detections_rejected_for_other_reasons_are_excluded(reason):
    t = perf.tally(accepts(3) + rejects(5, reason))
    assert t.precision == 1.0 and t.reviewed == 3


def test_spot_checks_count_as_accept_or_reject_and_auto_accepts_do_not_count():
    t = perf.tally(accepts(2) + [R("ACCEPT", is_system=True)] * 7 + [R("SPOT_CHECK_CONFIRM", decided_at=T)] * 3
                   + [R("SPOT_CHECK_OVERTURN", "WRONG_CLASS", decided_at=T)])
    assert t.auto_accepted == 7
    assert (t.accepted, t.rejected) == (5, 1)
    assert (t.spot_checked, t.spot_overturned) == (4, 1)
    assert t.spot_precision == 0.75


def test_system_suppression_merge_and_expiry_are_excluded():
    t = perf.tally([R("SYSTEM_SUPPRESS", "AUTHORISED_ACTIVITY", True), R("MERGE"), R("SYSTEM_EXPIRE")])
    assert t.reviewed == 0 and t.precision is None and t.suppressed == 1 and t.excluded == 3


def test_no_reviews_means_no_precision_not_zero():
    assert perf.precision(0, 0) is None
    assert perf.tally([]).precision is None


# ── auto-promote state ───────────────────────────────────────────────────────
def state(t: perf.Tally, *, eligible=True, enabled=True, current="OFF", min_reviews=50, threshold=0.9):
    return perf.next_state(rule_eligible=eligible, binding_enabled=enabled, current=current, t=t,
                           min_reviews=min_reviews, threshold=threshold)[0]


def test_on_needs_eligibility_flag_reviews_and_precision():
    good = perf.tally(accepts(46) + rejects(4))                    # 50 reviews, 0.92
    assert state(good) == "ON"
    assert state(good, enabled=False) == "ELIGIBLE"
    assert state(good, eligible=False) == "OFF"                    # PERSON_DOWN, SMOKE_FIRE, PATROL_VLM
    assert state(perf.tally(accepts(45) + rejects(4))) == "OFF"    # 49 reviews: one short
    assert state(perf.tally(accepts(44) + rejects(6))) == "OFF"    # 0.88 < 0.90


def test_threshold_is_inclusive():
    t = perf.tally(accepts(45) + rejects(5))                       # exactly 0.90
    assert t.precision == 0.9
    assert state(t) == "ON"


def test_auto_suspend_on_spot_check_precision_below_threshold_minus_five_points():
    base = accepts(60)
    bad_spots = [R("SPOT_CHECK_CONFIRM", decided_at=T)] * 8 + [R("SPOT_CHECK_OVERTURN", decided_at=T)] * 2  # 0.80 over 10
    s, reason = perf.next_state(rule_eligible=True, binding_enabled=True, current="ON", t=perf.tally(base + bad_spots),
                                min_reviews=50, threshold=0.9)
    assert s == "SUSPENDED" and "80%" in reason and "85%" in reason


def test_no_suspension_at_exactly_threshold_minus_five_or_with_too_few_spot_checks():
    ok = accepts(60) + [R("SPOT_CHECK_CONFIRM", decided_at=T)] * 17 + [R("SPOT_CHECK_OVERTURN", decided_at=T)] * 3  # 0.85
    assert state(perf.tally(ok), current="ON") == "ON"
    few = accepts(100) + [R("SPOT_CHECK_OVERTURN", decided_at=T)] * 9     # 9 checks, all overturned
    assert state(perf.tally(few), current="ON") == "ON"


def test_suspended_is_sticky_until_an_admin_resumes():
    perfect = perf.tally(accepts(100))
    assert state(perfect, current="SUSPENDED") == "SUSPENDED"


def test_resume_starts_a_fresh_spot_sample():
    resumed_at = T - timedelta(days=1)
    old_bad = [R("SPOT_CHECK_OVERTURN", decided_at=T - timedelta(days=5))] * 10
    new_good = [R("SPOT_CHECK_CONFIRM", decided_at=T)] * 3
    t = perf.tally(accepts(120) + old_bad + new_good, spot_since=resumed_at)  # old overturns still count in precision
    assert t.spot_checked == 3                                      # only checks after the state change
    assert state(t, current="OFF") == "ON"                          # recompute with resume=True passes current OFF


def test_close_out_gate_checks_every_condition():
    rule = SimpleNamespace(autoPromoteEligible=True)
    b = SimpleNamespace(autoPromoteEnabled=True, enabled=True, autoPromoteState="ON")
    assert perf.auto_promote_allowed(b, rule)
    for attr, val in [("autoPromoteEnabled", False), ("enabled", False), ("autoPromoteState", "ELIGIBLE"),
                      ("autoPromoteState", "SUSPENDED")]:
        assert not perf.auto_promote_allowed(SimpleNamespace(**{**vars(b), attr: val}), rule)
    assert not perf.auto_promote_allowed(b, SimpleNamespace(autoPromoteEligible=False))


def test_median_review_time():
    assert perf.median_ms([1000, 3000, 2000]) == 2000
    assert perf.median_ms([]) is None
