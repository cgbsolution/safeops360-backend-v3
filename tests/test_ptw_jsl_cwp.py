"""JSL Hisar Common Work Permit (IS 17893:2023): the form's rules, the paper
stage mapping and the scan normalisers. All pure: no DB, no model calls."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from app.services import ptw_scan as base
from app.services.ptw_formats import format_for_plant_code, get_format, jsl_cwp, jsl_scan

IST = timezone(timedelta(minutes=330))
T0 = datetime(2026, 12, 3, 9, 0, tzinfo=IST)


def _answers(block: str, answer: str = "DONE") -> dict:
    return {i["code"]: {"answer": answer, "remark": None} for i in jsl_cwp.BLOCK_BY_CODE[block]["items"]}


def _record(work_types: list[str], **over) -> dict:
    """A complete, valid record for the given work types."""
    checks = {c["code"]: {"answer": "YES", "detail": None} for c in jsl_cwp.SAFETY_CHECKS}
    checks["S1"]["detail"] = "HIRA/HRD/112"
    checks["S7"]["detail"] = "Helmet, shoes, goggles, gloves"
    raw = {
        "workTypes": work_types, "unit": "HRD", "shift": "A", "department": "Maintenance",
        "safetyChecks": checks,
        "loto": {"sheetAttached": "NO", "rows": []},
        "gasLog": [], "persons": [{"name": "Ramesh Kumar", "htFit": True}, {"name": "Suresh", "htFit": True}],
        "backSide": {b: _answers(b) for b in jsl_cwp.applicable_blocks(jsl_cwp.clean_work_types(work_types))},
    }
    if set(work_types) & jsl_cwp.GAS_TEST_REQUIRED:
        raw["gasLog"] = [{"o2": 20.9, "lel": 0, "testerName": "Gas Tester", "phase": "BEFORE_ISSUE"}]
    if set(work_types) & jsl_cwp.LOTO_ROWS_REQUIRED:
        raw["loto"]["rows"] = [{"controlType": "ELECTRICAL", "control": "MCC-4 feeder 12", "lockNo": "L-221", "tagged": "Y"}]
    raw.update(over)
    return jsl_cwp.clean_record(raw)


def _check(rec: dict, hours: float = 8, **kw) -> list[jsl_cwp.Issue]:
    return jsl_cwp.check_record(rec, valid_from=T0, valid_to=T0 + timedelta(hours=hours),
                                location=kw.get("location", "HRD Bay 3, Mill stand"),
                                work_description=kw.get("work_description", "Replace worn roller bearing on stand 2"),
                                version=kw.get("version"))


def _msgs(issues) -> list[str]:
    return [i.message for i in jsl_cwp.errors(issues)]


# ── registry & definition ──────────────────────────────────────────────────
def test_registry_gives_every_plant_the_common_work_permit(monkeypatch):
    monkeypatch.delenv("PTW_FORMAT_BY_PLANT", raising=False)
    assert format_for_plant_code("JSL-HSR") == "JSL_CWP"
    assert format_for_plant_code("NW") == "JSL_CWP"
    assert format_for_plant_code(None) is None
    assert get_format("JSL_CWP") is jsl_cwp
    assert get_format(None) is None


def test_registry_env_override(monkeypatch):
    monkeypatch.setenv("PTW_FORMAT_BY_PLANT", "JSL-HSR=JSL_CWP")
    assert format_for_plant_code("JSL-HSR") == "JSL_CWP"
    assert format_for_plant_code("NW") is None
    monkeypatch.setenv("PTW_FORMAT_BY_PLANT", "-")
    assert format_for_plant_code("JSL-HSR") is None


def test_definition_away_from_jindal_hisar_has_the_plants_name_and_no_units():
    home = jsl_cwp.definition("JSL-HSR", "J - Stainless Steel Works")
    assert home["units"] == ["HRD", "CRD"] and home["header"]["organisation"] == "Jindal Stainless Limited, Hisar"
    assert home["emergencyContacts"]
    nw = jsl_cwp.definition("NW", "Meridian North Works")
    assert nw["units"] == [] and nw["emergencyContacts"] == []
    assert nw["header"]["organisation"] == "Meridian North Works" and nw["header"]["plantLine"] == ""
    assert nw["header"]["title"] == home["header"]["title"]
    assert nw["safetyChecks"] == home["safetyChecks"] and nw["blocks"] == home["blocks"]
    assert jsl_cwp.definition() == home  # no plant: the form as printed


def test_unit_is_only_asked_for_at_jindal_hisar():
    rec = _record(["COLD_WORK"])
    rec["unit"] = None
    assert any("Tick the unit" in m for m in _msgs(_check(rec)))
    issues = jsl_cwp.check_record(rec, valid_from=T0, valid_to=T0 + timedelta(hours=4),
                                  location="Bay 2", work_description="Replace the idlers on conveyor 2",
                                  require_unit=False)
    assert not any("Tick the unit" in i.message for i in issues)


def test_definition_is_json_and_complete():
    d = json.loads(json.dumps(jsl_cwp.definition(), ensure_ascii=False))
    assert len(d["workTypes"]) == 9
    assert [c["code"] for c in d["safetyChecks"]] == [f"S{i}" for i in range(1, 14)]
    assert [b["code"] for b in d["blocks"]] == list("ABCDEFGHI")
    # Every work type except Other points at its own back-side block.
    assert {w["block"] for w in d["workTypes"] if w["code"] != "OTHER"} == set("BCDEFGHI")
    # ★ items as printed: General has none; every Hot Work line B1–B6 is critical.
    assert not any(i["critical"] for i in jsl_cwp.BLOCK_BY_CODE["A"]["items"])
    assert [i["code"] for i in jsl_cwp.BLOCK_BY_CODE["B"]["items"] if i["critical"]] == [f"B{i}" for i in range(1, 7)]


# ── derived facts ──────────────────────────────────────────────────────────
def test_blocks_type_and_hazards():
    wt = jsl_cwp.clean_work_types(["WORK_AT_HEIGHT", "HOT_WORK", "bogus", "HOT_WORK"])
    assert wt == ["HOT_WORK", "WORK_AT_HEIGHT"]  # paper order, deduped, unknown dropped
    assert jsl_cwp.applicable_blocks(wt) == ["A", "B", "C"]
    assert jsl_cwp.base_permit_type(wt) == "HOT_WORK"
    assert jsl_cwp.extra_hazards(wt) == ["WORK_AT_HEIGHT"]
    assert jsl_cwp.base_permit_type(["COLD_WORK"]) == "GENERAL_COLD"
    assert jsl_cwp.extra_hazards(["COLD_WORK"]) == []
    assert jsl_cwp.base_permit_type(["EOT_CRANE_GANTRY", "CONFINED_SPACE"]) == "CONFINED_SPACE"
    assert jsl_cwp.applicable_blocks(["OTHER"]) == ["A"]


def test_gas_test_applies():
    assert jsl_cwp.gas_test_applies(["HOT_WORK"])
    assert not jsl_cwp.gas_test_applies(["EXCAVATION"])
    assert jsl_cwp.gas_test_applies(["EXCAVATION"], [{"o2": 20.9}])
    assert not jsl_cwp.gas_test_applies(["COLD_WORK"], [{"o2": 20.9}])


def test_clean_record_drops_what_the_form_does_not_have():
    rec = jsl_cwp.clean_record({
        "workTypes": ["COLD_WORK", "X"], "unit": "hrd", "shift": "d",
        "safetyChecks": {"S1": {"answer": "yes"}, "S99": {"answer": "YES"}, "S2": {"answer": "maybe"}},
        "loto": {"rows": [{"control": "", "lockNo": ""}, {"control": "Valve V-3", "lockNo": "9", "tagged": "yes"}]},
        "gasLog": [{"o2": "", "lel": None}, {"o2": "20.8 %", "lel": "0", "phase": "weird"}],
        "persons": [{"name": "  "}, {"name": "A  B"}],
        "backSide": {"I": {"I1": {"answer": "done"}, "Z9": {"answer": "DONE"}}, "Q": {}},
        "otherWorkType": "ignored without OTHER",
    })
    assert rec["workTypes"] == ["COLD_WORK"] and rec["unit"] == "HRD" and rec["shift"] is None
    assert set(rec["safetyChecks"]) == {"S1", "S2"} and rec["safetyChecks"]["S2"]["answer"] is None
    assert rec["loto"]["rows"] == [{"controlType": None, "control": "Valve V-3", "lockNo": "9", "tagged": "Y", "remarks": None}]
    assert len(rec["gasLog"]) == 1 and rec["gasLog"][0]["o2"] == 20.8 and rec["gasLog"][0]["phase"] == "BEFORE_ISSUE"
    assert rec["persons"] == [{"name": "A B", "userId": None, "htFit": False}]
    assert rec["backSide"] == {"I": {"I1": {"answer": "DONE", "remark": None}}}
    assert rec["otherWorkType"] is None


# ── record checks ──────────────────────────────────────────────────────────
@pytest.mark.parametrize("wt", [["COLD_WORK"], ["HOT_WORK"], ["CONFINED_SPACE"], ["WORK_AT_HEIGHT"],
                                ["EXCAVATION"], ["ELECTRICAL_SHUTDOWN"], ["EOT_CRANE_GANTRY"],
                                ["LIFTING_RIGGING"], ["HOT_WORK", "WORK_AT_HEIGHT", "CONFINED_SPACE"]])
def test_complete_record_has_no_errors(wt):
    assert _msgs(_check(_record(wt))) == []


def test_empty_record_reports_every_section():
    issues = jsl_cwp.check_record(jsl_cwp.clean_record({}))
    sections = {i.section for i in jsl_cwp.errors(issues)}
    assert {"workType", "workDescription", "safetyChecks", "persons"} <= sections


def test_validity_at_most_8_hours():
    assert any("at most 8 hrs" in m for m in _msgs(_check(_record(["COLD_WORK"]), hours=8.5)))
    assert any("after the 'From'" in m for m in _msgs(_check(_record(["COLD_WORK"]), hours=0)))


def test_safety_check_rules():
    rec = _record(["COLD_WORK"])
    rec["safetyChecks"]["S4"]["answer"] = "NO"
    rec["safetyChecks"]["S1"]["detail"] = None
    rec["safetyChecks"]["S12"]["answer"] = "NA"   # the back-side line (final form)
    msgs = _msgs(_check(rec))
    assert any("Safety check 4 is No" in m for m in msgs)
    assert any("Safety check 1: fill in 'HIRA/JSA Document No.'" in m for m in msgs)
    assert any("Safety check 12 cannot be NA" in m for m in msgs)


def test_final_form_has_no_no_answer_exception():
    """The draft's line 11 ("If no, please specify") is gone: a No on any line stops the permit."""
    rec = _record(["COLD_WORK"])
    rec["safetyChecks"]["S11"] = {"answer": "NO", "detail": "Not needed"}
    assert any("Safety check 11 is No" in m for m in _msgs(_check(rec)))


