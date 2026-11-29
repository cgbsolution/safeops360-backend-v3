"""SafeOps Vision promotion: the ObservationCreate a candidate becomes passes the
existing create gates, and accept() goes through create_observation (mocked) — offline."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.models.observation_severity import OVERRIDE_SOURCES
from app.services import observation_deroster as deroster
from app.services import observation_severity as sev_svc
from app.services.bbs_quality import validate_quality
from app.services.vision import promotion, templates
from tests._vision_pipeline_data import CATALOGUE, MATRIX, TAXONOMY, axis, rule_row

T0 = datetime(2026, 11, 30, 4, 32, tzinfo=timezone.utc)


def draft_for(code: str, **over) -> dict:
    d = templates.draft(templates.DraftInputs(
        rule=templates.RuleInfo.of(rule_row(code)), camera_name="Cam 1", area_id="area-1", area_name="Bay 4",
        first_seen=T0, last_seen=T0 + timedelta(minutes=3), zone_name="Zone A", track_count=1, event_count=2,
        severity=CATALOGUE[code]["severity"], candidate_number="VC-2026-NW-0007",
    ))
    d.update(over)
    return d


def suggestion_for(d: dict) -> str | None:
    return MATRIX.get((axis(d["observationType"]), d["categoryCode"], d["subCategoryCode"]))


def assert_passes_create_gates(p: promotion.PromotionPlan, suggestion: str | None) -> None:
    payload = promotion.build_create_payload(p, plant_id="plant-1", at=T0)
    otype = payload.type.value
    assert validate_quality(otype, payload.description) is None                        # BBS ≥ 50 chars
    assert (axis(otype), payload.categoryCode, payload.subCategoryCode) in TAXONOMY      # STOP gate
    sev_svc.require_reason({"suggested": suggestion}, payload.severity, payload.severityOverrideReason)
    if deroster.worker_involved_required(payload.type, payload.severity):               # worker gate
        assert payload.workersInvolved
    assert payload.severityOverrideSource in OVERRIDE_SOURCES


WORKER_GATED = {"VEHICLE_PERSON_PROXIMITY", "PEDESTRIAN_OFF_WALKWAY", "HOT_WORK_NO_PERMIT", "GUARD_ZONE_ENTRY_NO_LOTO"}


@pytest.mark.parametrize("code", [c for c in CATALOGUE if CATALOGUE[c]["stop"][0] and c not in WORKER_GATED])
def test_template_draft_passes_every_create_gate(code):
    d = draft_for(code)
    s = suggestion_for(d)
    p = promotion.plan(draft=d, edits=None, suggestion=s, candidate_severity=d["severity"], context_raised=False,
                       context_reason=None, attribution_enabled=False)
    assert not p.blocked, p.blocked_reason
    assert p.severity == (s or d["severity"])          # severity = the matrix suggestion
    assert p.override_reason is None                   # agreeing with the matrix needs no reason
    assert_passes_create_gates(p, s)


@pytest.mark.parametrize("code", sorted(WORKER_GATED))
def test_high_unsafe_acts_need_a_named_worker_which_a_camera_never_supplies(code):
    d = draft_for(code)
    s = suggestion_for(d)
    p = promotion.plan(draft=d, edits=None, suggestion=s, candidate_severity=d["severity"], context_raised=False,
                       context_reason=None, attribution_enabled=False)
    # a camera never identifies people: the naming rule is waived, not blocked
    assert not p.blocked, p.blocked_reason
    assert p.worker_required and p.unidentified
    assert promotion.UNIDENTIFIED_NOTE in p.description


def test_named_worker_is_refused_while_person_attribution_is_off():
    d = draft_for("VEHICLE_PERSON_PROXIMITY")
    edits = {"workersInvolved": [{"partyType": "USER", "userId": "u-9"}]}
    p = promotion.plan(draft=d, edits=edits, suggestion="HIGH", candidate_severity="HIGH", context_raised=False,
                       context_reason=None, attribution_enabled=False)
    assert p.blocked_code == promotion.ATTRIBUTION_DISABLED


def test_named_worker_passes_when_attribution_is_on():
    d = draft_for("VEHICLE_PERSON_PROXIMITY")
    edits = {"workersInvolved": [{"partyType": "USER", "userId": "u-9"}]}
    p = promotion.plan(draft=d, edits=edits, suggestion="HIGH", candidate_severity="HIGH", context_raised=False,
                       context_reason=None, attribution_enabled=True)
    assert not p.blocked
    assert_passes_create_gates(p, "HIGH")


def test_reviewer_can_record_a_lower_severity_with_a_reason():
    d = draft_for("PEDESTRIAN_OFF_WALKWAY")
    edits = {"severity": "MEDIUM", "severityOverrideReason": "Walkway closed for works; pedestrian was escorted."}
    p = promotion.plan(draft=d, edits=edits, suggestion="HIGH", candidate_severity="LOW", context_raised=False,
                       context_reason=None, attribution_enabled=False)
    assert not p.blocked and p.severity == "MEDIUM" and p.severity_source == "REVIEWER"
    assert p.override_source == "OBSERVER_FORM"
    assert_passes_create_gates(p, "HIGH")


def test_reviewer_severity_change_without_reason_is_blocked():
    p = promotion.plan(draft=draft_for("ZONE_INTRUSION"), edits={"severity": "LOW"}, suggestion="MEDIUM",
                       candidate_severity="MEDIUM", context_raised=False, context_reason=None, attribution_enabled=False)
    assert p.blocked_code == promotion.REASON_REQUIRED


def test_context_raised_severity_is_kept_with_the_context_reason():
    d = draft_for("EXIT_BLOCKED")
    reason = "Vision context: no live hot-work permit covered the area when hot work was seen."
    p = promotion.plan(draft=d, edits=None, suggestion="MEDIUM", candidate_severity="HIGH", context_raised=True,
                       context_reason=reason, attribution_enabled=False)
    assert p.severity == "HIGH" and p.severity_source == "CONTEXT"
    assert p.override_source == promotion.OVERRIDE_SOURCE_VISION_CONTEXT == "VISION_CONTEXT"
    assert p.override_reason == reason
    assert_passes_create_gates(p, "MEDIUM")
    assert "VISION_CONTEXT" in OVERRIDE_SOURCES  # survives ObservationCreate's source validator
    assert promotion.build_create_payload(p, plant_id="x", at=T0).severityOverrideSource == "VISION_CONTEXT"


def test_matrix_above_the_context_severity_wins_without_an_override():
    d = draft_for("HOT_WORK_NO_PERMIT")
    p = promotion.plan(draft=d, edits={"workersInvolved": [{"partyType": "USER", "userId": "u"}]}, suggestion="CRITICAL",
                       candidate_severity="HIGH", context_raised=True, context_reason="Vision context: no permit.",
                       attribution_enabled=True)
    assert p.severity == "CRITICAL" and p.override_reason is None


def test_short_edited_description_is_blocked_before_the_create_path():
    p = promotion.plan(draft=draft_for("ZONE_INTRUSION", title=""), edits={"description": "Too short"},
                       suggestion="MEDIUM", candidate_severity="MEDIUM", context_raised=False, context_reason=None,
                       attribution_enabled=False)
    assert p.blocked_code == promotion.DESCRIPTION_TOO_SHORT


def test_title_is_folded_into_the_description():
    assert promotion.compose_description("Helmet not worn", "Seen at bay 4.") == "Helmet not worn. Seen at bay 4."
    assert promotion.compose_description("Bay 4", "Bay 4 helmet zone breach") == "Bay 4 helmet zone breach"


# ── accept() through the (mocked) existing create path ───────────────────────
class _Nested:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class FakeSession:
    def __init__(self, objects: dict):
        self.objects = objects
        self.added: list = []

    async def get(self, model, key, **_kw):
        return self.objects.get((model.__name__, key))

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        return None

    def begin_nested(self):
        return _Nested()


def _candidate(code="ZONE_INTRUSION", **over):
    d = draft_for(code)
    base = dict(id="cand-1", number="VC-2026-NW-0007", plantId="plant-1", areaId="area-1", cameraId="cam-1",
                ruleCode=code, status="PENDING_REVIEW", severity=d["severity"], suppressedByContext=False,
                contextJson={"severity": {"raised": False}}, draftObservationJson=d, enrichmentJson=None,
                firstSeenAt=T0, primaryEvidenceId="ev-key", observationId=None, splitObservationIds=[],
                nearMissId=None, reviewedAt=None, reviewedById=None, spotCheck=False)
    base.update(over)
    return SimpleNamespace(**base)


def _evidence():
    return [
        SimpleNamespace(id="ev-key", kind="KEYFRAME", mimeType="image/jpeg", storagePath="evidence/vision/p/c/k.jpg",
                        bytes=1200, blurModelVersion="yunet-2023mar", capturedAt=T0),
        SimpleNamespace(id="ev-clip", kind="CLIP", mimeType="video/mp4", storagePath="evidence/vision/p/c/c.mp4",
                        bytes=90000, blurModelVersion="yunet-2023mar", capturedAt=T0),
    ]


WAIVED: list = []  # UNIDENTIFIED_CAMERA_FINDING as seen inside each fake create call


@pytest.fixture
def wired(monkeypatch):
    """create_observation mocked; DB-touching helpers stubbed."""
    from app.routers import observations as obs_router
    from app.services import audit_log
    from app.services.vision import retention
    from app.services.vision import settings as vsettings

    calls: list = []
    WAIVED.clear()
    objects: dict = {("VisionRuleDef", "ZONE_INTRUSION"): rule_row("ZONE_INTRUSION"),
                     ("VisionRuleDef", "EXIT_BLOCKED"): rule_row("EXIT_BLOCKED")}
    db = FakeSession(objects)

    async def fake_create(payload, user, session):
        n = len(calls) + 1
        calls.append((payload, user))
        WAIVED.append(obs_router.UNIDENTIFIED_CAMERA_FINDING.get())
        obs = SimpleNamespace(id=f"obs-{n}", number=f"SO-2026-NW-{n:04d}", sourceChannel=None, visionCandidateId=None)
        objects[("Observation", obs.id)] = obs
        return obs

    async def fake_suggest(db, **kw):
        return MATRIX.get((axis(kw["obs_type"]), kw["cat"], kw["sub"]))

    async def fake_load(db):
        return SimpleNamespace(personAttributionEnabled=False)

    async def no_op(*a, **k):
        return 0

    async def ev(db, cand):
        return _evidence()

    monkeypatch.setattr(obs_router, "create_observation", fake_create)
    monkeypatch.setattr(promotion, "_suggest", fake_suggest)
    monkeypatch.setattr(promotion, "_evidence", ev)
    monkeypatch.setattr(vsettings, "load", fake_load)
    monkeypatch.setattr(retention, "assign_for_candidate", no_op)
    monkeypatch.setattr(audit_log, "record_event", no_op)
    return db, objects, calls


async def test_accept_goes_through_create_observation_and_stamps_provenance(wired):
    db, objects, calls = wired
    cand = _candidate()
    reviewer = SimpleNamespace(id="reviewer-1")
    out = await promotion.accept(db, cand, actor=reviewer, decision="ACCEPT", now=T0)

    assert len(calls) == 1
    payload, user = calls[0]
    assert user is reviewer                                   # actor = the reviewer
    assert payload.plantId == "plant-1" and payload.areaId == "area-1"
    assert payload.type.value == "UNSAFE_ACT"
    assert (payload.categoryCode, payload.subCategoryCode) == ("PROCEDURES", "PR_NOT_FOLLOWED")
    assert payload.severity.value == "MEDIUM" and payload.severityOverrideReason is None
    assert len(payload.description) >= 50
    obs = objects[("Observation", "obs-1")]
    assert obs.sourceChannel == "CCTV_AI" and obs.visionCandidateId == "cand-1"
    assert cand.status == "ACCEPTED" and cand.observationId == "obs-1"
    assert cand.reviewedById == "reviewer-1" and cand.reviewedAt == T0
    atts = [a for a in db.added if type(a).__name__ == "ObservationAttachment"]
    assert [(a.category, a.storagePath) for a in atts] == [
        ("INITIAL_PHOTO", "evidence/vision/p/c/k.jpg"), ("VIDEO", "evidence/vision/p/c/c.mp4")]
    assert all(a.uploadedById == "reviewer-1" and a.exifData["source"] == "vision" for a in atts)
    assert out["observationNumber"] == "SO-2026-NW-0001"


async def test_split_secondary_findings_become_extra_observations(wired):
    db, objects, calls = wired
    finding = {"title": "Pallets stacked against exit door",
               "description": "Two wrapped pallets are stacked against the fire exit door, blocking it.",
               "observationType": "UNSAFE_CONDITION", "categoryCode": "HOUSEKEEPING", "subCategoryCode": "HK_BLOCKED_EGRESS"}
    cand = _candidate(enrichmentJson={"secondaryFindings": [finding]})
    out = await promotion.accept(db, cand, actor=SimpleNamespace(id="r"), decision="ACCEPT", split_findings=[0], now=T0)
    assert len(calls) == 2
    split_payload = calls[1][0]
    assert split_payload.subCategoryCode == "HK_BLOCKED_EGRESS" and len(split_payload.description) >= 50
    assert cand.splitObservationIds == ["obs-2"] == out["splitObservationIds"]
    assert objects[("Observation", "obs-2")].sourceChannel == "CCTV_AI"


async def test_bad_split_index_is_rejected_before_anything_is_created(wired):
    db, _objects, calls = wired
    with pytest.raises(promotion.PromotionError) as e:
        await promotion.accept(db, _candidate(), actor=SimpleNamespace(id="r"), split_findings=[3], now=T0)
    assert e.value.status_code == 400 and not calls


async def test_worker_gated_finding_is_promoted_as_unidentified(wired):
    db, objects, calls = wired
    from app.routers import observations as obs_router
    objects[("VisionRuleDef", "VEHICLE_PERSON_PROXIMITY")] = rule_row("VEHICLE_PERSON_PROXIMITY")
    await promotion.accept(db, _candidate("VEHICLE_PERSON_PROXIMITY"), actor=SimpleNamespace(id="r"), now=T0)
    assert len(calls) == 1
    payload = calls[0][0]
    assert not payload.workersInvolved and promotion.UNIDENTIFIED_NOTE in payload.description
    assert WAIVED[-1] is True                                   # waived only inside Vision's call…
    assert obs_router.UNIDENTIFIED_CAMERA_FINDING.get() is False  # …and reset afterwards


async def test_unidentified_waiver_is_off_for_normal_creates():
    from app.routers import observations as obs_router
    assert obs_router.UNIDENTIFIED_CAMERA_FINDING.get() is False


async def test_auto_accept_uses_the_service_user_and_samples_spot_checks(wired):
    db, objects, calls = wired
    objects[("User", "svc-1")] = SimpleNamespace(id="svc-1")
    cand = _candidate("EXIT_BLOCKED")
    eff = SimpleNamespace(service_user_id="svc-1", spot_check_pct=100)
    res = await promotion.auto_accept(db, cand, rule=rule_row("EXIT_BLOCKED"), binding=SimpleNamespace(id="b1"),
                                      eff=eff, now=T0)
    assert res["ok"] and calls[0][1].id == "svc-1"
    assert cand.status == "AUTO_ACCEPTED" and cand.reviewedById is None and cand.spotCheck is True
    reviews = [a for a in db.added if type(a).__name__ == "VisionReview"]
    assert len(reviews) == 1 and reviews[0].isSystem and reviews[0].reviewerId is None


async def test_auto_accept_without_service_user_leaves_the_candidate_pending(wired):
    db, _objects, calls = wired
    cand = _candidate("EXIT_BLOCKED")
    res = await promotion.auto_accept(db, cand, rule=rule_row("EXIT_BLOCKED"), binding=SimpleNamespace(id="b1"),
                                      eff=SimpleNamespace(service_user_id=None, spot_check_pct=10), now=T0)
    assert not res["ok"] and cand.status == "PENDING_REVIEW" and not calls


async def test_auto_accept_never_names_a_worker(wired):
    db, objects, calls = wired
    objects[("User", "svc-1")] = SimpleNamespace(id="svc-1")
    objects[("VisionRuleDef", "VEHICLE_PERSON_PROXIMITY")] = rule_row("VEHICLE_PERSON_PROXIMITY")
    cand = _candidate("VEHICLE_PERSON_PROXIMITY")
    res = await promotion.auto_accept(db, cand, rule=rule_row("VEHICLE_PERSON_PROXIMITY"), binding=SimpleNamespace(id="b"),
                                      eff=SimpleNamespace(service_user_id="svc-1", spot_check_pct=10), now=T0)
    assert res["ok"] and cand.status == "AUTO_ACCEPTED"
    payload = calls[0][0]
    assert not payload.workersInvolved and promotion.UNIDENTIFIED_NOTE in payload.description
