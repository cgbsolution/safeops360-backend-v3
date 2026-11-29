"""SafeOps Vision context rules: every PTW / LOTO case in ARCHITECTURE §7 (offline)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.services.vision import context as ctxsvc
from app.services.vision.context import ContextInputs, IsolationRow, PermitRow

T = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
AREA, OTHER_AREA, EQ = "area-1", "area-2", "eq-1"


def permit(pid: str = "p1", *, type_: str = "HOT_WORK", status: str = "ACTIVE", area: str = AREA,
           start: float = -2, end: float = 6, fire_person: str | None = None, controls: set[str] | None = None,
           eff: str | None = None, annex: set[str] | None = None, ppe: str | None = None) -> PermitRow:
    return PermitRow(id=pid, number=f"PTW-{pid}", type=type_, status=status, validFrom=T + timedelta(hours=start),
                     validTo=T + timedelta(hours=end), areaId=area, effectiveRiskType=eff, fireWatchPersonId=fire_person,
                     controls=controls or set(), annexures=annex or set(), ppeChecklist=ppe)


def run(rule: str, *, permits=(), isolations=(), base="MEDIUM", eq: str | None = EQ, ppe=(), at=T, zone_type=None):
    return ctxsvc.evaluate(ContextInputs(rule_code=rule, at=at, base_severity=base, area_id=AREA, zone_type=zone_type,
                                         zone_equipment_id=eq, binding_required_ppe=list(ppe), permits=list(permits),
                                         isolations=list(isolations), evaluated_at=T))


# ── HOT_WORK_NO_PERMIT ───────────────────────────────────────────────────────
def test_hot_work_with_no_permit_raises_to_high_and_flags():
    r = run("HOT_WORK_NO_PERMIT")
    assert r.severity == "HIGH" and r.severity_raised
    assert r.flags == ["NO_ACTIVE_PERMIT"]
    assert not r.suppress
    assert len(r.severity_reason or "") >= 10  # usable as severityOverrideReason


def test_hot_work_with_live_permit_and_fire_watch_person_is_suppressed():
    r = run("HOT_WORK_NO_PERMIT", permits=[permit(fire_person="u-fw")])
    assert r.suppress and r.suppression_reason == "AUTHORISED_ACTIVITY"
    assert r.severity == "MEDIUM" and not r.severity_raised
    assert r.flags == []


def test_fire_watch_via_permit_control_also_counts():
    r = run("HOT_WORK_NO_PERMIT", permits=[permit(controls={"fire_watch"})])
    assert r.suppress


def test_live_permit_without_fire_watch_keeps_the_candidate_with_a_flag():
    r = run("HOT_WORK_NO_PERMIT", permits=[permit()])
    assert not r.suppress
    assert r.flags == ["PERMIT_VALID_FIREWATCH_UNCONFIRMED"]
    assert r.severity == "MEDIUM"
    assert r.snapshot["ptw"]["livePermits"][0]["number"] == "PTW-p1"


@pytest.mark.parametrize("p", [
    permit(area=OTHER_AREA, fire_person="u"),               # another area
    permit(status="SUSPENDED", fire_person="u"),             # running, not live
    permit(status="ISSUED", fire_person="u"),                # issued, not yet active
    permit(start=-10, end=-1, fire_person="u"),              # validity over
    permit(start=1, end=8, fire_person="u"),                 # not yet valid
    permit(type_="GENERAL_COLD", fire_person="u"),           # live, but not hot work
    permit(status="CLOSED", fire_person="u"),
])
def test_permits_that_do_not_authorise_hot_work_now(p):
    r = run("HOT_WORK_NO_PERMIT", permits=[p])
    assert r.flags == ["NO_ACTIVE_PERMIT"] and r.severity == "HIGH" and not r.suppress


def test_validity_window_is_half_open():
    starts_now = permit(start=0, end=4, fire_person="u")
    ends_now = permit("p2", start=-4, end=0, fire_person="u")
    assert run("HOT_WORK_NO_PERMIT", permits=[starts_now]).suppress
    assert not run("HOT_WORK_NO_PERMIT", permits=[ends_now]).suppress


def test_hot_work_via_effective_risk_type_or_annexure():
    assert run("HOT_WORK_NO_PERMIT", permits=[permit(type_="GENERAL_COLD", eff="HOT_WORK", fire_person="u")]).suppress
    assert run("HOT_WORK_NO_PERMIT", permits=[permit(type_="WORK_AT_HEIGHT", annex={"HOT_WORK"},
                                                    fire_person="u")]).suppress


def test_late_event_is_judged_at_event_time():
    # the permit's window covered 09:00 even though the finding was ingested later
    p = permit(start=-3, end=-0.5, fire_person="u")
    assert run("HOT_WORK_NO_PERMIT", permits=[p], at=T - timedelta(hours=1)).suppress
    assert not run("HOT_WORK_NO_PERMIT", permits=[p], at=T).suppress


def test_context_never_lowers_a_higher_base_severity():
    r = run("HOT_WORK_NO_PERMIT", base="CRITICAL")
    assert r.severity == "CRITICAL" and not r.severity_raised
    assert r.flags == ["NO_ACTIVE_PERMIT"]


# ── GUARD_ZONE_ENTRY_NO_LOTO ─────────────────────────────────────────────────
@pytest.mark.parametrize("status", ["locks_applied", "verified", "work_in_progress", "locks_removed"])
def test_active_isolation_on_the_zone_equipment_suppresses(status):
    r = run("GUARD_ZONE_ENTRY_NO_LOTO", isolations=[IsolationRow("x1", "LOTO-EX-1", status, EQ)])
    assert r.suppress and r.suppression_reason == "AUTHORISED_ACTIVITY"
    assert r.snapshot["loto"]["activeIsolations"][0]["number"] == "LOTO-EX-1"


@pytest.mark.parametrize("iso", [
    IsolationRow("x1", "LOTO-EX-1", "closed", EQ),
    IsolationRow("x2", "LOTO-EX-2", "aborted", EQ),
    IsolationRow("x3", "LOTO-EX-3", "locks_applied", "other-equipment"),
])
def test_no_active_isolation_is_high(iso):
    r = run("GUARD_ZONE_ENTRY_NO_LOTO", isolations=[iso])
    assert not r.suppress
    assert r.severity == "HIGH" and r.flags == ["NO_ACTIVE_ISOLATION"]


def test_guard_zone_without_isolations_at_all_is_high():
    r = run("GUARD_ZONE_ENTRY_NO_LOTO")
    assert r.severity == "HIGH" and "NO_ACTIVE_ISOLATION" in r.flags


def test_guard_zone_without_equipment_link_cannot_be_suppressed():
    r = run("GUARD_ZONE_ENTRY_NO_LOTO", eq=None, isolations=[IsolationRow("x1", "L", "locks_applied", EQ)])
    assert not r.suppress
    assert r.flags[:2] == ["EQUIPMENT_NOT_LINKED", "NO_ACTIVE_ISOLATION"] and r.severity == "HIGH"


def test_a_live_permit_does_not_authorise_guard_zone_entry():
    r = run("GUARD_ZONE_ENTRY_NO_LOTO", permits=[permit(type_="ELECTRICAL_LOTO", fire_person="u")])
    assert not r.suppress and r.severity == "HIGH"


# ── SIMOPS ───────────────────────────────────────────────────────────────────
def test_person_rule_with_two_live_permits_flags_simops():
    r = run("PPE_HELMET_MISSING", permits=[permit("a", type_="WORK_AT_HEIGHT"), permit("b", type_="LIFTING")])
    assert "SIMOPS_OVERLAP" in r.flags
    assert r.severity == "MEDIUM"  # a flag, not a severity change


def test_one_live_permit_is_not_simops():
    assert "SIMOPS_OVERLAP" not in run("ZONE_INTRUSION", permits=[permit()]).flags


def test_two_permits_only_one_live_is_not_simops():
    r = run("ZONE_INTRUSION", permits=[permit("a"), permit("b", status="SUSPENDED")])
    assert "SIMOPS_OVERLAP" not in r.flags
    assert len(r.snapshot["ptw"]["runningPermits"]) == 2


def test_non_person_rules_never_flag_simops():
    two = [permit("a", fire_person="u"), permit("b", type_="LIFTING")]
    assert "SIMOPS_OVERLAP" not in run("EXIT_BLOCKED", permits=two).flags
    assert "SIMOPS_OVERLAP" not in run("SMOKE_FIRE", permits=two).flags


def test_guard_zone_entry_with_simops_and_isolation():
    two = [permit("a", type_="ELECTRICAL_LOTO"), permit("b", type_="LIFTING")]
    r = run("GUARD_ZONE_ENTRY_NO_LOTO", permits=two, isolations=[IsolationRow("x", "L", "verified", EQ)])
    assert r.suppress and "SIMOPS_OVERLAP" in r.flags


# ── PPE / HIRA ───────────────────────────────────────────────────────────────
def test_hira_ppe_is_unstructured_and_binding_ppe_is_used():
    r = run("PPE_HELMET_MISSING", ppe=["helmet"])
    assert r.snapshot["hira"]["hira_ppe"] == "UNSTRUCTURED"
    assert r.snapshot["hira"]["requiredPpe"] == ["helmet"]
    assert r.snapshot["hira"]["requiredPpeSource"] == "BINDING"


def test_permit_ppe_makes_the_requirement_stricter():
    p = permit(type_="WORK_AT_HEIGHT", ppe='{"helmet": true, "harness": true, "gloves": false}')
    r = run("PPE_HELMET_MISSING", permits=[p], ppe=["high_vis"])
    assert r.snapshot["hira"]["requiredPpe"] == ["harness", "helmet", "high_vis"]
    assert r.snapshot["hira"]["requiredPpeSource"] == "BINDING+PERMIT"
    assert "PERMIT_PPE_REQUIRED" in r.flags


def test_permit_ppe_alone_and_rule_default():
    r = run("WORK_AT_HEIGHT_NO_HARNESS", permits=[permit(type_="WORK_AT_HEIGHT", ppe='{"harness": true}')])
    assert r.snapshot["hira"]["requiredPpeSource"] == "PERMIT" and "PERMIT_PPE_REQUIRED" in r.flags
    assert run("PPE_VEST_MISSING").snapshot["hira"]["requiredPpeSource"] == "RULE_DEFAULT"


@pytest.mark.parametrize("raw,expected", [
    ('{"helmet": true, "goggles": false}', {"helmet"}), ('["helmet", "harness"]', {"helmet", "harness"}),
    ("helmet, high_vis", {"helmet", "high_vis"}), (None, set()), ("", set()), ("{}", set()),
])
def test_ppe_checklist_parsing(raw, expected):
    assert ctxsvc.parse_ppe_checklist(raw) == expected


def test_snapshot_is_json_shaped_and_stamped():
    import json

    snap = run("HOT_WORK_NO_PERMIT", permits=[permit()]).snapshot
    json.dumps(snap)
    assert snap["evaluatedAt"].startswith("2026-11-30") and snap["findingAt"].startswith("2026-11-30")
    assert snap["severity"]["base"] == "MEDIUM"