def test_s11_no_is_allowed_with_a_specification_and_warns_on_the_draft():
    rec = _record(["COLD_WORK"])
    rec["safetyChecks"]["S11"] = {"answer": "NO", "detail": None}
    assert any("Safety check 11: fill in" in m for m in _msgs(_check(rec, version=1)))
    rec["safetyChecks"]["S11"]["detail"] = "Factory licence renewal pending"
    issues = _check(rec, version=1)
    assert _msgs(issues) == []
    assert any(i.severity == "warning" and "Safety check 11" in i.message for i in issues)


def test_gas_line_follows_the_paper_version():
    """Gas test is line 11 on the final form and line 12 on the draft."""
    rec = _record(["HOT_WORK"])
    rec["safetyChecks"]["S11"]["answer"] = "NA"
    assert any("Safety check 11 must be Yes: this type of work needs a gas test" in m for m in _msgs(_check(rec)))
    rec = _record(["HOT_WORK"])
    rec["safetyChecks"]["S12"]["answer"] = "NA"
    msgs = _msgs(_check(rec, version=1))
    assert any("Safety check 12 must be Yes: this type of work needs a gas test" in m for m in msgs)
    # On the final form line 12 is the back side, which can never be NA.
    assert any("Safety check 12 cannot be NA" in m for m in _msgs(_check(rec)))


def test_loto_line_13_on_the_final_form():
    rec = _record(["ELECTRICAL_SHUTDOWN"])
    rec["safetyChecks"]["S13"]["answer"] = "NA"
    assert any("Safety check 13 must be Yes: Electrical Shutdown needs the energy sources" in m
               for m in _msgs(_check(rec)))
    rec = _record(["COLD_WORK"], loto={"rows": [{"control": "Pump P-2 MCC", "lockNo": "L-1", "tagged": "Y"}]})
    rec["safetyChecks"]["S13"]["answer"] = "NA"
    assert any("Safety check 13 cannot be NA: isolations are listed" in m for m in _msgs(_check(rec)))
    # Yes with nothing listed and no LOTO sheet: a prompt, not a refusal.
    issues = _check(_record(["COLD_WORK"]))
    assert _msgs(issues) == []
    assert any(i.severity == "warning" and "Safety check 13 says energy sources are isolated" in i.message for i in issues)
    rec = _record(["COLD_WORK"], loto={"sheetAttached": "YES", "rows": []})
    assert not any("Safety check 13" in i.message for i in _check(rec))
    # The draft's line 13 is the back side: no LOTO rule there.
    assert not any("energy sources" in i.message for i in _check(_record(["COLD_WORK"]), version=1))


def test_department_and_general_shift_on_the_final_form():
    rec = _record(["COLD_WORK"], department=None, shift="General")
    assert rec["shift"] == "GENERAL"
    msgs = _msgs(_check(rec))
    assert msgs == ["Write the department."]
    # The draft had no department line and no General shift.
    v1 = jsl_cwp.clean_record({**rec, "shift": "General"}, version=1)
    assert v1["shift"] is None
    assert "Tick the shift (A, B or C)." in _msgs(_check(v1, version=1))
    assert "Write the department." not in _msgs(_check(v1, version=1))
    assert "Tick the shift (General, A, B or C)." in _msgs(_check(jsl_cwp.clean_record({**rec, "shift": None})))


@pytest.mark.parametrize("raw,want", [("A", "A"), ("b", "B"), ("Shift C", "C"), ("General", "GENERAL"), ("gen", "GENERAL"),
                                      ("G", "GENERAL"), ("GENERAL", "GENERAL"), ("D", None), ("", None), (None, None)])
def test_clean_shift(raw, want):
    assert jsl_cwp.clean_shift(raw) == want


def test_new_lines_are_kept():
    rec = jsl_cwp.clean_record({"workTypes": ["COLD_WORK"], "department": "  Maintenance  ",
                                "contractorAgency": "ABC  Engineering", "allBlocksCompleted": True,
                                "persons": [{"name": "Ram", "signed": True}, {"name": "Shyam"}]})
    assert rec["department"] == "Maintenance" and rec["contractorAgency"] == "ABC Engineering"
    assert rec["allBlocksCompleted"] is True
    assert rec["persons"] == [{"name": "Ram", "userId": None, "htFit": False, "signed": True},
                              {"name": "Shyam", "userId": None, "htFit": False}]
    assert jsl_cwp.clean_record({"allBlocksCompleted": "yes"})["allBlocksCompleted"] is None


def test_hot_work_needs_gas_test_with_zero_lel():
    rec = _record(["HOT_WORK"], gasLog=[])
    assert any("gas test taken before issue" in m for m in _msgs(_check(rec)))
    rec = _record(["HOT_WORK"], gasLog=[{"o2": 20.9, "lel": 2, "testerName": "T", "phase": "BEFORE_ISSUE"}])
    assert any("LEL 2 % is above 0 %" in m for m in _msgs(_check(rec)))
    # The same reading is fine for cold work in a confined-space-free area (LEL ≤ 5).
    assert jsl_cwp.gas_row_verdict({"o2": 20.9, "lel": 2}, hot_work=False).ok


def test_gas_limits_and_toxic_tlv():
    v = jsl_cwp.gas_row_verdict({"o2": 19.0, "lel": 0}, hot_work=True)
    assert not v.ok and "oxygen deficient" in v.problems[0]
    v = jsl_cwp.gas_row_verdict({"o2": 23.5, "lel": 0}, hot_work=True)
    assert "oxygen enrichment" in v.problems[0]
    assert not jsl_cwp.gas_row_verdict({"o2": 20.9, "lel": 0, "toxicGas": "CO", "toxicPpm": 40}, hot_work=True).ok
    assert jsl_cwp.gas_row_verdict({"o2": 20.9, "lel": 0, "toxicGas": "CO", "toxicPpm": 10}, hot_work=True).ok
    v = jsl_cwp.gas_row_verdict({"o2": 20.9, "lel": 0, "toxicGas": "Benzene", "toxicPpm": 1}, hot_work=True)
    assert "No TLV given" in v.problems[0]
    assert jsl_cwp.gas_readings_payload({"o2": 20.9, "lel": 0, "toxicGas": "h2s", "toxicPpm": 1}) == [
        {"parameter": "O2", "value": 20.9, "unit": "%"}, {"parameter": "LEL", "value": 0.0, "unit": "%"},
        {"parameter": "H2S", "value": 1.0, "unit": "ppm"}]


def test_electrical_and_gantry_need_tagged_loto_rows():
    rec = _record(["ELECTRICAL_SHUTDOWN"], loto={"rows": []})
    assert any("needs the isolations listed" in m for m in _msgs(_check(rec)))
    rec = _record(["EOT_CRANE_GANTRY"], loto={"rows": [{"control": "DSL", "lockNo": "", "tagged": "N"}]})
    msgs = _msgs(_check(rec))
    assert any("write the lock number" in m for m in msgs) and any("must be tagged" in m for m in msgs)


def test_height_needs_ht_fit_and_s10_yes():
    rec = _record(["WORK_AT_HEIGHT"], persons=[{"name": "Ramesh", "htFit": False}])
    rec["safetyChecks"]["S10"]["answer"] = "NA"
    msgs = _msgs(_check(rec))
    assert any("confirm height fitness for Ramesh" in m for m in msgs)
    assert any("confirm Ht fit for Ramesh" in m for m in _msgs(_check(rec, version=1)))
    assert any("Safety check 10 must be Yes" in m for m in msgs)


def test_back_side_every_applicable_block_and_critical_na_needs_reason():
    rec = _record(["HOT_WORK"])
    del rec["backSide"]["B"]["B9"]
    rec["backSide"]["B"]["B3"] = {"answer": "NA", "remark": None}  # ★
    rec["backSide"]["B"]["B7"] = {"answer": "NA", "remark": None}  # not ★: no reason needed
    msgs = _msgs(_check(rec))
    assert any("(B) HOT WORK: tick Done or NA for B9" in m for m in msgs)
    assert any("B3 is critical" in m for m in msgs)
    assert not any("B7" in m for m in msgs)
    assert any("Safety check 12 says the back side is complete" in m for m in msgs)
    rec["backSide"]["B"]["B3"]["remark"] = "No combustibles in the bay"
    rec["backSide"]["B"]["B9"] = {"answer": "DONE", "remark": None}
    assert _msgs(_check(rec)) == []


def test_a_draft_record_is_checked_against_the_drafts_back_side():
    """A permit made on the draft has 8 hot-work lines; it is not asked for the final form's B9."""
    rec = jsl_cwp.clean_record({**_record(["HOT_WORK"]), "backSide": {"A": _answers_v1("A"), "B": _answers_v1("B")}},
                               version=1)
    assert set(rec["backSide"]["B"]) == {f"B{i}" for i in range(1, 9)}
    assert _msgs(_check(rec, version=1)) == []
    assert any("tick Done or NA for B9" in m for m in _msgs(_check(rec)))


def _answers_v1(block: str) -> dict:
    items = next(b for b in jsl_cwp.BLOCKS_V1 if b["code"] == block)["items"]
    return {i["code"]: {"answer": "DONE", "remark": None} for i in items}


def test_excavation_gas_test_is_only_prompted():
    issues = _check(_record(["EXCAVATION"]))
    assert _msgs(issues) == []
    assert any(i.section == "gasTest" and i.severity == "warning" for i in issues)


# ── closure & extension ────────────────────────────────────────────────────
def _closure(**over):
    items = {c: "DONE" for c in jsl_cwp.CLOSURE_ITEM_CODES}
    items.update(over)
    return items


def test_closure_blocker():
    assert jsl_cwp.closure_blocker(_closure(), outcome="COMPLETED", has_loto=True) is None
    assert "tick" in jsl_cwp.closure_blocker({}, outcome="COMPLETED", has_loto=False)
    assert jsl_cwp.closure_blocker(_closure(LOTO_REMOVED="NA", GUARDS_REINSTATED="NA"), outcome="COMPLETED",
                                   has_loto=False) is None
    assert "cannot be NA" in jsl_cwp.closure_blocker(_closure(LOTO_REMOVED="NA"), outcome="COMPLETED", has_loto=True)
    assert "cannot be NA" in jsl_cwp.closure_blocker(_closure(HOUSEKEEPING="NA"), outcome="COMPLETED", has_loto=False)
    # A job stopped part-way: "Job completed" may be NA.
    assert jsl_cwp.closure_blocker(_closure(JOB_COMPLETED="NA"), outcome="PARTIALLY_COMPLETED", has_loto=False) is None
    assert jsl_cwp.closure_blocker(_closure(JOB_COMPLETED="NA"), outcome="COMPLETED", has_loto=False)


