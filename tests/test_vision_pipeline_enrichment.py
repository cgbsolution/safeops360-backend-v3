"""SafeOps Vision enrichment: never constructed when air-gapped; output clamped; no model metadata (offline)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services.vision import enrichment
from app.services.vision import settings as vsettings
from tests._vision_pipeline_data import STOP_ROWS, TAXONOMY

T = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def airgapped(monkeypatch):
    """Air-gapped deployment; constructing the model client or reading storage fails the test."""
    from app.services import storage
    from app.services.ai import anthropic_client

    def boom(*a, **k):
        raise AssertionError("the model client must not be constructed on an air-gapped deployment")

    monkeypatch.setattr(vsettings, "is_airgapped", lambda: True)
    monkeypatch.setattr(anthropic_client, "_get_client", boom)
    monkeypatch.setattr(storage, "download_object", boom)


def test_client_is_not_even_constructed_when_airgapped(airgapped):
    assert enrichment.client() is None


async def test_analyze_sends_nothing_when_airgapped(airgapped):
    raw, meta = await enrichment.analyze(b"\xff\xd8 not really a jpeg", STOP_ROWS, {})
    assert raw is None and meta["error"] == "airgapped"


async def test_candidate_enrichment_status_is_disabled_when_airgapped(airgapped):
    cand = SimpleNamespace(id="c1", status="PENDING_ENRICHMENT", enrichmentStatus="PENDING", enrichmentJson=None,
                           plantId="p1", primaryEvidenceId="ev1", createdAt=T)
    status = await enrichment.enrich_candidate(object(), cand, now=T)
    assert status == "DISABLED" == cand.enrichmentStatus
    assert cand.status == "PENDING_REVIEW"                       # review never waits on enrichment
    assert "air-gapped" in cand.enrichmentJson["note"]


class _Q:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _Db:
    def __init__(self, rows):
        self.rows = rows

    async def execute(self, _stmt):
        return _Q(self.rows)

    async def flush(self):
        return None


async def test_the_queue_marks_everything_disabled_when_airgapped(airgapped):
    cands = [SimpleNamespace(id=f"c{i}", status="PENDING_ENRICHMENT", enrichmentStatus="PENDING", enrichmentJson=None,
                             plantId="p1", primaryEvidenceId=None, createdAt=T) for i in range(3)]
    out = await enrichment.process_queue(_Db(cands), T)
    assert out["disabled"] == 3
    assert {c.enrichmentStatus for c in cands} == {"DISABLED"}


def test_plant_settings_switch_enrichment_and_patrol_off_when_airgapped(monkeypatch):
    monkeypatch.setattr(vsettings, "is_airgapped", lambda: True)
    base = SimpleNamespace(enrichmentEnabled=True, patrolEnabled=True, retentionDaysAccepted=365,
                           retentionDaysRejected=30, retentionDaysRawEvents=180, spotCheckPct=10, mergeWindowSec=600,
                           escalationAckSec=180, timezone="Asia/Kolkata", clipDownloadAllowed=False)
    eff = vsettings.effective(base, SimpleNamespace(enabled=True, enrichmentEnabled=True, patrolEnabled=True,
                                                    retentionDaysAccepted=None, retentionDaysRejected=None,
                                                    serviceUserId=None, escalationRoles=None), "p1")
    assert eff.enrichment_enabled is False and eff.patrol_enabled is False


def test_patrol_explains_why_it_is_disabled():
    from app.services.vision import patrol

    eff = SimpleNamespace(enrichment_enabled=False, patrol_enabled=False)
    assert "air-gapped" in patrol.disabled_reason(eff, True)
    assert "enrichment" in patrol.disabled_reason(eff, False)
    assert patrol.disabled_reason(SimpleNamespace(enrichment_enabled=True, patrol_enabled=True), False) is None


# ── prompt and output ────────────────────────────────────────────────────────
def test_prompt_is_cctv_framed_with_no_hardcoded_plant_type():
    p = enrichment.CCTV_SYSTEM
    assert "CCTV" in p and "not by a person reporting" in p
    assert "stainless" not in p.lower() and "A worker has taken a photo" not in p
    assert "secondaryFindings" in p and "never try to identify a person" in p
    assert enrichment.PATROL_SYSTEM != p and "virtual safety walk" in enrichment.PATROL_SYSTEM


def test_prompt_text_carries_the_vocabulary_and_context_but_no_ids():
    ctx = enrichment.finding_context(
        SimpleNamespace(ruleCode="PPE_HELMET_MISSING", contextFlags=["SIMOPS_OVERLAP"],
                        contextJson={"ptw": {"livePermits": [{"id": "secret-id", "number": "PTW-1", "type": "HOT_WORK",
                                                              "status": "ACTIVE", "fireWatchAssigned": True}]}}),
        rule_name="Helmet missing", zone_type="PPE_REQUIRED", area_name="Bay 4")
    text = enrichment.prompt_text(STOP_ROWS, ctx)
    assert "PPE_NOT_WORN" in text and "PTW-1" in text and "Bay 4" in text
    assert "secret-id" not in text


def test_normalise_clamps_every_finding_onto_the_stop_taxonomy():
    raw = {
        "summary": "Two people near a press; oil on the floor.",
        "primary": {"title": "Helmet not worn", "description": "One person at the press has no helmet on (to confirm).",
                    "observationType": "UNSAFE_ACT", "categoryCode": "PPE", "subCategoryCode": "PPE_NOT_WORN",
                    "severity": "MEDIUM", "confidence": 0.8},
        "secondaryFindings": [
            {"title": "Oil spill", "description": "An oil spill covers part of the walkway beside the press.",
             "observationType": "UNSAFE_CONDITION", "categoryCode": "HOUSEKEEPING", "subCategoryCode": "MADE_UP_CODE",
             "severity": "EXTREME"},
            {"title": "Loose cable", "description": "A loose cable runs across the aisle.", "observationType": "SAFE_ACT",
             "categoryCode": "NOPE", "subCategoryCode": "NOPE"},
            *[{"title": f"x{i}", "description": "something else visible in the frame here"} for i in range(6)],
        ],
        "model": "should-never-leak",
    }
    out = enrichment.normalise(raw, STOP_ROWS)
    assert len(out["secondaryFindings"]) == enrichment.MAX_SECONDARY
    for f in [out["primary"], *out["secondaryFindings"]]:
        assert f["observationType"] in ("UNSAFE_ACT", "UNSAFE_CONDITION")
        assert (("ACT" if f["observationType"] == "UNSAFE_ACT" else "CONDITION"),
                f["categoryCode"], f["subCategoryCode"]) in TAXONOMY
        assert f["severity"] in ("LOW", "MEDIUM", "HIGH", "CRITICAL")
    assert out["secondaryFindings"][0]["categoryCode"] == "HOUSEKEEPING"
    blob = json.dumps(out)
    for leaked in ("should-never-leak", "latency", "tokens", "cost", "modelUsed"):
        assert leaked not in blob


def test_patrol_output_without_a_primary():
    out = enrichment.normalise({"primary": None, "secondaryFindings": []}, STOP_ROWS)
    assert out["primary"] is None and out["secondaryFindings"] == []


def test_enriched_draft_keeps_the_rules_classification():
    draft = {"description": "Template text that is long enough to pass the fifty character gate.",
             "categoryCode": "PPE", "subCategoryCode": "PPE_NOT_WORN", "observationType": "UNSAFE_ACT"}
    rich = {"primary": {"description": "A person at the press is not wearing a helmet while the press is running.",
                        "immediateAction": "Stop and put on a helmet."},
            "secondaryFindings": [{"title": "Oil spill"}]}
    out = enrichment.apply_to_draft(draft, rich)
    assert out["source"] == "ENRICHMENT" and out["templateDescription"] == draft["description"]
    assert (out["categoryCode"], out["subCategoryCode"]) == ("PPE", "PPE_NOT_WORN")
    assert out["secondaryFindings"] == [{"title": "Oil spill"}]
    short = enrichment.apply_to_draft(draft, {"primary": {"description": "too short"}, "secondaryFindings": []})
    assert short["description"] == draft["description"] and short.get("source") != "ENRICHMENT"


async def test_enrichment_waits_briefly_for_the_keyframe_then_falls_back(monkeypatch):
    monkeypatch.setattr(vsettings, "is_airgapped", lambda: False)

    async def eff(db, plant):
        return SimpleNamespace(enrichment_enabled=True, service_user_id=None)

    monkeypatch.setattr(vsettings, "for_plant", eff)
    fresh = SimpleNamespace(id="c", status="PENDING_ENRICHMENT", enrichmentStatus="PENDING", enrichmentJson=None,
                            plantId="p", primaryEvidenceId=None, createdAt=T)
    assert await enrichment.enrich_candidate(object(), fresh, now=T + timedelta(seconds=30)) == "PENDING"
    assert fresh.status == "PENDING_ENRICHMENT"
    assert await enrichment.enrich_candidate(object(), fresh, now=T + timedelta(minutes=5)) == "FAILED"
    assert fresh.status == "PENDING_REVIEW" and "template" in fresh.enrichmentJson["error"]
