"""How much of a scanned paper permit was entered by hand, and signatories with no user account."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone

import pytest

from app.services.ptw_formats import ocr_accuracy as oa


def _form() -> dict:
    """The form as the scan filled it (the import body)."""
    return {
        "paperSerialNo": "0508", "validFrom": "2026-12-11T09:00", "validTo": "2026-12-11T17:00",
        "location": "Steckel Mill bay 2", "workDescription": "Replace the LT brake liners", "areaId": "a1",
        "record": {
            "workTypes": ["HOT_WORK"], "unit": "HRD", "shift": "A", "department": "HRM", "contractorAgency": None,
            "safetyChecks": {"S1": {"answer": "YES", "detail": "HIRA-12"}, "S2": {"answer": "YES", "detail": None}},
            "loto": {"sheetAttached": "YES", "rows": [
                {"controlType": "ELECTRICAL", "control": "MCC 4", "lockNo": "L-118", "tagged": "Y", "remarks": None}]},
            "gasLog": [{"at": "2026-12-11T08:30", "o2": 20.9, "lel": 0, "toxicGas": "CO", "toxicPpm": 5, "toxicTlv": 25,
                        "testerName": "R. Singh", "phase": "BEFORE_ISSUE"}],
            "persons": [{"name": "Amit", "signed": True, "htFit": False, "userId": None},
                        {"name": "Bala", "signed": True, "htFit": False, "userId": None},
                        {"name": "Chetan", "signed": False, "htFit": False, "userId": None}],
            "backSide": {"A": {"A1": {"answer": "DONE", "remark": None}, "A2": {"answer": None, "remark": None}}},
            "otherPrecautions": None, "allBlocksCompleted": None,
        },
        "signatures": {"receiver": {"signed": True, "at": "2026-12-11T09:05", "writtenName": "Rakesh", "department": "HRM"},
                       "issuer": {"signed": False, "at": None, "writtenName": None}},
        "closure": {"items": {"JOB_COMPLETED": None}}, "handover": [],
    }


def test_nothing_changed_is_zero_by_hand():
    r = oa.compare(_form(), _form())
    assert r["mode"] == "scan" and r["byHand"] == 0 and r["pct"] == 0.0 and r["fields"] == []
    # Header and work 10, checks 3, LOTO 1 + 4, gas 6, persons 5, back side 1, signature 4. Blanks,
    # unticked boxes, the auto-filled TLV and the gas row's phase are not counted.
    assert r["total"] == 34


def test_filled_corrected_and_removed_are_told_apart():
    final = copy.deepcopy(_form())
    final["signatures"]["issuer"] = {"signed": True, "at": "2026-12-11T09:10", "writtenName": "Anil Verma"}  # 3 blank, filled
    final["validTo"] = "2026-12-11T18:00"                                                                     # corrected
    final["record"]["safetyChecks"]["S1"]["detail"] = None                                                    # removed
    final["areaId"] = "a2"                                                                                    # corrected
    base = oa.compare(_form(), _form())["total"]
    r = oa.compare(_form(), final, area_names={"a1": "HRM / Bay 1", "a2": "HRM / Steckel Mill"})
    assert (r["filled"], r["corrected"], r["removed"]) == (3, 2, 1) and r["byHand"] == 6
    assert r["total"] == base + 3 and r["pct"] == round(600 / r["total"], 1)
    by = {f["label"]: f for f in r["fields"]}
    assert by["Area"] == {"section": "Work description", "label": "Area", "kind": "corrected",
                          "read": "HRM / Bay 1", "entered": "HRM / Steckel Mill"}
    assert by["To date and time"]["read"] == "2026-12-11 17:00" and by["To date and time"]["entered"] == "2026-12-11 18:00"
    assert by["Declaration: Permit Issuer: name"]["kind"] == "filled"
    assert by["Check 1: written detail"]["kind"] == "removed"


def test_case_and_spacing_are_not_corrections():
    final = copy.deepcopy(_form())
    final["location"] = "  STECKEL mill  bay 2 "
    final["record"]["gasLog"][0]["lel"] = 0.0
    assert oa.compare(_form(), final)["byHand"] == 0


def test_removing_or_adding_a_row_does_not_disturb_the_others():
    final = copy.deepcopy(_form())
    del final["record"]["persons"][0]                       # Amit was not on the paper: name + signed
    r = oa.compare(_form(), final)
    assert r["removed"] == 2 and r["corrected"] == r["filled"] == 0

    final = copy.deepcopy(_form())
    final["record"]["persons"].insert(0, {"name": "Zubin", "signed": True, "htFit": False})
    r = oa.compare(_form(), final)
    assert r["filled"] == 2 and r["corrected"] == r["removed"] == 0

    final = copy.deepcopy(_form())                          # a misread name stays the same row
    final["record"]["persons"][1]["name"] = "Balaji"
    r = oa.compare(_form(), final)
    assert r["byHand"] == r["corrected"] == 1
    assert r["fields"][0]["read"] == "Bala" and r["fields"][0]["entered"] == "Balaji"


def test_typed_in_without_a_scan_is_all_by_hand():
    r = oa.compare(None, _form())
    assert r["mode"] == "typed" and r["pct"] == 100.0 and r["byHand"] == r["total"] == r["filled"]


def test_a_broken_body_is_still_compared():
    r = oa.compare({"record": "x", "signatures": [1]}, {"record": {"persons": "y", "gasLog": [1, None]}, "handover": {}})
    assert r["total"] == 0 and r["pct"] == 0.0


def test_stored_only_when_tracked():
    assert oa.stored(None) is None and oa.stored({"reader": {"read": True}}) is None
    assert oa.stored({"manual": None}) is None
    m = oa.compare(_form(), _form())
    assert oa.stored({"manual": m}) == m


def _row(i, manual, at):
    return {"id": i, "number": f"PTW-{i}", "paperSerialNo": i, "status": "ACTIVE", "digitisedBy": "Neha",
            "createdAt": at, "manual": manual}


def test_summary_rates_are_over_scanned_permits_only():
    now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)  # a Friday
    changed = copy.deepcopy(_form())
    changed["record"]["persons"][0]["name"] = "Amitabh"
    changed["record"]["persons"][2]["name"] = "Chetna"
    scan, clean, typed = oa.compare(_form(), changed), oa.compare(_form(), _form()), oa.compare(None, _form())
    out = oa.summarise([_row("1", scan, now), _row("2", clean, now - timedelta(days=7)), _row("3", typed, now),
                        _row("4", None, now)])
    s = out["summary"]
    assert (s["permits"], s["scanned"], s["typed"], s["notTracked"], s["untouched"]) == (4, 2, 1, 1, 1)
    assert s["byHand"] == 2 and s["fields"] == scan["total"] + clean["total"] and s["pct"] == round(200 / s["fields"], 1)
    assert [t["week"] for t in out["trend"]] == ["2026-11-30", "2026-12-07"] and out["trend"][0]["pct"] == 0.0
    top = out["topFields"][0]
    assert top["label"] == "Person: name" and top["count"] == 2 and top["permits"] == 1
    assert [p["mode"] for p in out["permits"]] == ["scan", "typed", None, "scan"]
    assert next(p for p in out["permits"] if p["id"] == "4")["pct"] is None


def test_summary_of_nothing():
    out = oa.summarise([])
    assert out["summary"]["pct"] is None and out["trend"] == [] and out["permits"] == []


# ── signatories as written ─────────────────────────────────────────────────
def test_signatories_come_from_the_paper_with_or_without_an_account():
    from app.services.ptw_formats import service as fmt

    sigs = {"receiver": {"writtenName": "  Ram   Singh "}, "issuer": {"writtenName": None},
            "closureIssuer": {"writtenName": "A. Verma"}, "checklistAreaIncharge": {"writtenName": "S. Yadav"}}
    got = fmt.written_signatories({"issuerId": "u-i"}, sigs)
    assert got == {"receiver": {"name": "Ram Singh", "userId": None}, "issuer": {"name": "A. Verma", "userId": "u-i"},
                   "areaIncharge": {"name": "S. Yadav", "userId": None}}


async def test_import_needs_names_not_accounts(monkeypatch):
    """The three people need no user account (client, 2026-12-12); a missing name is asked for."""
    from fastapi import HTTPException

    from app.services.ptw_formats import jsl_cwp
    from app.services.ptw_formats import service as fmt

    async def plant_format(db, plant_id):
        return jsl_cwp.FORMAT_CODE

    async def readiness(db):
        return {"ready": True}

    async def unit_required(db, plant_id):
        return False

    for name, fn in (("plant_format", plant_format), ("readiness", readiness), ("unit_required", unit_required)):
        monkeypatch.setattr(fmt, name, fn)

    class NoWrites:
        def __getattr__(self, name):
            raise AssertionError(f"db.{name} used")

    body = {"plantId": "p", "record": {"workTypes": ["COLD_WORK"]}, "validFrom": "2026-12-08T12:00",
            "validTo": "2026-12-08T15:00", "paperSerialNo": "", "location": "Bay 4",
            "workDescription": "Replace brake liners",
            "signatures": {"receiver": {"signed": True, "writtenName": "Ram Singh"},
                           "issuer": {"signed": True, "writtenName": "A. Verma"}}}
    with pytest.raises(HTTPException) as e:
        await fmt.import_paper(NoWrites(), None, body)
    assert e.value.status_code == 422 and "name of the Area In-charge" in e.value.detail

    body["signatures"]["areaIncharge"] = {"signed": True, "writtenName": "S. Yadav"}
    with pytest.raises(HTTPException) as e:       # past the people check: stops at the missing serial
        await fmt.import_paper(NoWrites(), None, body)
    assert "serial no." in e.value.detail["message"]

    body |= {"receiverId": "u1", "issuerId": "u1"}
    with pytest.raises(HTTPException) as e:
        await fmt.import_paper(NoWrites(), None, body)
    assert "three different people" in e.value.detail


async def test_paper_state_without_accounts_writes_no_approval():
    """No user approved it in the tool: the times are kept, the 'by' stays empty, and nobody is
    put down as the approver in their place."""
    from types import SimpleNamespace

    from app.models.permit import PermitStatus
    from app.services.ptw_formats import service as fmt

    added: list = []

    class Db:
        def add(self, row):
            added.append(row)

        async def execute(self, _stmt):
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []), scalar_one_or_none=lambda: None)

    start = datetime(2026, 12, 8, 6, 0, tzinfo=timezone.utc)

    def permit():
        blank = dict.fromkeys(("issuerApprovedAt", "precautionsCertifiedAt", "precautionsCertifiedById", "issuedAt", "issuedById",
                               "activatedAt", "activatedById", "workCompletedAt", "workCompletedById", "returnedAt", "returnedById",
                               "siteVerifiedAt", "siteVerifiedById", "closedAt", "closedById"))
        return SimpleNamespace(id="p1", validFrom=start, validTo=start + timedelta(hours=8), status=PermitStatus.DRAFT, **blank)

    p = permit()
    await fmt._apply_paper_state(Db(), p, "CLOSED", {}, {}, "on paper", "scanner", issuer_id=None, aic_id=None, receiver_id=None)
    assert p.status == PermitStatus.CLOSED and p.closedAt is not None and added == []
    assert (p.closedById, p.issuedById, p.activatedById, p.siteVerifiedById) == (None, None, None, None)

    p = permit()
    await fmt._apply_paper_state(Db(), p, "CLOSED", {}, {}, "on paper", "scanner", issuer_id="i", aic_id="a", receiver_id="r")
    assert [a.approverId for a in added] == ["i", "a", "a"] and p.closedById == "a"


@pytest.mark.parametrize(("read", "kept"), [
    ("0S08", "0508"), ("05O8", "0508"), ("O508", "0508"), ("O5OO", "0500"), ("O5O5", "0505"), ("0508", "0508"), ("1B2", "182"),
    ("HRD/1042", "HRD/1042"), ("T-901", "T-901"), ("12B", "12B"), ("S508", "S508"), ("0457-5iex", "0457-5iex"), ("", None), (None, None),
])
def test_a_digit_misread_as_a_letter_in_the_paper_number(read, kept):
    from app.services.ptw_formats import jsl_scan

    assert jsl_scan.clean_serial(read) == kept