def test_extension_blocker():
    end = T0 + timedelta(hours=8)
    ok = dict(original_valid_to=end, current_valid_to=end, new_valid_to=end + timedelta(hours=4),
              same_workers=True, crew_changed=False, gas_needed=False, gas_retested=False)
    assert jsl_cwp.extension_blocker(**ok) is None
    assert "workers are the same" in jsl_cwp.extension_blocker(**{**ok, "same_workers": False})
    assert "crew changed" in jsl_cwp.extension_blocker(**{**ok, "crew_changed": True})
    msg = jsl_cwp.extension_blocker(**{**ok, "current_valid_to": end + timedelta(hours=3),
                                       "new_valid_to": end + timedelta(hours=5)})
    assert "4 hours in total" in msg and "1 h is left" in msg
    assert "fresh gas test" in jsl_cwp.extension_blocker(**{**ok, "gas_needed": True})
    assert jsl_cwp.extension_blocker(**{**ok, "gas_needed": True, "gas_retested": True}) is None


# ── paper stage ────────────────────────────────────────────────────────────
def _sig(*keys):
    return {k: {"signed": True} for k in keys}


# A paper permit is run on paper (client, 2026-12-07): no approval steps in the tool. It
# starts Active (issued on paper). Any closure signature or date on the paper means the job
# is finished there: CLOSED, which is refused as a new permit (client, 2026-12-08).
@pytest.mark.parametrize("signed,stage", [
    ((), "ACTIVE"),
    (("receiver",), "ACTIVE"),
    (("receiver", "issuer"), "ACTIVE"),
    (("receiver", "issuer", "areaIncharge"), "ACTIVE"),
    (("receiver", "issuer", "areaIncharge", "closureReceiver"), "CLOSED"),
    (("receiver", "issuer", "areaIncharge", "closureReceiver", "closureIssuer"), "CLOSED"),
    (("receiver", "issuer", "areaIncharge", "closureReceiver", "closureIssuer", "closureAreaIncharge"), "CLOSED"),
    (("receiver", "issuer", "areaIncharge", "closureIssuer"), "CLOSED"),
    (("receiver", "issuer", "areaIncharge", "lotoConfirm", "checklistGasTester"), "ACTIVE"),
])
def test_paper_stage(signed, stage):
    got, _notes = jsl_cwp.paper_stage(_sig(*signed))
    assert got == stage
    assert stage in jsl_cwp.STAGE_LABEL


def test_paper_stage_notes_odd_signatures():
    _, notes = jsl_cwp.paper_stage(_sig("areaIncharge"))
    assert any("Not every declaration signature" in n for n in notes)
    stage, notes = jsl_cwp.paper_stage(_sig("closureReceiver", "closureIssuer", "closureAreaIncharge"))
    assert stage == "CLOSED" and any("Not every declaration signature" in n for n in notes)
    assert jsl_cwp.paper_stage(_sig("receiver", "issuer", "areaIncharge"))[1] == []


def test_closed_paper_starts_closed():
    # The client's permit 0465: closure signed and dated 12:45-12:55 on the paper. Since
    # 2026-12-11 it is recorded directly as closed (late submitted), not refused.
    sig = {**_sig("receiver", "issuer", "areaIncharge"),
           "closureReceiver": {"signed": True, "at": "2026-12-08T12:45"},
           "closureIssuer": {"signed": True, "at": "2026-12-08T12:50"},
           "closureAreaIncharge": {"signed": True, "at": "2026-12-08T12:55"}}
    assert jsl_cwp.paper_stage(sig)[0] == "CLOSED"
    assert "Permit Issuer (2026-12-08 12:50)" in jsl_cwp.closure_on_paper(sig)
    assert "Late submitted" in jsl_cwp.STAGE_LABEL["CLOSED"]


def test_closure_date_alone_counts_as_closed():
    # A date and time written in a closure box is the closure even if the tick was missed.
    sig = {**_sig("receiver", "issuer", "areaIncharge"), "closureAreaIncharge": {"signed": False, "at": "2026-12-08T13:05"}}
    assert jsl_cwp.closure_on_paper(sig) == ["Area In-charge (2026-12-08 13:05)"]
    assert jsl_cwp.paper_stage(sig)[0] == "CLOSED"


@pytest.mark.parametrize("sig", [
    {},
    _sig("receiver", "issuer", "areaIncharge", "lotoConfirm"),
    {"closureReceiver": {"signed": False, "at": None, "writtenName": "Mohan Lal"}},  # a name alone is not a closure
    {"closureReceiver": {"signed": False, "at": "  "}},
    {"closureReceiver": None, "closureIssuer": "yes"},  # junk from a client is ignored, not a crash
])
def test_open_paper_is_not_closed(sig):
    assert jsl_cwp.closure_on_paper(sig) == []
    assert jsl_cwp.paper_stage(sig)[0] == "ACTIVE"


# ── scan normalisers ───────────────────────────────────────────────────────
@pytest.mark.parametrize("raw,want", [("05/12/2026", "2026-12-05"), ("5-12-26", "2026-12-05"),
                                      ("2026-12-05", "2026-12-05"), ("31/02/2026", None), ("", None)])
def test_scan_date(raw, want):
    assert jsl_scan._date(raw) == want


@pytest.mark.parametrize("raw,want", [("09:30", "09:30"), ("9.30", "09:30"), ("2 pm", "14:00"), ("12am", "00:00"),
                                      ("1730", "17:30"), ("17:30 hrs", "17:30"), ("25:00", None), ("noon", None)])
def test_scan_time(raw, want):
    assert jsl_scan._time(raw) == want


def _front_raw(**over) -> dict:
    raw = {
        "isPermit": True,
        "serialNo": {"v": "HRD/1042", "c": 0.95},
        "unit": {"v": "HRD", "c": 0.95},
        "workTypes": {"v": ["HOT_WORK", "WORK_AT_HEIGHT"], "c": 0.9},
        "dateFrom": {"v": "03/12/2026", "c": 0.9}, "dateTo": {"v": None, "c": 0},
        "timeFrom": {"v": "09:00", "c": 0.9}, "timeTo": {"v": "17:00", "c": 0.9},
        "shift": {"v": "A", "c": 0.9},
        "location": {"v": "Mill Stand 2", "c": 0.85},
        "workDescription": {"v": "Welding of guide on mill stand 2", "c": 0.8},
        "checks": {f"S{i}": {"a": "Y", "c": 0.9} for i in range(1, 14)},
        "gas": [{"time": "08:45", "o2": "20.9", "lel": 0, "tester": "Gas Tester", "c": 0.9},
                {"time": "13:00", "o2": 20.8, "lel": 0, "tester": "Gas Tester", "c": 0.9}],
        "persons": [{"name": "Ramesh Kumar", "htFit": True, "c": 0.9}],
        "declaration": {"receiver": {"name": "Anil Sharma", "signed": True, "at": "03/12/2026 08:40"},
                        "issuer": {"name": "B. Singh", "signed": True, "at": "03/12/2026 08:50"},
                        "areaIncharge": {"name": "Pooja Verma", "signed": False}},
        "closure": {"items": {"JOB_COMPLETED": True}},
        "unreadable": ["location"],
    }
    raw.update(over)
    return raw


def test_normalise_front():
    raw = _front_raw()
    raw["checks"]["S5"] = {"a": "NA", "c": 0.9}
    raw["checks"]["S6"] = {"a": "N/A", "c": 0.9}
    f = jsl_scan.normalise_front(raw)
    # "NA" is an answer on this form, not a blank.
    assert f["safetyChecks"]["S5"]["answer"] == "NA" and f["safetyChecks"]["S6"]["answer"] == "NA"
    assert f["validFrom"] == "2026-12-03T09:00" and f["validTo"] == "2026-12-03T17:00"  # one date = same day
    assert f["workTypes"] == ["HOT_WORK", "WORK_AT_HEIGHT"]
    assert f["safetyChecks"]["S1"]["answer"] == "YES"
    assert f["gas"][0]["o2"] == 20.9
    assert f["declaration"]["issuer"] == {"name": "B. Singh", "signed": True, "at": "2026-12-03T08:50", "department": None}
    assert f["draftForm"] is False and f["shift"] == "A"
    assert f["closureItems"]["JOB_COMPLETED"] is True and f["closureItems"]["TOOLS_REMOVED"] is False
    assert jsl_scan.normalise_front({"isPermit": False}) == {"isPermit": False}


def test_normalise_front_night_shift_runs_to_the_next_day():
    f = jsl_scan.normalise_front(_front_raw(timeFrom={"v": "22:00", "c": 0.9}, timeTo={"v": "06:00", "c": 0.9},
                                            shift={"v": "C", "c": 0.9}))
    assert (f["validFrom"], f["validTo"]) == ("2026-12-03T22:00", "2026-12-04T06:00")
    assert "night shift" in f["timeNotes"]["validTo"]


def test_normalise_back():
    b = jsl_scan.normalise_back({"isBackSide": True, "answers": {"A1": "D", "B3": "NA", "Z1": "D", "B4": None},
                                 "remarks": {"B3": "no combustibles"}, "blockConfidence": {"A": 0.9, "Q": 1}})
    assert b["backSide"] == {"A": {"A1": {"answer": "DONE", "remark": None}},
                             "B": {"B3": {"answer": "NA", "remark": "no combustibles"}}}
    assert b["blockConf"] == {"A": 0.9}
    assert jsl_scan.normalise_back({})["present"] is False


def _masters() -> base.Masters:
    return base.Masters(
        plant_id="p1", plant_name="JSL Hisar",
        areas=[("a1", "Mill Stand 2"), ("a2", "Annealing Line")],
        departments=[], contractors=[],
        users=[("u1", "Anil Sharma"), ("u2", "Balwinder Singh"), ("u3", "Pooja Verma"), ("u4", "Ramesh Kumar")],
        current_user_id="u9",
    )


def test_build_review():
    front = jsl_scan.normalise_front(_front_raw())
    back = jsl_scan.normalise_back({"isBackSide": True, "answers": {"A1": "D"}})
    r = jsl_scan.build_review(front, back, _masters())
    assert r["areaId"] == "a1"
    assert r["people"]["receiver"]["userId"] == "u1"
    assert r["people"]["areaIncharge"]["userId"] == "u3"
    assert r["record"]["persons"] == [{"name": "Ramesh Kumar", "userId": "u4", "htFit": True, "signed": False}]
    assert [g["phase"] for g in r["record"]["gasLog"]] == ["BEFORE_ISSUE", "RETEST"]
    assert r["record"]["gasLog"][0]["at"] == "2026-12-03T08:45"
    # Receiver + issuer signed, area in-charge not: still issued on paper, no approval in the tool.
    assert r["stage"] == "ACTIVE"
    assert r["signatures"]["issuer"]["writtenName"] == "B. Singh" and "name" not in r["signatures"]["issuer"]
    assert "writtenName" in r["signatures"]["checklistGasTester"]
    assert r["fields"]["location"]["status"] == "unreadable"
    assert any("block(s) B, C" in w for w in r["warnings"])
    # The review's record is something clean_record keeps as is.
    assert jsl_cwp.clean_record(r["record"])["workTypes"] == ["HOT_WORK", "WORK_AT_HEIGHT"]


