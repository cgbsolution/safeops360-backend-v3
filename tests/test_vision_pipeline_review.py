"""SafeOps Vision review decisions: validation, the append-only record, merge rules (offline)."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.services.vision import review
from app.services.vision.review import ReviewError

T = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


def check(**kw):
    base = dict(status="PENDING_REVIEW", spot_check=False, spot_result=None, decision="ACCEPT", reject_reason=None,
                note=None)
    base.update(kw)
    review.validate_decision(**base)


@pytest.mark.parametrize("status", ["PENDING_ENRICHMENT", "PENDING_REVIEW"])
def test_both_pending_states_are_reviewable(status):
    check(status=status, decision="ACCEPT")
    check(status=status, decision="REJECT", reject_reason="FALSE_DETECTION")


@pytest.mark.parametrize("status", ["ACCEPTED", "AUTO_ACCEPTED", "REJECTED", "MERGED", "EXPIRED"])
def test_decided_findings_cannot_be_reviewed_again(status):
    with pytest.raises(ReviewError) as e:
        check(status=status, decision="REJECT", reject_reason="OTHER", note="x")
    assert e.value.status_code == 409


def test_reject_needs_a_valid_reason_and_other_needs_a_note():
    with pytest.raises(ReviewError) as e:
        check(decision="REJECT")
    assert e.value.status_code == 400
    with pytest.raises(ReviewError):
        check(decision="REJECT", reject_reason="BECAUSE")
    with pytest.raises(ReviewError) as e:
        check(decision="REJECT", reject_reason="OTHER", note="  ")
    assert "Other" in e.value.detail
    check(decision="REJECT", reject_reason="OTHER", note="Reflection in a window")


def test_spot_check_decisions_only_on_sampled_auto_accepted_findings():
    check(status="AUTO_ACCEPTED", spot_check=True, decision="SPOT_CHECK_CONFIRM")
    check(status="AUTO_ACCEPTED", spot_check=True, decision="SPOT_CHECK_OVERTURN", reject_reason="WRONG_CLASS")
    with pytest.raises(ReviewError):
        check(status="AUTO_ACCEPTED", spot_check=False, decision="SPOT_CHECK_CONFIRM")
    with pytest.raises(ReviewError):
        check(status="PENDING_REVIEW", spot_check=True, decision="SPOT_CHECK_CONFIRM")
    with pytest.raises(ReviewError):
        check(status="AUTO_ACCEPTED", spot_check=True, spot_result="CONFIRMED", decision="SPOT_CHECK_OVERTURN")
    with pytest.raises(ReviewError) as e:  # a sampled auto-accept is not re-accepted, it is spot-checked
        check(status="AUTO_ACCEPTED", spot_check=True, decision="ACCEPT")
    assert "SPOT_CHECK" in e.value.detail


def test_unknown_decisions_are_refused():
    with pytest.raises(ReviewError):
        check(decision="MERGE")          # merge has its own endpoint
    with pytest.raises(ReviewError):
        check(decision="SYSTEM_SUPPRESS")


def cand(cid="a", **kw):
    base = dict(id=cid, number=f"VC-{cid}", cameraId="cam", ruleCode="ZONE_INTRUSION", status="PENDING_REVIEW",
                plantId="p", spotCheck=False, spotCheckResult=None, escalationState="NONE", observationId=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_merge_needs_the_same_camera_and_rule_and_a_live_target():
    review.validate_merge(cand("a"), cand("b"))
    review.validate_merge(cand("a"), cand("b", status="ACCEPTED"))       # into an already-accepted finding
    for into in (cand("a"), cand("b", cameraId="other"), cand("b", ruleCode="PPE_VEST_MISSING"),
                 cand("b", status="MERGED")):
        with pytest.raises(ReviewError):
            review.validate_merge(cand("a"), into)
    with pytest.raises(ReviewError):
        review.validate_merge(cand("a", status="REJECTED"), cand("b"))


# ── decide(): the record of the decision ─────────────────────────────────────
class _Db:
    def __init__(self):
        self.added = []

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        return None


@pytest.fixture
def quiet(monkeypatch):
    from app.services import audit_log
    from app.services.vision import escalation, performance, retention

    audited = []

    async def rec(db, **kw):
        audited.append(kw)

    async def noop(*a, **k):
        return []

    async def ack(db, c, *, user_id, now=None):
        c.escalationState = "ACKNOWLEDGED"
        return c.escalationState

    monkeypatch.setattr(audit_log, "record_event", rec)
    monkeypatch.setattr(retention, "assign_for_candidate", noop)
    monkeypatch.setattr(performance, "recompute_binding_state", noop)
    monkeypatch.setattr(escalation, "acknowledge", ack)

    class _N:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(_Db, "begin_nested", lambda self: _N(), raising=False)
    return audited


async def test_reject_writes_review_audit_and_reviewer(quiet):
    db, c = _Db(), cand(escalationState="NOTIFIED")
    out = await review.decide(db, c, user=SimpleNamespace(id="r1"),
                              body={"decision": "REJECT", "rejectReason": "POOR_IMAGE", "timeToDecisionMs": 4200}, now=T)
    assert out["status"] == "REJECTED" == c.status
    assert (c.reviewedAt, c.reviewedById) == (T, "r1")
    [rv] = [a for a in db.added if type(a).__name__ == "VisionReview"]
    assert (rv.decision, rv.rejectReason, rv.reviewerId, rv.isSystem, rv.timeToDecisionMs) == \
        ("REJECT", "POOR_IMAGE", "r1", False, 4200)
    assert quiet and quiet[0]["entity_type"] == "VisionCandidate" and quiet[0]["after"]["status"] == "REJECTED"
    assert c.escalationState == "ACKNOWLEDGED"           # reviewing stops the escalation ladder


async def test_spot_check_overturn_keeps_the_observation_and_records_the_result(quiet):
    db, c = _Db(), cand(status="AUTO_ACCEPTED", spotCheck=True, observationId="obs-1")
    await review.decide(db, c, user=SimpleNamespace(id="r1"),
                        body={"decision": "SPOT_CHECK_OVERTURN", "rejectReason": "FALSE_DETECTION"}, now=T)
    assert c.status == "AUTO_ACCEPTED" and c.spotCheckResult == "OVERTURNED"
    [rv] = [a for a in db.added if type(a).__name__ == "VisionReview"]
    assert rv.observationId == "obs-1" and rv.rejectReason == "FALSE_DETECTION"


async def test_bulk_reject_skips_decided_findings_and_never_accepts(quiet):
    db = _Db()
    out = await review.bulk_reject(db, [cand("a"), cand("b", status="ACCEPTED"), cand("c")],
                                   user=SimpleNamespace(id="r1"), reject_reason="DUPLICATE", now=T)
    assert out["rejected"] == ["a", "c"]
    assert [s["id"] for s in out["skipped"]] == ["b"]
    assert all(a.decision == "REJECT" for a in db.added if type(a).__name__ == "VisionReview")


async def test_bulk_reject_with_other_and_no_note_fails_whole():
    with pytest.raises(ReviewError):
        await review.bulk_reject(_Db(), [cand("a")], user=SimpleNamespace(id="r1"), reject_reason="OTHER", now=T)
