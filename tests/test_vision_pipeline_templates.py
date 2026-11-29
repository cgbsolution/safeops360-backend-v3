"""SafeOps Vision template drafts: one per rule, ≥ 50 chars, STOP codes from the catalogue (offline)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.services.bbs_quality import validate_quality
from app.services.vision import templates
from tests._vision_pipeline_data import CATALOGUE, TAXONOMY, axis, ddl_catalogue, rule_row

T0 = datetime(2026, 11, 30, 4, 32, tzinfo=timezone.utc)  # 10:02 IST


def inputs(code: str, **over) -> templates.DraftInputs:
    base = dict(
        rule=templates.RuleInfo.of(rule_row(code)), camera_name="Bay 4 North", area_id="a1",
        area_name="Process Area A", first_seen=T0, last_seen=T0 + timedelta(minutes=7), tz_name="Asia/Kolkata",
        zone_name="Bay 4 helmet zone", zone_type="PPE_REQUIRED", track_count=3, event_count=4,
        severity=CATALOGUE[code]["severity"], candidate_number="VC-2026-NW-0001",
    )
    base.update(over)
    return templates.DraftInputs(**base)


@pytest.mark.parametrize("code", sorted(CATALOGUE))
def test_every_rule_drafts_a_valid_at_risk_observation(code):
    d = templates.draft(inputs(code))
    assert len(d["description"]) >= templates.MIN_DESCRIPTION
    assert validate_quality(d["observationType"], d["description"]) is None  # the BBS gate itself
    assert d["observationType"] in ("UNSAFE_ACT", "UNSAFE_CONDITION")
    assert (axis(d["observationType"]), d["categoryCode"], d["subCategoryCode"]) in TAXONOMY
    assert d["title"] and len(d["title"]) <= 120
    assert d["immediateAction"]
    assert d["source"] == "TEMPLATE" and d["ruleCode"] == code


@pytest.mark.parametrize("code", [c for c, v in CATALOGUE.items() if v["stop"][0]])
def test_stop_pair_is_the_catalogue_mapping(code):
    d = templates.draft(inputs(code))
    assert (d["observationType"], d["categoryCode"], d["subCategoryCode"]) == CATALOGUE[code]["stop"]
    assert d["stopDefaulted"] is False


def test_catalogue_fixture_matches_the_ddl_schema_of_record():
    ddl = ddl_catalogue()
    if ddl is None:
        pytest.skip("safeops_360/prisma/apply-vision-ddl.ts not checked out next to the backend")
    assert set(ddl) == set(CATALOGUE)
    for code, row in ddl.items():
        assert row["stop"] == CATALOGUE[code]["stop"], code
        assert row["severity"] == CATALOGUE[code]["severity"], code
        assert row["auto"] == CATALOGUE[code]["auto"], code
        assert row["escalate"] == CATALOGUE[code]["escalate"], code
        if row["stop"][0]:
            assert (axis(row["stop"][0]), row["stop"][1], row["stop"][2]) in TAXONOMY, code


def test_draft_says_when_where_and_how_many_but_never_who():
    d = templates.draft(inputs("PPE_HELMET_MISSING"))
    assert "3 people" in d["description"]
    assert "between 10:02 and 10:09 IST on 30 Nov 2026" in d["description"]
    assert "Process Area A" in d["description"] and "Bay 4 helmet zone" in d["description"]
    assert "4 detections were merged" in d["description"]
    assert "VC-2026-NW-0001" in d["description"]


def test_single_moment_and_single_person_wording():
    d = templates.draft(inputs("ZONE_INTRUSION", last_seen=T0, track_count=1, event_count=1))
    assert "1 person entered" in d["description"] and "at 10:02 IST" in d["description"]


def test_context_flags_become_sentences():
    ctx = {"ptw": {"livePermits": [{"number": "PTW-NW-0042"}, {"number": "PTW-NW-0043"}]}}
    d = templates.draft(inputs("HOT_WORK_NO_PERMIT", context_flags=["PERMIT_VALID_FIREWATCH_UNCONFIRMED"], context=ctx))
    assert "PTW-NW-0042" in d["description"] and "fire watch" in d["description"]
    d = templates.draft(inputs("HOT_WORK_NO_PERMIT", context_flags=["NO_ACTIVE_PERMIT"]))
    assert "No live hot-work permit" in d["description"]
    d = templates.draft(inputs("ZONE_INTRUSION", context_flags=["SIMOPS_OVERLAP"], context=ctx))
    assert "simultaneous operations" in d["description"]


def test_nvr_event_uses_the_binding_mapping_else_defaults_visibly():
    mapped = templates.draft(inputs("NVR_NATIVE_EVENT", binding_params={"stop": {
        "observationType": "UNSAFE_CONDITION", "categoryCode": "HOUSEKEEPING", "subCategoryCode": "HK_BLOCKED_EGRESS"}},
        native_event="LINE_CROSSING"))
    assert (mapped["categoryCode"], mapped["subCategoryCode"]) == ("HOUSEKEEPING", "HK_BLOCKED_EGRESS")
    assert "line crossing" in mapped["description"]
    defaulted = templates.draft(inputs("NVR_NATIVE_EVENT"))
    assert defaulted["stopDefaulted"] and "defaulted" in defaulted["description"]
    assert (defaulted["observationType"], defaulted["categoryCode"], defaulted["subCategoryCode"]) == templates.NVR_DEFAULT_STOP


def test_patrol_finding_supplies_its_own_classification_and_text():
    f = {"title": "Oil spill near press 3", "description": "A dark oil spill covers the walkway beside press 3",
         "observationType": "UNSAFE_CONDITION", "categoryCode": "HOUSEKEEPING", "subCategoryCode": "HK_SPILL_NOT_CLEANED"}
    d = templates.draft(inputs("PATROL_VLM", finding=f, zone_name=None))
    assert d["title"] == "Oil spill near press 3"
    assert d["subCategoryCode"] == "HK_SPILL_NOT_CLEANED"
    assert d["description"].startswith("A dark oil spill")
    assert templates.draft(inputs("PATROL_VLM"))["subCategoryCode"] == templates.PATROL_DEFAULT_STOP[2]


def test_smoke_and_person_down_copy_carries_the_supplement_notice():
    assert "does not replace" in templates.draft(inputs("SMOKE_FIRE"))["description"]
    assert "does not replace" in templates.draft(inputs("PERSON_DOWN"))["immediateAction"]


def test_time_helpers():
    naive = datetime(2026, 1, 1, 0, 0)
    assert templates.as_utc(naive).tzinfo is not None
    assert templates.max_severity("LOW", "HIGH", None) == "HIGH"
    assert templates.severity_rank("CRITICAL") > templates.severity_rank("HIGH")
    tz = templates.local_tz("Asia/Kolkata")
    assert T0.astimezone(tz).hour == 10 and T0.astimezone(tz).minute == 2