def test_build_review_never_picks_a_lookalike_signatory():
    raw = _front_raw()
    raw["declaration"]["receiver"]["name"] = "Rakesh Kumar"      # the plant has Ramesh Kumar, a different man
    raw["persons"] = [{"name": "Rakesh Kumar", "htFit": True, "c": 0.9}]
    r = jsl_scan.build_review(jsl_scan.normalise_front(raw), jsl_scan.normalise_back({}), _masters())
    rec = r["people"]["receiver"]
    assert rec["userId"] is None and rec["status"] == "unresolved"
    assert [c["name"] for c in rec["candidates"]] == ["Ramesh Kumar"]
    assert r["people"]["issuer"]["userId"] == "u2"                # "B. Singh": the only Singh
    assert r["record"]["persons"][0]["userId"] is None


def test_build_review_without_back_side():
    r = jsl_scan.build_review(jsl_scan.normalise_front(_front_raw()), jsl_scan.normalise_back({}), _masters())
    assert any("back side" in w for w in r["warnings"])
    assert r["record"]["backSide"] == {}


def test_stray_check_detail_moves_to_its_line():
    raw = _front_raw()
    raw["checks"]["S6"] = {"a": "Y", "d": "harness, helmet, elec. gloves", "c": 0.9}  # written above line 7
    raw["checks"]["S2"] = {"a": "Y", "d": "HRD/FIN/031", "c": 0.9}
    raw["checks"]["S9"] = {"a": "Y", "d": "something else", "c": 0.9}
    f = jsl_scan.normalise_front(raw)
    sc = f["safetyChecks"]
    assert sc["S7"]["detail"] == "harness, helmet, elec. gloves"
    assert sc["S1"]["detail"] == "HRD/FIN/031"
    # Nowhere to show it on lines without a write-in: never kept there (it would be saved unseen).
    assert all(sc[c]["detail"] is None for c in sc if c not in ("S1", "S7", "S11"))
    # A line that already has its own write-in keeps it.
    raw["checks"]["S7"] = {"a": "Y", "d": "helmet", "c": 0.9}
    assert jsl_scan.normalise_front(raw)["safetyChecks"]["S7"]["detail"] == "helmet"


def test_rows_read_twice_in_overlapping_strips_are_kept_once():
    raw = _front_raw(
        persons=[{"name": "Ramesh Kumar", "htFit": True}, {"name": "Suresh"}, {"name": "ramesh  kumar", "htFit": True}],
        gas=[{"time": "08:45", "o2": 20.9, "lel": 0}, {"time": "08:45", "o2": 20.9, "lel": 0, "toxicPpm": 0}],
        loto={"rows": [{"control": "MCC feeder 7", "lockNo": "L-245"}, {"control": "MCC  feeder 7", "lockNo": "L-245"}]},
    )
    f = jsl_scan.normalise_front(raw)
    assert [p["name"] for p in f["persons"]] == ["Ramesh Kumar", "Suresh"]
    assert len(f["gas"]) == 1 and len(f["loto"]["rows"]) == 1


def test_date_doubts():
    f = jsl_scan.normalise_front(_front_raw())  # 03/12/2026, declaration signed 03/12/2026
    assert jsl_scan.date_doubts(f, "2026-12-04") == ({}, [])
    # 04 read as 24: the declaration says otherwise.
    f = jsl_scan.normalise_front(_front_raw(dateFrom={"v": "23/12/2026", "c": 0.95}))
    notes, _ = jsl_scan.date_doubts(f, "2026-12-04")
    assert "signed on 03/12/2026" in notes["validFrom"] and notes["validTo"] == notes["validFrom"]
    # Nothing signed with a date: today is the yardstick.
    raw = _front_raw(dateFrom={"v": "24/12/2026", "c": 0.95})
    raw["declaration"] = {}
    notes, _ = jsl_scan.date_doubts(jsl_scan.normalise_front(raw), "2026-12-06")
    assert "in the future" in notes["validFrom"]
    raw["dateFrom"] = {"v": "04/12/2025", "c": 0.95}
    notes, _ = jsl_scan.date_doubts(jsl_scan.normalise_front(raw), "2026-12-06")
    assert "two months ago" in notes["validFrom"]
    # A signature dated in the future is a warning.
    raw = _front_raw()
    raw["declaration"]["receiver"]["at"] = "28/12/2026 08:40"
    _, warns = jsl_scan.date_doubts(jsl_scan.normalise_front(raw), "2026-12-04")
    assert any("in the future (28/12/2026)" in w for w in warns)


def test_build_review_flags_a_doubtful_date():
    front = jsl_scan.normalise_front(_front_raw(dateFrom={"v": "23/12/2026", "c": 0.95}))
    r = jsl_scan.build_review(front, jsl_scan.normalise_back({}), _masters(), today="2026-12-04")
    assert r["fields"]["validFrom"]["status"] == "low" and "03/12/2026" in r["fields"]["validFrom"]["note"]
    assert r["flagged"] >= 1


def test_build_review_keeps_only_the_blocks_of_the_ticked_work():
    front = jsl_scan.normalise_front(_front_raw(workTypes={"v": ["HOT_WORK"], "c": 0.9}))
    back = jsl_scan.normalise_back({"isBackSide": True, "answers": {
        "A1": "D", "B1": "D",                 # A always, B = hot work
        "D1": "NA", "D2": "NA",               # all-NA block of work not ticked: reader noise, dropped quietly
        "E1": "D"}})                          # Done ticks for work not ticked: dropped, with a warning
    r = jsl_scan.build_review(front, back, _masters())
    assert sorted(r["record"]["backSide"]) == ["A", "B"]
    assert any(w.startswith("Block E") for w in r["warnings"])
    assert not any(w.startswith("Block D") for w in r["warnings"])


def _jpeg(w: int, h: int) -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (w, h), "white").save(buf, "JPEG")
    return buf.getvalue()


def test_tile_photos_sends_overlapping_strips_under_the_token_cap():
    from PIL import Image
    import io

    page = base.ScanFile("front.jpg", "image/jpeg", _jpeg(1697, 2400))
    wide = base.ScanFile("wide.jpg", "image/jpeg", _jpeg(2400, 1697))
    files, labels = jsl_scan.tile_photos([page, wide])
    assert labels == ["Photo 1 of 2, top third:", "Photo 1 of 2, middle third:", "Photo 1 of 2, bottom third:",
                      "Photo 2 of 2:"]
    assert files[-1] is wide
    for f in files[:3]:
        w, h = Image.open(io.BytesIO(f.data)).size
        assert w * h <= jsl_scan.TILE_PIXELS * 1.01 and max(w, h) <= 1568
        assert -(-w // 28) * -(-h // 28) <= 1568  # visual tokens: not shrunk again by the API
    # Unreadable bytes go as they are.
    junk = base.ScanFile("x.jpg", "image/jpeg", b"not an image")
    assert jsl_scan.tile_photos([junk]) == ([junk], ["Photo 1 of 1:"])


def test_the_date_line_also_goes_enlarged_and_only_to_the_front_reading(monkeypatch):
    """11/12/2026 on a PDF was read as 21/12/2026 until this part of the page went larger."""
    from PIL import Image
    import asyncio
    import io

    page = base.ScanFile("front.jpg", "image/jpeg", _jpeg(1697, 2400))
    back = base.ScanFile("back.jpg", "image/jpeg", _jpeg(1697, 2400))
    z = jsl_scan.header_zoom(page)
    w, h = Image.open(io.BytesIO(z.data)).size
    assert w * h <= jsl_scan.TILE_PIXELS * 1.01 and max(w, h) <= 1568
    strip = jsl_scan.tile_photos([page])[0][0]
    strip_scale = Image.open(io.BytesIO(strip.data)).size[0] / 1697
    left, _, right, _ = jsl_scan.HEADER_BOX
    assert w / (1697 * (right - left)) > 1.4 * strip_scale  # the digits really are larger
    # A landscape or unreadable page has no such part.
    assert jsl_scan.header_zoom(base.ScanFile("w.jpg", "image/jpeg", _jpeg(2400, 1697))) is None
    assert jsl_scan.header_zoom(base.ScanFile("x.jpg", "image/jpeg", b"not an image")) is None

    sent = {}

    async def fake(files, *, system, labels, **_):
        sent["front" if system == jsl_scan.FRONT_SYSTEM else "back"] = (len(files), labels)
        return {}, "vision"

    async def fake_dates(pages, *, today):
        sent["dates"] = len(pages)
        return None

    monkeypatch.setattr(base, "extract", fake)
    monkeypatch.setattr(jsl_scan.jsl_dates, "read_dates", fake_dates)
    monkeypatch.setattr(jsl_scan, "reader", lambda: (None, None))  # the old read (the new one: test_ptw_jsl_reader.py)
    asyncio.run(jsl_scan.read_permit([page, back], today="2026-12-12", plant_name="JSL"))
    assert sent["dates"] == 2  # the whole pages go to the dates read
    # 6 strips + the date line + the top right corner (header Date), enlarged.
    assert sent["front"][0] == 8 == len(sent["front"][1])
    assert "upper left part enlarged" in sent["front"][1][-2] and "top right corner enlarged" in sent["front"][1][-1]
    assert sent["back"][0] == 6 == len(sent["back"][1])
    asyncio.run(jsl_scan.read_front([page], today="2026-12-12", plant_name="JSL"))
    assert sent["front"][0] == 5


def test_pdf_pages_are_rendered_and_tiled():
    pytest.importorskip("pypdfium2")
    from fpdf import FPDF

    pdf = FPDF()
    for _ in range(2):
        pdf.add_page()
        pdf.set_font("helvetica", size=12)
        pdf.cell(text="COMMON WORK PERMIT")
    data = bytes(pdf.output())
    files, labels, rendered, zooms = jsl_scan.prepare([base.ScanFile("p.pdf", "application/pdf", data)])
    assert rendered and len(files) == 6 and labels[0] == "Page 1 of 2, top third:"
    assert all(f.media_type == "image/jpeg" for f in files)
    assert len(zooms) == 2 and all(z.media_type == "image/jpeg" for _, z in zooms)
    # Not a PDF it can open: the document path takes it, as before.
    bad = base.ScanFile("bad.pdf", "application/pdf", b"%PDF-1.4 broken")
    assert jsl_scan.prepare([bad]) == ([bad], [], False, [])


def test_pdf_with_too_many_pages_is_refused_with_a_clear_message():
    pytest.importorskip("pypdfium2")
    from fpdf import FPDF

    pdf = FPDF()
    for _ in range(jsl_scan.PDF_MAX_PAGES + 1):
        pdf.add_page()
    with pytest.raises(base.ScanError, match="front and back"):
        jsl_scan.render_pdf(base.ScanFile("p.pdf", "application/pdf", bytes(pdf.output())))


class _FakeClient:
    """Anthropic client stand-in: replies in order (an Exception is raised)."""

    def __init__(self, replies):
        self.replies, self.calls, self.options = list(replies), [], []
        self.messages = self

    def with_options(self, **kw):
        self.options.append(kw)
        return self

    def create(self, **kw):
        from types import SimpleNamespace

        self.calls.append(kw)
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return SimpleNamespace(content=[SimpleNamespace(text=r)], stop_reason="end_turn",
                               usage=SimpleNamespace(input_tokens=1, output_tokens=1))


def _api_error(status: int):
    import anthropic
    import httpx

    req = httpx.Request("POST", "https://api.example/v1/messages")
    return anthropic.APIStatusError("busy", response=httpx.Response(status, request=req), body=None)


def test_extract_retries_a_busy_ai_service_once_with_the_jsl_timeout(monkeypatch):
    import asyncio

    fake = _FakeClient([_api_error(529), '{"isPermit": true}'])
    monkeypatch.setattr("app.services.ai.anthropic_client._get_client", lambda: fake)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda s: real_sleep(0))
    f = base.ScanFile("a.jpg", "image/jpeg", _jpeg(300, 400))
    data, method = asyncio.run(base.extract([f], today="2026-12-06", plant_name=None, labels=["Photo 1 of 1:"],
                                            timeout_s=jsl_scan.CALL_TIMEOUT_S, attempts=2))
    assert data == {"isPermit": True} and method == "vision" and len(fake.calls) == 2
    assert fake.options[0]["timeout"] == jsl_scan.CALL_TIMEOUT_S
    assert [b["type"] for b in fake.calls[0]["messages"][0]["content"]] == ["text", "image", "text"]


def test_extract_does_not_retry_a_timeout(monkeypatch):
    import asyncio

    import anthropic
    import httpx

    fake = _FakeClient([anthropic.APITimeoutError(request=httpx.Request("POST", "https://api.example")), "{}"])
    monkeypatch.setattr("app.services.ai.anthropic_client._get_client", lambda: fake)
    f = base.ScanFile("a.jpg", "image/jpeg", _jpeg(300, 400))
    with pytest.raises(base.ScanError, match="could not be read right now"):
        asyncio.run(base.extract([f], today="2026-12-06", plant_name=None, attempts=2))
    assert len(fake.calls) == 1
    assert not base._retryable(_api_error(400)) and base._retryable(_api_error(429))


def test_pdf_rendering_is_serialised():
    """PDFium crashes the process when two threads render at once."""
    import threading

    assert isinstance(jsl_scan._PDFIUM_LOCK, type(threading.Lock()))


# ── routing ────────────────────────────────────────────────────────────────
def test_format_routes_mount_before_permit_detail():
    from app.main import app

    paths = [getattr(r, "path", "") for r in app.routes]
    assert paths.index("/api/ptw/formats/for-plant") < paths.index("/api/ptw/{permit_id}")
    assert "/api/ptw/{permit_id}/form" in paths


# ── service: database times vs times typed on the form ─────────────────────
# Permit columns are TIMESTAMP(3) holding UTC and come back without an offset.
# Times typed on the form are plant-local strings. Mixing the two used to raise
# "can't compare offset-naive and offset-aware datetimes" (the permit page lost the
# JSL panel and the Issuer's approval failed) or shift times by 5½ hours.

def test_db_times_are_utc_and_typed_times_are_plant_time():
    from app.services.ptw_formats import service as fmt

    db_value = datetime(2026, 12, 3, 3, 30)                      # what Postgres returns for 09:00 IST
    assert fmt._db(db_value) == datetime(2026, 12, 3, 9, 0, tzinfo=IST)
    assert fmt.parse_dt("2026-12-03T09:00") == datetime(2026, 12, 3, 9, 0, tzinfo=IST)
    assert fmt._iso(db_value) == "2026-12-03T03:30:00+00:00"   # an offset, so the browser shows 09:00
    assert fmt._iso(T0) == T0.isoformat()
    assert fmt._db(None) is None and fmt._iso(None) is None


async def test_certification_check_accepts_database_times(monkeypatch):
    from types import SimpleNamespace

    from app.services.ptw_formats import service as fmt

    rec = _record(["HOT_WORK"])
    row = SimpleNamespace(formatCode=jsl_cwp.FORMAT_CODE, formatVersion=jsl_cwp.VERSION,
                          data={**rec, "originalValidTo": "2026-12-03T17:00:00+05:30"})

    async def load_record(db, permit_id):
        return row

    monkeypatch.setattr(fmt, "load_record", load_record)
    permit = SimpleNamespace(id="p1", validFrom=datetime(2026, 12, 3, 3, 30), validTo=datetime(2026, 12, 3, 11, 30),
                             specificLocation="HRD Roughing Mill", location=None,
                             scopeOfWork="Welding repair of the guard bracket")
    assert await fmt.format_certification_blocker(None, permit) is None

    permit.validTo = datetime(2026, 12, 3, 13, 30)   # 19:00 IST, original To missing: 10 h > 8 h
    row.data = rec
    msg = await fmt.format_certification_blocker(None, permit)
    assert msg and "at most 8 hrs" in msg


def test_every_workflow_call_passes_the_session():
    """workflow_engine.initiate / initiate_at take the session first; the paper import once left it out."""
    import ast
    import inspect

    from app.services.ptw_formats import service as fmt

    calls = [n for n in ast.walk(ast.parse(inspect.getsource(fmt)))
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and isinstance(n.func.value, ast.Name) and n.func.value.id == "workflow_engine"
             and n.func.attr in ("initiate", "initiate_at")]
    assert len(calls) >= 2
    for c in calls:
        assert c.args and isinstance(c.args[0], ast.Name) and c.args[0].id == "db", ast.unparse(c)


def test_gas_readings_take_their_date_from_the_permit():
    from app.services.ptw_formats import service as fmt

    rows = [{"at": "2026-12-24T08:30"}, {"at": "2026-12-04T13:10"}, {"at": None}]
    fmt.rebase_gas_dates(rows, datetime(2026, 12, 4, 9, 0, tzinfo=IST))
    assert [r["at"] for r in rows] == ["2026-12-04T08:30", "2026-12-04T13:10", None]

    night = [{"at": "2026-12-04T21:40"}, {"at": "2026-12-04T02:15"}]   # permit 22:00 -> 06:00
    fmt.rebase_gas_dates(night, datetime(2026, 12, 4, 22, 0, tzinfo=IST))
    assert [r["at"] for r in night] == ["2026-12-04T21:40", "2026-12-05T02:15"]

    fmt.rebase_gas_dates(rows, None)   # no From yet: left alone


def test_suggest_area_from_the_written_location():
    areas = [("1", "HRD - Reheating Furnace"), ("2", "HRD - Roughing Mill"), ("3", "HRD - Finishing Mill"),
             ("4", "CRD - Annealing & Pickling Line"), ("5", "CRD - Cold Rolling Mill")]
    assert jsl_scan.suggest_area("HRD Finishing Bay - EOT Crane No. 4 (30 T)", "HRD", areas)[0] == "3"
    assert jsl_scan.suggest_area("CRD Pickling Line - Rinse Tank RT-3", "CRD", areas)[0] == "4"
    assert jsl_scan.suggest_area("HRM Steckel Mill - roughing stand", "HRD", areas)[0] == "2"
    # Only generic words in common, or nothing at all: no guess.
    assert jsl_scan.suggest_area("Mill Stand 2", "HRD", areas) == (None, None, 0.0)
    assert jsl_scan.suggest_area("Admin block", None, areas) == (None, None, 0.0)
    # In the review: suggested, flagged for a check.
    front = jsl_scan.normalise_front(_front_raw(location={"v": "HRD Finishing Bay, crane 4", "c": 0.9}))
    m = base.Masters(plant_id="p", plant_name="x", areas=areas, departments=[], contractors=[], users=[],
                     current_user_id="u")
    r = jsl_scan.build_review(front, jsl_scan.normalise_back({}), m)
    assert r["areaId"] == "3" and r["fields"]["area"]["status"] == "low"
    assert "HRD - Finishing Mill" in r["fields"]["area"]["note"]


def test_flagged_counts_only_blocks_on_the_form():
    """Blank blocks of work not ticked come back with confidence 0: not 'items to check'."""
    front = jsl_scan.normalise_front(_front_raw(workTypes={"v": ["HOT_WORK"], "c": 0.95}))
    back = jsl_scan.normalise_back({"isBackSide": True, "answers": {"A1": "D", "B1": "D"},
                                    "blockConfidence": {"A": 0.95, "B": 0.95, "C": 0, "D": 0, "E": 0}})
    r = jsl_scan.build_review(front, back, _masters())
    assert r["blockConfidence"] == {"A": 0.95, "B": 0.95}
    assert r["flagged"] == sum(1 for f in r["fields"].values() if f["status"] in ("low", "unreadable", "unresolved"))


# ── a permit that still needs activating cannot start with its validity over ──
def test_validity_issue_digital_past_is_blocking_error():
    now = T0 + timedelta(hours=10)
    vi = jsl_cwp.validity_issue(T0 + timedelta(hours=8), now, stage="DIGITAL")
    assert vi and vi.severity == "error" and vi.blocking
    assert "03 Dec 2026 17:00" in vi.message          # IST, not UTC
    assert vi.as_dict()["blocking"] is True


def test_validity_issue_paper_lapsed_is_recorded_not_refused():
    # Nothing is approved in the tool for a paper permit, so a lapsed one is recorded (and shows
    # as expired until it is closed from the paper), never refused.
    vi = jsl_cwp.validity_issue(T0 + timedelta(hours=8), T0 + timedelta(days=2), stage="ACTIVE")
    assert vi and vi.severity == "warning" and not vi.blocking and "closed from the paper" in vi.message


def test_validity_issue_short_window_warns():
    vi = jsl_cwp.validity_issue(T0 + timedelta(minutes=30), T0, stage="DIGITAL")
    assert vi and vi.severity == "warning" and not vi.blocking
    assert "blocking" not in vi.as_dict()


def test_validity_issue_paper_finished_stages_are_fine():
    later = T0 + timedelta(days=3)
    for stage in ("WORK_COMPLETED", "HANDBACK", "CLOSED"):
        assert jsl_cwp.validity_issue(T0 + timedelta(hours=8), later, stage=stage) is None
    vi = jsl_cwp.validity_issue(T0 + timedelta(hours=8), later, stage="ACTIVE")
    assert vi and vi.severity == "warning"
    assert jsl_cwp.validity_issue(T0 + timedelta(hours=8), T0, stage="DIGITAL") is None
    assert jsl_cwp.validity_issue(None, T0) is None
    assert jsl_cwp.validity_issue(datetime(2026, 12, 3, 9, 0), T0 + timedelta(days=1)) is None  # naive: not judged


def test_activation_gate_message_is_local_time():
    from app.services import ptw_activation_gate as gate
    assert gate._local_text(datetime(2026, 12, 4, 14, 30, tzinfo=timezone.utc)) == "04 Dec 2026 20:00 IST"


def test_paper_serial_key_ignores_zeros_and_case():
    from app.services.ptw_formats import service as svc
    assert svc._serial_key("0458") == svc._serial_key("458") == svc._serial_key(" 458 ") == "458"
    assert svc._serial_key("A-12") == "a-12"
    assert svc._serial_key("000") == "0"
    assert svc._serial_key("") is None and svc._serial_key(None) is None


def test_scanned_text_uses_plain_hyphens():
    assert jsl_scan._plain_dashes("CRD Pickling Line – Rinse Tank RT-3") == "CRD Pickling Line - Rinse Tank RT-3"
    assert jsl_scan._plain_dashes(None) is None


def test_extension_and_resume_treat_stored_times_as_utc():
    """Stored times come back zone-less. Copied as is into a timezone-aware column (asyncpg reads a
    naive value as the server's local time) or compared with .timestamp(), they shifted by the
    server's offset: on an IST server an approved extension moved the permit's end 5.5 h EARLY."""
    import inspect

    from app.routers import ptw, ptw_active

    decide = inspect.getsource(ptw_active.decide_extension)
    assert "permit.validTo = ext.newValidTo" not in decide
    assert "replace(tzinfo=timezone.utc)" in decide
    resume = inspect.getsource(ptw.resume_permit)
    assert "permit.validTo.timestamp()" not in resume


# ── closing a paper permit from the closed paper ───────────────────────────
def _all_items(**over):
    items = {c: "DONE" for c in jsl_cwp.CLOSURE_ITEM_CODES}
    items.update(over)
    return items


def test_paper_closure_check_needs_every_signature_and_tick():
    sigs = _sig("receiver", "issuer", "areaIncharge", "closureReceiver", "closureIssuer", "closureAreaIncharge")
    ok = jsl_cwp.paper_closure_check(sigs, _all_items(), has_loto=True)
    assert ok["complete"] and ok["outcome"] == "COMPLETED" and ok["missing"] == []
    no_aic = jsl_cwp.paper_closure_check(_sig("receiver", "issuer", "areaIncharge", "closureReceiver", "closureIssuer"),
                                         _all_items(), has_loto=True)
    assert not no_aic["complete"] and no_aic["missing"] == ["Closure: Area In-charge"]
    no_tick = jsl_cwp.paper_closure_check(sigs, _all_items(HOUSEKEEPING=None), has_loto=False)
    assert no_tick["missing"] == ["Housekeeping done"]
    # NA only where the paper allows it: LOTO cannot be NA when isolations were taken.
    assert jsl_cwp.paper_closure_check(sigs, _all_items(LOTO_REMOVED="NA"), has_loto=True)["missing"] == ["LOTO removed"]
    # A permit made on the draft keeps the draft's wording.
    assert jsl_cwp.paper_closure_check(sigs, _all_items(LOTO_REMOVED="NA"), has_loto=True, version=1)["missing"] == [
        "LOTO removed / re-energised by authorised person"]
    assert jsl_cwp.paper_closure_check(sigs, _all_items(LOTO_REMOVED="NA"), has_loto=False)["complete"]
    part = jsl_cwp.paper_closure_check(sigs, _all_items(JOB_COMPLETED="NA"), has_loto=False)
    assert part["complete"] and part["outcome"] == "PARTIALLY_COMPLETED"
    decl = jsl_cwp.paper_closure_check(_sig("closureReceiver", "closureIssuer", "closureAreaIncharge"), _all_items(),
                                       has_loto=False)
    assert decl["missing"] == ["Declaration: Permit Receiver", "Declaration: Permit Issuer", "Declaration: Area In-charge"]


def test_closure_review_counts_signatures_given_in_the_tool():
    # A paper permit digitised before 2026-12-07 may have been approved in the tool: the
    # issuer's and area in-charge's approvals count, the paper need not carry them again.
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from app.services.ptw_formats import service as svc
    t = datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc)
    permit = SimpleNamespace(workCompletedById=None, workCompletedAt=None, siteVerifiedById=None, siteVerifiedAt=None)
    held = {"receiver": {"at": "2026-12-04T07:40"}}
    svc._merge_tool_signatures(held, permit, [SimpleNamespace(step="ISSUER", approverId="u2", decidedAt=t),
                                              SimpleNamespace(step=svc.AREA_STEP, approverId="u3", decidedAt=t)],
                               {"u2": "Anil", "u3": "Sunil"})
    assert held["issuer"]["source"] == "DIGITAL" and held["areaIncharge"]["name"] == "Sunil"
    row = SimpleNamespace(paperSerialNo="0458", formatVersion=1,
                          data={"signatures": {"receiver": {"at": "2026-12-04T07:40"}}})
    review = {"paperSerialNo": "0458", "closure": {"items": _all_items()}, "signatures": {
        "receiver": {"signed": True}, "issuer": {"signed": False}, "areaIncharge": {"signed": False},
        "closureReceiver": {"signed": True}, "closureIssuer": {"signed": True}, "closureAreaIncharge": {"signed": True}}}
    assert not svc.closure_review(SimpleNamespace(), row, review)["check"]["complete"]   # paper record only
    out = svc.closure_review(SimpleNamespace(), row, review, held)
    assert out["check"]["complete"] and out["signatures"]["issuer"]["fromPermit"]


def test_closure_review_merges_the_permit_and_checks_the_paper_number():
    from types import SimpleNamespace

    from app.services.ptw_formats import service as svc
    row = SimpleNamespace(paperSerialNo="0461", formatVersion=1, data={
        "loto": {"rows": [{"control": "x"}]},
        "signatures": {"receiver": {"at": "2026-12-04T07:40", "writtenName": "Rakesh"},
                       "issuer": {"at": "2026-12-04T07:55"}, "areaIncharge": {"at": "2026-12-04T08:00"}}})
    review = {"paperSerialNo": "461", "closure": {"items": _all_items()}, "signatures": {
        "receiver": {"signed": False}, "issuer": {"signed": False}, "areaIncharge": {"signed": False},
        "closureReceiver": {"signed": True, "at": "2026-12-04T17:40"}, "closureIssuer": {"signed": True},
        "closureAreaIncharge": {"signed": True, "at": "2026-12-04T17:55", "writtenName": "Sunil"}}}
    out = svc.closure_review(SimpleNamespace(), row, review)
    assert out["check"]["complete"] and out["warnings"] == []           # 461 is 0461
    assert out["signatures"]["receiver"]["fromPermit"] and out["signatures"]["closureAreaIncharge"]["at"] == "2026-12-04T17:55"
    out = svc.closure_review(SimpleNamespace(), row, {**review, "paperSerialNo": "0462"})
    assert any("no. 0462" in w for w in out["warnings"])


def test_duplicate_of_an_open_permit_points_to_closing_it():
    from types import SimpleNamespace

    from app.models.permit import PermitStatus
    from app.services.ptw_formats import service as fmt

    open_dup = SimpleNamespace(number="PTW-JSL-HSR-00005", status=PermitStatus.ACTIVE)
    assert "close it there with this closed paper" in fmt.duplicate_message("0504", open_dup, closed_paper=True)
    assert "already digitised" in fmt.duplicate_message("0504", open_dup)
    closed_dup = SimpleNamespace(number="PTW-JSL-HSR-00006", status=PermitStatus.CLOSED)
    assert "already recorded as PTW-JSL-HSR-00006, closed" in fmt.duplicate_message("0509", closed_dup, closed_paper=True)
    assert "cancel" not in fmt.duplicate_message("0509", closed_dup)



# ── the final form (version 2, client 2026-12-09) against the draft (version 1) ──────────────
def test_final_form_back_side_as_printed():
    """Line counts and ★ lines of every block, as on the client's final form."""
    want = {"A": (11, []), "B": (9, [1, 2, 3, 4, 5, 6]), "C": (12, [1, 2, 3, 7, 8]), "D": (9, [1, 2, 3, 4, 5]),
            "E": (14, list(range(1, 10))), "F": (10, [1, 2, 3, 4, 5]), "G": (9, [1, 2, 3, 4, 5]),
            "H": (5, [4]), "I": (5, [1])}
    for b in jsl_cwp.BLOCKS:
        n, stars = want[b["code"]]
        assert len(b["items"]) == n, b["code"]
        assert [int(i["code"][1:]) for i in b["items"] if i["critical"]] == stars, b["code"]
        assert not any(i["validate"] for i in b["items"])  # no "JSL to validate" lines on the final form
    assert [len(b["items"]) for b in jsl_cwp.BLOCKS_V1] == [11, 8, 9, 8, 10, 8, 8, 4, 4]
    # Every draft line code still exists on the final form (so a draft record never loses a line).
    for old, new in zip(jsl_cwp.BLOCKS_V1, jsl_cwp.BLOCKS):
        assert {i["code"] for i in old["items"]} <= {i["code"] for i in new["items"]}


def test_definition_per_version():
    d2 = jsl_cwp.definition("JSL-HSR", "x")
    assert d2["version"] == 2 and d2["header"]["title"] == "COMMON WORK PERMIT (Ref.- IS 17893:2023)"
    assert d2["header"]["copies"] == "Copies: Original – Field Copy, Duplicate – Book Copy"
    assert d2["shifts"] == ["GENERAL", "A", "B", "C"] and d2["shiftLabels"]["GENERAL"] == "General"
    assert d2["hasDepartment"] and d2["hasContractor"] and d2["signatoryDepartments"]
    assert len(d2["handoverRules"]) == 6 and len(d2["importantNotes"]) == 2
    assert "Radiation Safety Officer" in d2["importantNotes"][0]
    assert d2["safetyChecks"][12]["text"].startswith("All applicable energy sources")
    assert d2["declaration"].startswith("I hereby confirm that I have read and understood this Work Permit")
    assert d2["lotoConfirmation"].startswith("I hereby confirm that the identified energy sources")
    assert "[JSL to validate]" not in d2["gasLimitsNote"]
    assert [c["text"] for c in d2["closureItems"]][-2:] == ["LOTO removed", "Final inspection done"]
    d1 = jsl_cwp.definition("JSL-HSR", "x", version=1)
    assert d1["version"] == 1 and d1["header"]["title"] == "COMMON WORK PERMIT (As per IS 17893:2023)"
    assert d1["shifts"] == ["A", "B", "C"] and not d1["hasDepartment"] and d1["handoverRules"] == []
    assert d1["safetyChecks"][10]["text"].startswith("Have all legal & other requirements")
    assert len(d1["blocks"][1]["items"]) == 8
    nw = jsl_cwp.definition("NW", "Meridian North Works", version=1)
    assert nw["header"]["organisation"] == "Meridian North Works" and nw["header"]["title"] == d1["header"]["title"]
    assert jsl_cwp.definition(version=99)["version"] == 2  # unknown → the current paper
    json.dumps(d1, ensure_ascii=False)
    json.dumps(d2, ensure_ascii=False)


def test_check_roles_by_version():
    assert jsl_cwp.check_code(jsl_cwp.SAFETY_CHECKS, "GAS") == "S11"
    assert jsl_cwp.check_code(jsl_cwp.SAFETY_CHECKS, "BACK_SIDE") == "S12"
    assert jsl_cwp.check_code(jsl_cwp.SAFETY_CHECKS, "LOTO") == "S13"
    assert jsl_cwp.check_code(jsl_cwp.SAFETY_CHECKS_V1, "GAS") == "S12"
    assert jsl_cwp.check_code(jsl_cwp.SAFETY_CHECKS_V1, "BACK_SIDE") == "S13"
    assert jsl_cwp.check_code(jsl_cwp.SAFETY_CHECKS_V1, "LOTO") is None


@pytest.mark.parametrize("printed,draft", [
    ("All applicable energy sources have been identified, isolated", False),
    ("Checklist on the BACK side completed for every", True),
    ("Check list on the back side completed", True),
    ("", False), (None, False)])
def test_draft_layout(printed, draft):
    assert jsl_scan.draft_layout(printed) is draft


def test_scanner_prompts_name_the_final_forms_lines():
    assert "All applicable energy sources have been identified" in jsl_scan.FRONT_SYSTEM
    assert "legal & other requirements" not in jsl_scan.FRONT_SYSTEM
    assert "GENERAL|A|B|C" in jsl_scan.FRONT_SYSTEM and "Contractor / Agency" in jsl_scan.FRONT_SYSTEM
    assert "printedCheck13" in jsl_scan.FRONT_SYSTEM
    # the LOTO sheet tick printed under line 13 is not line 13's answer (misread on a test paper, 09/12/2026)
    assert "never line 13's answer" in jsl_scan.FRONT_SYSTEM
    assert "E14=Electrical equipment checked" in jsl_scan.BACK_SYSTEM and "B9=Fire detectors" in jsl_scan.BACK_SYSTEM


def test_build_review_reads_the_final_forms_new_lines():
    raw = _front_raw(shift={"v": "General", "c": 0.9}, department={"v": "Maintenance", "c": 0.9},
                     contractor={"v": "Shree Ram Engg Works", "c": 0.8},
                     printedCheck13="All applicable energy sources have been identified, isolated and locked")
    raw["declaration"]["issuer"]["department"] = "Utilities"
    raw["persons"] = [{"name": "Ramesh Kumar", "signed": True, "htFit": True, "c": 0.9}]
    raw["handover"] = [{"date": "03/12/2026", "timeFrom": "17:00", "timeTo": "19:00", "receiverName": "Anil Sharma",
                        "receiverSigned": True, "issuerName": "B. Singh", "issuerSigned": False}]
    front = jsl_scan.normalise_front(raw)
    assert front["draftForm"] is False and front["shift"] == "GENERAL"
    back = jsl_scan.normalise_back({"isBackSide": True, "answers": {"A1": "D"}, "allBlocksCompleted": True,
                                    "verified": {"receiver": {"name": "Anil Sharma", "signed": True},
                                                 "gasTester": {"name": "Gas Tester", "signed": True}}})
    m = _masters()
    m.departments = [("d1", "Maintenance"), ("d2", "Utilities")]
    m.contractors = [("c1", "Shree Ram Engineering Works Pvt Ltd")]
    r = jsl_scan.build_review(front, back, m)
    assert r["record"]["shift"] == "GENERAL"
    assert r["record"]["department"] == "Maintenance" and r["departmentId"] == "d1"
    # Not close enough to a registered contractor: kept as written, not linked.
    assert r["record"]["contractorAgency"] == "Shree Ram Engg Works" and r["contractorCompanyId"] is None
    assert r["fields"]["contractor"]["linkedId"] is None and "Kept as written" in r["fields"]["contractor"]["note"]
    assert r["signatures"]["issuer"]["department"] == "Utilities"
    assert r["record"]["persons"][0]["signed"] is True
    assert r["handover"][0]["receiverSigned"] is True and r["handover"][0]["issuerSigned"] is False
    assert r["record"]["allBlocksCompleted"] is True
    assert r["signatures"]["checklistReceiver"] == {"signed": True, "at": None, "writtenName": "Anil Sharma"}
    assert r["signatures"]["checklistGasTester"]["signed"] is True
    assert r["signatures"]["checklistIssuer"]["signed"] is False
    rec = jsl_cwp.clean_record(r["record"])
    assert rec["department"] == "Maintenance" and rec["persons"][0]["signed"] is True and rec["allBlocksCompleted"]


def test_build_review_without_a_back_side_leaves_the_completed_tick_unknown():
    r = jsl_scan.build_review(jsl_scan.normalise_front(_front_raw()), jsl_scan.normalise_back({}), _masters())
    assert r["record"]["allBlocksCompleted"] is None


def test_a_location_no_area_matches_goes_under_location_not_specified():
    areas = [("1", "HRM / Steckel Mill"), ("2", "CRD / Z Mill Section")]
    front = jsl_scan.normalise_front(_front_raw(location={"v": "Admin block canteen", "c": 0.9}))
    m = base.Masters(plant_id="p", plant_name="x", areas=areas, departments=[], contractors=[], users=[],
                     current_user_id="u")
    r = jsl_scan.build_review(front, jsl_scan.normalise_back({}), m)
    assert r["areaId"] is None and r["fields"]["area"]["value"] is None
    assert r["fields"]["area"]["status"] == "low"   # not blocking: flagged for a check
    assert jsl_scan.NOT_SPECIFIED in r["fields"]["area"]["note"]


# ── a misread date is settled from the other dates on the paper (0507, 2026-12-12) ──
def _dated(frm: str, to: str | None, *, signed: str = "11/12/2026", closed: str | None = "11/12/2026") -> dict:
    who = ("receiver", "issuer", "areaIncharge")
    return _front_raw(
        dateFrom={"v": frm, "c": 0.85}, dateTo={"v": to, "c": 0.85},
        timeFrom={"v": "12:30", "c": 0.85}, timeTo={"v": "17:30", "c": 0.85},
        declaration={k: {"name": f"N {k}", "signed": True, "at": f"{signed} 12:1{i}"} for i, k in enumerate(who)},
        closure={"items": {}, **({k: {"name": f"N {k}", "signed": True, "at": f"{closed} 12:5{i}"}
                                  for i, k in enumerate(who)} if closed else {})})


def _reviewed(raw: dict, today: str = "2026-12-12") -> dict:
    return jsl_scan.build_review(jsl_scan.normalise_front(raw), jsl_scan.normalise_back({}), _masters(), today=today)


def test_misread_start_date_is_corrected_from_the_signatures():
    r = _reviewed(_dated("21/12/2026", "21/12/2026"))
    assert r["validFrom"] == "2026-12-11T12:30" and r["validTo"] == "2026-12-11T17:30"
    # Never silent: both fields are flagged and the review says what was changed.
    assert r["fields"]["validFrom"]["value"] == "2026-12-11T12:30"
    assert r["fields"]["validFrom"]["status"] == "low" and "Read as 21/12/2026" in r["fields"]["validFrom"]["note"]
    assert r["fields"]["validTo"]["status"] == "low" and r["fields"]["validTo"]["text"] is None
    assert r["warnings"][0].startswith("Date corrected") and r["dateCorrection"] == r["warnings"][0]
    # The gas reading takes the corrected day too.
    assert r["record"]["gasLog"][0]["at"] == "2026-12-11T08:45"


def test_only_the_end_date_misread():
    r = _reviewed(_dated("11/12/2026", "17/12/2026", closed=None))
    assert r["validFrom"] == "2026-12-11T12:30" and r["validTo"] == "2026-12-11T17:30"


def test_night_shift_end_date_goes_to_the_next_day():
    raw = _dated("21/12/2026", "22/12/2026", closed="12/12/2026")
    raw["timeFrom"], raw["timeTo"] = {"v": "22:00", "c": 0.9}, {"v": "06:00", "c": 0.9}
    r = _reviewed(raw)
    assert r["validFrom"] == "2026-12-11T22:00" and r["validTo"] == "2026-12-12T06:00"


def test_one_misread_signature_date_is_corrected():
    raw = _dated("11/12/2026", "11/12/2026")
    raw["closure"]["issuer"]["at"] = "21/12/2026 12:52"
    r = _reviewed(raw)
    assert r["signatures"]["closureIssuer"]["at"] == "2026-12-11T12:52"
    assert "closure: Permit Issuer signature was read as 21/12/2026" in r["warnings"][0]


def test_dates_that_agree_or_are_really_different_are_left_alone():
    r = _reviewed(_dated("11/12/2026", "11/12/2026"))
    assert r["dateCorrection"] is None and r["fields"]["validFrom"]["status"] == "ok"
    assert r["fields"]["validFrom"]["text"] == "11/12/2026 12:30"
    # Signed the evening before: not a misread.
    raw = _dated("12/12/2026", "12/12/2026", closed=None)
    for i, box in enumerate(raw["declaration"].values()):
        box["at"] = f"11/12/2026 19:1{i}"
    r = _reviewed(raw)
    assert r["dateCorrection"] is None and r["validFrom"] == "2026-12-12T12:30"
    # Two digits apart: pointed out, not changed.
    r = _reviewed(_dated("25/12/2026", "25/12/2026", closed=None))
    assert r["validFrom"] == "2026-12-25T12:30" and r["fields"]["validFrom"]["status"] == "low"
    # One signature is not enough to overrule the date line.
    raw = _dated("21/12/2026", "21/12/2026", closed=None)
    raw["declaration"] = {"receiver": {"name": "A", "signed": True, "at": "11/12/2026 12:10"}}
    assert _reviewed(raw)["validFrom"] == "2026-12-21T12:30"


def test_a_permit_cannot_start_after_it_was_closed():
    sig = {"closureReceiver": {"signed": True, "at": "2026-12-11T12:50"}}
    start = datetime(2026, 12, 21, 12, 30, tzinfo=IST)
    issue = jsl_cwp.paper_dates_issue(start, sig)
    assert issue.blocking and "21/12/2026" in issue.message and "11/12/2026" in issue.message
    assert jsl_cwp.paper_dates_issue(datetime(2026, 12, 11, 12, 30, tzinfo=IST), sig) is None
    # The stored time is UTC: 01:00 IST on the 11th is still the 11th.
    assert jsl_cwp.paper_dates_issue(datetime(2026, 12, 10, 19, 30, tzinfo=timezone.utc), sig) is None
    # Signed long before the start: pointed out only.
    far = jsl_cwp.paper_dates_issue(start, {"receiver": {"signed": True, "at": "2026-12-11T12:10"}})
    assert far.severity == "warning" and not far.blocking
    assert jsl_cwp.paper_dates_issue(None, sig) is None and jsl_cwp.paper_dates_issue(start, {}) is None


# ── paper 12546 (2026-12-15): 14/12 read as 04/12 in every date on the page ──
def _front_12546(doc="14/12/2026", day="04/12/2026"):
    sig = {"name": "Anuj", "signed": True, "at": f"{day} 09:00"}
    return {"isPermit": True, "serialNo": {"v": "2 Sug", "c": 0.9}, "docDate": {"v": doc, "c": 0.9},
            "unit": {"v": "HRD", "c": 0.9}, "workTypes": {"v": ["COLD_WORK"], "c": 0.9},
            "dateFrom": {"v": day, "c": 0.8}, "dateTo": {"v": day, "c": 0.8},
            "timeFrom": {"v": "09:00", "c": 0.9}, "timeTo": {"v": "17:00", "c": 0.9},
            "shift": {"v": "GENERAL", "c": 0.9}, "location": {"v": "CU-NI", "c": 0.9},
            "workDescription": {"v": "Maintenance of Equipment", "c": 0.9},
            "loto": {"confirm": {"signed": True, "at": f"{day} 08:30"}},
            "declaration": {"receiver": {**sig, "name": "Ravi"}, "issuer": sig, "areaIncharge": {**sig, "name": "Avinash"}}}


def test_the_header_date_shows_a_date_misread_the_same_way_everywhere():
    front = jsl_scan.normalise_front(_front_12546())
    assert front["docDate"] == "2026-12-14"
    review = jsl_scan.build_review(front, jsl_scan.normalise_back({}), _masters(), today="2026-12-15")
    # Never "corrected" to agree with the other dates: it is the one that shows the misread.
    assert review["record"]["docDate"] == "2026-12-14" and review["validFrom"] == "2026-12-04T09:00"
    assert review["fields"]["validFrom"]["status"] == "low" and "14/12/2026" in review["fields"]["validFrom"]["note"]
    assert review["fields"]["docDate"]["status"] == "low"
    assert "14/12/2026" in review["warnings"][0] and "04/12/2026" in review["warnings"][0]
    # Letters in the paper number are pointed out.
    assert review["fields"]["serialNo"]["status"] == "low"
    # Header and dates agree: nothing to say about it.
    ok = jsl_scan.build_review(jsl_scan.normalise_front(_front_12546(day="14/12/2026")), jsl_scan.normalise_back({}),
                               _masters(), today="2026-12-15")
    assert "Date at the top" not in " ".join(ok["warnings"]) and ok["fields"]["validFrom"]["status"] == "ok"


def test_a_from_date_days_old_is_pointed_out():
    review = jsl_scan.build_review(jsl_scan.normalise_front(_front_12546(doc=None, day="04/12/2026")),
                                   jsl_scan.normalise_back({}), _masters(), today="2026-12-15")
    assert review["fields"]["validFrom"]["note"] == "Check the date: 04/12/2026 is 11 days before today."


def test_header_date_issue_blocks_until_the_dates_are_checked():
    vf = datetime(2026, 12, 4, 9, 0, tzinfo=jsl_cwp.LOCAL_TZ)
    issue = jsl_cwp.header_date_issue(vf, "2026-12-14")
    assert issue.blocking and issue.code == "HEADER_DATE" and "14/12/2026" in issue.message
    checked = jsl_cwp.header_date_issue(vf, "2026-12-14", checked=True)
    assert not checked.blocking and checked.severity == "warning"
    assert jsl_cwp.header_date_issue(vf, "2026-12-04") is None
    assert jsl_cwp.header_date_issue(vf, "2026-12-05") is None  # a night shift starts the next day
    assert jsl_cwp.header_date_issue(vf, None) is None
    assert jsl_cwp.clean_record({"docDate": "2026-12-14"})["docDate"] == "2026-12-14"
    assert jsl_cwp.clean_record({"docDate": "14/12/2026"})["docDate"] is None


# ── paper 03 / PTW-JSL-HSR-00012 (2026-12-16): saved valid on 17/12/2025 ──
# The paper is dated 16/12/26 (top and From / To), 9 to 16 hrs; the signature boxes say "16/12 - 9:00 AM"
# with no year. The reader made up 2025 for them and the From followed.
def test_the_year_of_a_date():
    from datetime import date
    fixed = jsl_cwp.year_fixed
    assert fixed(date(2025, 12, 17), date(2026, 12, 16)) == date(2026, 12, 17)
    assert fixed(date(2027, 12, 16), date(2026, 12, 16)) == date(2026, 12, 16)
    assert fixed(date(2025, 12, 30), date(2027, 1, 2)) == date(2026, 12, 30)
    # An old paper keeps its date: only a date about a year away is a misread year.
    assert fixed(date(2026, 11, 10), date(2026, 12, 17)) is None
    assert fixed(date(2026, 3, 10), date(2026, 12, 17)) is None
    assert fixed(date(2026, 12, 30), date(2027, 1, 2)) is None  # December's paper read in January
    # Written with no year: the year that puts it nearest the permit's own date.
    year_for = jsl_cwp.year_for
    assert year_for(16, 12, date(2026, 12, 16)) == date(2026, 12, 16)
    assert year_for(31, 12, date(2027, 1, 2)) == date(2026, 12, 31)
    assert year_for(1, 1, date(2026, 12, 31)) == date(2027, 1, 1)


@pytest.mark.parametrize("raw,want", [("16/12", "--12-16"), ("16.12", "--12-16"), ("5-1", "--01-05"),
                                      ("29/02", "--02-29"), ("31/02", None), ("16/13", None)])
def test_scan_date_written_without_a_year(raw, want):
    assert jsl_scan._date(raw) == want


@pytest.mark.parametrize("raw,want", [("16/12 - 9:00 AM", "--12-16T09:00"), ("16/12 4:00 PM", "--12-16T16:00"),
                                      ("16/12/26 09:00", "2026-12-16T09:00"), ("16/12/2026", "2026-12-16T00:00"),
                                      ("16/12 09:10", "--12-16T09:10")])
def test_signature_date_and_time(raw, want):
    assert jsl_scan._signed_dt(raw) == want


def _paper03(frm: str = "16/12/26", to: str | None = "16/12/26", *, signed=("16/12 09:00", "16/12 09:10", "16/12 09:00"),
             doc: str | None = "16/12/26") -> dict:
    who = ("receiver", "issuer", "areaIncharge")
    return _front_raw(
        serialNo={"v": "03", "c": 0.9}, docDate={"v": doc, "c": 0.8},
        dateFrom={"v": frm, "c": 0.8}, dateTo={"v": to, "c": 0.8},
        timeFrom={"v": "09:00", "c": 0.8}, timeTo={"v": "16:00", "c": 0.8},
        declaration={k: {"name": f"N {k}", "signed": True, "at": at} for k, at in zip(who, signed)},
        closure={"items": {}})


def test_paper03_signature_dates_without_a_year_take_the_permits_year():
    r = _reviewed(_paper03(), today="2026-12-16")
    assert (r["validFrom"], r["validTo"]) == ("2026-12-16T09:00", "2026-12-16T16:00")
    assert [r["signatures"][k]["at"] for k in ("receiver", "issuer", "areaIncharge")] == \
        ["2026-12-16T09:00", "2026-12-16T09:10", "2026-12-16T09:00"]
    assert r["record"]["docDate"] == "2026-12-16" and r["dateCorrection"] is None
    assert r["fields"]["validFrom"]["status"] == "ok"
    # The gas reading takes the permit's day.
    assert r["record"]["gasLog"][0]["at"] == "2026-12-16T08:45"


def test_paper03_as_the_live_reader_read_it():
    """From 17/12/2025, signatures 16/12/2025, no header Date: what was saved on 2026-12-16."""
    raw = _paper03("17/12/2025", "17/12/2025", doc=None,
                   signed=("16/12/2025 09:00", "16/12/2025 10:00", "16/12/2025 00:00"))
    r = _reviewed(raw, today="2026-12-16")
    assert (r["validFrom"], r["validTo"]) == ("2026-12-16T09:00", "2026-12-16T16:00")
    assert [r["signatures"][k]["at"] for k in ("receiver", "issuer", "areaIncharge")] == \
        ["2026-12-16T09:00", "2026-12-16T10:00", "2026-12-16T00:00"]
    # Never silent: what was read is on the field, and the review says both what and why.
    assert r["fields"]["validFrom"]["status"] == "low" and "Read as 17/12/2025" in r["fields"]["validFrom"]["note"]
    assert "signed on 16/12/2026 at 09:00" in r["fields"]["validFrom"]["note"]
    assert "Read as 17/12/2025" in r["fields"]["validTo"]["note"] and r["fields"]["validTo"]["text"] is None
    assert any(w.startswith("Year corrected") and "From was read as 17/12/2025" in w for w in r["warnings"])
    assert "Year corrected" in r["dateCorrection"]
    # Only the year made up for the signatures was read, a From of 2026: the year stays 2026.
    raw = _paper03("17/12/2026", "17/12/2026", doc=None, signed=("16/12/2025 09:00",) * 3)
    r = _reviewed(raw, today="2026-12-16")
    assert (r["validFrom"], r["validTo"]) == ("2026-12-16T09:00", "2026-12-16T16:00")


def test_an_older_paper_keeps_its_own_date():
    raw = _paper03("10/12/26", "10/12/26", doc="10/12/26", signed=("10/12 09:00", "10/12 09:10", "10/12 09:05"))
    r = _reviewed(raw, today="2026-12-17")
    assert (r["validFrom"], r["validTo"]) == ("2026-12-10T09:00", "2026-12-10T16:00")
    assert r["signatures"]["issuer"]["at"] == "2026-12-10T09:10" and r["dateCorrection"] is None
    assert r["fields"]["validFrom"]["note"] == "Check the date: 10/12/2026 is 7 days before today."
    # Written in December, read in January: still December's year.
    raw = _paper03("30/12", None, doc=None, signed=("30/12 08:50",) * 3)
    r = _reviewed(raw, today="2027-01-02")
    assert r["validFrom"] == "2026-12-30T09:00" and r["signatures"]["receiver"]["at"] == "2026-12-30T08:50"


def test_a_from_date_a_day_off_the_signatures_at_the_same_time():
    # The day before the signatures (15 read for 16): also the day misread.
    r = _reviewed(_paper03("15/12/26", "15/12/26"), today="2026-12-16")
    assert (r["validFrom"], r["validTo"]) == ("2026-12-16T09:00", "2026-12-16T16:00")
    assert "Read as 15/12/2026" in r["fields"]["validFrom"]["note"]
    # A night shift starts the evening it is signed and ends the next morning: left alone.
    raw = _paper03("16/12/26", "17/12/26", signed=("16/12 21:45", "16/12 21:50", "16/12 21:50"))
    raw["timeFrom"], raw["timeTo"] = {"v": "22:00", "c": 0.9}, {"v": "06:00", "c": 0.9}
    r = _reviewed(raw, today="2026-12-17")
    assert (r["validFrom"], r["validTo"]) == ("2026-12-16T22:00", "2026-12-17T06:00") and r["dateCorrection"] is None
    # Signed the evening before an early start: left alone.
    raw = _paper03("17/12/26", "17/12/26", doc="16/12/26", signed=("16/12 20:00", "16/12 20:10", "16/12 20:05"))
    raw["timeFrom"] = {"v": "06:00", "c": 0.9}
    r = _reviewed(raw, today="2026-12-17")
    assert r["validFrom"] == "2026-12-17T06:00" and r["dateCorrection"] is None
    # Only a date in the signature boxes (no time): nothing to judge by, left alone.
    r = _reviewed(_paper03("17/12/26", "17/12/26", doc=None, signed=("16/12",) * 3), today="2026-12-17")
    assert r["validFrom"] == "2026-12-17T09:00"
