"""A paper permit is never stopped (client, 2026-12-16: "only pop up alerts, no breaker").

Digitising a scanned paper (import_paper) and closing it from the closed paper
(close_from_paper) record what the paper holds; every gap is a note on the permit.
The database is faked: these tests drive the real service functions end to end."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.models.permit import PermitStatus
from app.services.ptw_formats import jsl_cwp
from app.services.ptw_formats import service as fmt

IST = timezone(timedelta(minutes=330))
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


class _Result:
    def __init__(self, rows=()):
        self._rows = list(rows)

    def all(self):
        return self._rows

    def scalar_one_or_none(self):
        return None

    def scalars(self):
        return self


class FakeDb:
    def __init__(self):
        self.added = []

    async def execute(self, *_a, **_k):
        return _Result()

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        return None

    async def refresh(self, _obj):
        return None


def _paper_body(**over):
    body = {
        "plantId": "plant-nw", "record": {"workTypes": ["WORK_AT_HEIGHT"]},
        "validFrom": "2026-12-15T09:00", "validTo": "2026-12-15T17:00",
        "receiverId": None, "issuerId": None, "areaInchargeId": None, "paperSerialNo": "0512",
        "location": "Bay 3", "workDescription": "Replace brake liners on EOT crane 4",
        "signatures": {"receiver": {"signed": True, "writtenName": "Rakesh"},
                       "issuer": {"signed": True, "writtenName": "Anil"},
                       "areaIncharge": {"signed": True, "writtenName": "Sunil"}},
    }
    body.update(over)
    return body


@pytest.fixture
def importer(monkeypatch):
    """import_paper with every database helper faked; returns what was sent to create_permit_record."""
    import app.routers.ptw as ptw_router
    from app.services import workflow_engine

    seen: dict = {"dup": None}

    async def plant_format(db, plant_id):
        return jsl_cwp.FORMAT_CODE

    async def readiness(db):
        return {"ready": True}

    async def unit_required(db, plant_id):
        return False

    async def paper_duplicate(db, plant_id, serial, unit, vf):
        return seen["dup"]

    async def master_ids(db, plant_id, dep, con):
        return None, None

    async def shift_id(db, letter):
        return None

    async def create_permit_record(db, payload, user, opts):
        seen["payload"] = payload
        return SimpleNamespace(id="p1", number="PTW-NW-09001", type=payload.type, plantId=payload.plantId,
                               originatorId=user.id, issuerId=payload.issuerId, receiverId=payload.receiverId,
                               scopeOfWork=payload.scopeOfWork, status=PermitStatus.ACTIVE)

    async def entered_by_hand(db, plant_id, body, reader):
        return None

    async def add_gas_rows(*a, **k):
        return None

    async def apply_paper_state(db, permit, stage, sigs, items, comment, user_id, **k):
        seen["stage"], seen["sigs"] = stage, sigs

    async def initiate_at(db, **k):
        return None

    async def complete_on_paper(db, **k):
        return None

    for name, fn in (("plant_format", plant_format), ("readiness", readiness), ("unit_required", unit_required),
                     ("paper_duplicate", paper_duplicate), ("_master_ids", master_ids), ("_shift_id_for", shift_id),
                     ("_entered_by_hand", entered_by_hand), ("_add_gas_rows", add_gas_rows),
                     ("_apply_paper_state", apply_paper_state)):
        monkeypatch.setattr(fmt, name, fn)
    monkeypatch.setattr(ptw_router, "create_permit_record", create_permit_record)
    monkeypatch.setattr(fmt, "_utcnow", lambda: NOW)  # a paper's year is judged against the clock
    monkeypatch.setattr(workflow_engine, "initiate_at", initiate_at)
    monkeypatch.setattr(workflow_engine, "complete_on_paper", complete_on_paper)
    return seen


USER = SimpleNamespace(id="u-scan")


async def test_a_paper_with_every_gap_is_still_recorded(importer):
    """No serial, no dates, no names, a two-word description, an empty form: recorded, with notes."""
    db = FakeDb()
    body = _paper_body(paperSerialNo="", validFrom="", validTo=None, workDescription="Welding",
                       signatures={"receiver": {"signed": True, "at": "2026-12-15T08:40"}})
    out = await fmt.import_paper(db, USER, body)
    assert out["id"] == "p1" and out["stage"] == "ACTIVE"
    warnings = " | ".join(out["warnings"])
    assert fmt.SERIAL_MISSING in warnings
    assert "'From' date and time was not filled in; recorded as 15 Dec 2026 08:40" in warnings
    assert "'To' date and time was not filled in" in warnings
    assert "Welding (as written on the paper permit)" in warnings
    assert "name of the Permit Receiver and the Permit Issuer and the Area In-charge was not filled in" in warnings
    p = importer["payload"]
    assert p.scopeOfWork == "Welding (as written on the paper permit)"
    assert p.validTo - p.validFrom == timedelta(hours=fmt.PAPER_DEFAULT_HOURS)
    rec = next(a for a in db.added if type(a).__name__ == "PermitFormRecord")
    assert rec.data["people"]["issuer"]["name"] is None and rec.data["people"]["receiver"]["name"] is None
    assert rec.scanMeta["warnings"][:1] == out["warnings"][:1]


async def test_a_paper_already_in_the_system_is_recorded_with_a_note(importer):
    importer["dup"] = SimpleNamespace(number="PTW-NW-08888", status=PermitStatus.ACTIVE)
    out = await fmt.import_paper(FakeDb(), USER, _paper_body())
    assert any(w.startswith("Recorded although: Paper permit no. 0512 is already digitised as PTW-NW-08888")
               for w in out["warnings"])


async def test_dates_that_cannot_both_be_right_are_noted_not_refused(importer):
    """Closed before it starts, and a header Date 10 days off, not ticked as checked."""
    body = _paper_body(record={"workTypes": ["WORK_AT_HEIGHT"], "docDate": "2026-12-05"},
                       signatures={**_paper_body()["signatures"],
                                   "closureReceiver": {"signed": True, "at": "2026-12-14T17:00"}})
    out = await fmt.import_paper(FakeDb(), USER, body)
    assert out["stage"] == "CLOSED" and out["lateSubmitted"]
    joined = " | ".join(out["warnings"])
    assert "signed as closed on 14/12/2026" in joined and "Date at the top of the paper is 05/12/2026" in joined


async def test_one_account_in_two_roles_keeps_the_first_link(importer, monkeypatch):
    async def names(db, ids):
        return {"u-1": "Anil Sharma", "u-scan": "Scanner"}

    monkeypatch.setattr(fmt, "_user_names", names)
    out = await fmt.import_paper(FakeDb(), USER, _paper_body(receiverId="u-1", issuerId="u-1"))
    p = importer["payload"]
    assert p.receiverId == "u-1" and p.issuerId is None
    assert any("Permit Issuer was linked to the same user account" in w for w in out["warnings"])


async def test_a_closure_time_later_than_now_is_dropped_with_a_note(importer):
    later = (NOW + timedelta(hours=3)).astimezone(IST).strftime("%Y-%m-%dT%H:%M")
    body = _paper_body(signatures={**_paper_body()["signatures"],
                                   "closureAreaIncharge": {"signed": True, "at": later}})
    out = await fmt.import_paper(FakeDb(), USER, body)
    assert out["stage"] == "CLOSED"
    assert any("Closure: Area In-charge time on the paper" in w and "later than now" in w for w in out["warnings"])
    assert importer["sigs"]["closureAreaIncharge"]["at"] != later  # not recorded as written
    # What was sent stays as sent (the OCR Accuracy comparison reads it).
    assert body["signatures"]["closureAreaIncharge"]["at"] == later


def test_settle_paper_window():
    vf = datetime(2026, 12, 15, 22, 0, tzinfo=IST)
    # A night shift written on one date: To is the next morning.
    a, b, notes = fmt.settle_paper_window(vf, datetime(2026, 12, 15, 6, 0, tzinfo=IST), {}, NOW)
    assert (a, b) == (vf, datetime(2026, 12, 16, 6, 0, tzinfo=IST)) and "next day" in notes[0]
    # Same From and To: 8 hours.
    a, b, notes = fmt.settle_paper_window(vf, vf, {}, NOW)
    assert b - a == timedelta(hours=8) and "is not after 'From'" in notes[0]
    # Nothing written, no signature time: from now.
    a, b, notes = fmt.settle_paper_window(None, None, {}, NOW)
    assert a == NOW and b == NOW + timedelta(hours=8) and len(notes) == 2
    # Right as written: no notes.
    assert fmt.settle_paper_window(vf, vf + timedelta(hours=4), {}, NOW)[2] == []


def test_paper_work_description():
    assert fmt.paper_work_description("Replace the brake liners", "0512") == ("Replace the brake liners", None)
    text, note = fmt.paper_work_description("Welding", "0512")
    assert text == "Welding (as written on paper permit no. 0512)" and note
    assert fmt.paper_work_description("", None)[0] == "Work as written on the paper permit"
    assert len(fmt.paper_work_description("", None)[0]) >= 10


# ── closing from the closed paper ──────────────────────────────────────────
def _permit():
    vf = datetime(2026, 12, 15, 3, 30)  # as read back from the database: naive UTC
    return SimpleNamespace(
        id="p1", number="PTW-NW-09001", status=PermitStatus.ACTIVE, plantId="plant-nw",
        receiverId=None, issuerId="u-i", validFrom=vf, validTo=vf + timedelta(hours=8),
        issuerApprovedAt=vf, precautionsCertifiedAt=vf, precautionsCertifiedById="u-i", issuedAt=vf, issuedById=None,
        activatedAt=vf, activatedById=None, workCompletedAt=None, workCompletedById=None, returnedAt=None,
        returnedById=None, outcome=None, returnNotes=None, siteVerifiedAt=None, siteVerifiedById=None,
        siteVerificationChecklist=None, closedAt=None, closedById=None, closingRemark=None,
        executionState=None, closureType=None)


def _row():
    return SimpleNamespace(formatCode=jsl_cwp.FORMAT_CODE, source="PAPER_SCAN", paperSerialNo="0512",
                           formatVersion=jsl_cwp.VERSION, areaInchargeId="u-a", data={
                               "people": {"receiver": {"name": "Rakesh"}, "issuer": {"name": "Anil"},
                                          "areaIncharge": {"name": "Sunil"}},
                               "signatures": {k: {"name": "x", "at": "2026-12-15T09:00:00+00:00", "source": "PAPER"}
                                              for k in ("receiver", "issuer", "areaIncharge")}})


@pytest.fixture
def closer(monkeypatch):
    from app.services import workflow_engine

    async def held(db, permit, rec_row):
        return dict(rec_row.data["signatures"])

    async def names(db, ids):
        return {"u-scan": "Scanner"}

    async def complete_on_paper(db, **k):
        return None

    monkeypatch.setattr(fmt, "held_signatures", held)
    monkeypatch.setattr(fmt, "_user_names", names)
    monkeypatch.setattr(workflow_engine, "complete_on_paper", complete_on_paper)


async def test_closed_paper_missing_ticks_and_signatures_still_closes(closer):
    """Only the receiver's closure signed, no ticks, another paper number: closed, with notes, and
    no closure approval row for an Area In-charge who did not sign."""
    db, permit, row = FakeDb(), _permit(), _row()
    out = await fmt.close_from_paper(db, USER, permit, row, {
        "paperSerialNo": "0513", "closureItems": {},
        "signatures": {"closureReceiver": {"signed": True, "at": "2026-12-15T16:00", "writtenName": "Rakesh"},
                       "closureAreaIncharge": {"signed": False, "at": "2026-12-15T16:40"}}})
    assert out["status"] == "CLOSED" and permit.status == PermitStatus.CLOSED
    joined = " | ".join(out["warnings"])
    assert "Closed from paper no. 0513; this permit was digitised from no. 0512" in joined
    assert "Closed although the paper is missing" in joined and "Closure: Permit Issuer" in joined
    sigs = row.data["signatures"]
    assert "closureReceiver" in sigs and "closureIssuer" not in sigs and "closureAreaIncharge" not in sigs
    assert row.data["closedFromPaper"]["notes"] == out["warnings"]
    # The closure is dated by the time written in the Area In-charge's box, unsigned as it is.
    assert permit.closedAt == datetime(2026, 12, 15, 16, 40, tzinfo=IST)
    assert not [a for a in db.added if type(a).__name__ == "PermitApproval" and a.step == "CLOSURE"]
    assert permit.outcome is not None and permit.outcome.value == "PARTIALLY_COMPLETED"


async def test_complete_closed_paper_closes_with_no_notes(closer):
    db, permit, row = FakeDb(), _permit(), _row()
    items = {c["code"]: "DONE" for c in jsl_cwp.spec(jsl_cwp.VERSION)["closureItems"]}
    out = await fmt.close_from_paper(db, USER, permit, row, {
        "paperSerialNo": "512", "closureItems": items,
        "signatures": {k: {"signed": True, "at": "2026-12-15T16:30", "writtenName": "n"}
                       for k, _ in jsl_cwp.CLOSURE_SIGNATURE_KEYS}})
    assert out["warnings"] == [] and "notes" not in row.data["closedFromPaper"]
    assert [a.step for a in db.added if type(a).__name__ == "PermitApproval" and a.step == "CLOSURE"] == ["CLOSURE"]
    assert permit.outcome.value == "COMPLETED"


# ── paper 03 / PTW-JSL-HSR-00012 (2026-12-16): saved valid on 17/12/2025 ──
def test_settle_paper_year():
    vf, vt = datetime(2025, 12, 17, 9, 0, tzinfo=IST), datetime(2025, 12, 17, 16, 0, tzinfo=IST)
    sigs = {"receiver": {"signed": True, "at": "2026-12-16T09:00"}, "issuer": {"signed": True, "at": "2025-12-16T16:00"},
            "areaIncharge": {"signed": True, "at": "2025-12-16T00:00"}}
    a, b, notes = fmt.settle_paper_year(vf, vt, "2026-12-16", sigs, NOW)
    assert (a, b) == (datetime(2026, 12, 17, 9, 0, tzinfo=IST), datetime(2026, 12, 17, 16, 0, tzinfo=IST))
    assert sigs["issuer"]["at"] == "2026-12-16T16:00" and sigs["areaIncharge"]["at"] == "2026-12-16T00:00"
    assert sigs["receiver"]["at"] == "2026-12-16T09:00"  # right as it was: untouched
    assert len(notes) == 3 and "From date on the form was 17/12/2025" in notes[0]
    assert "the Date at the top of the paper (16/12/2026)" in notes[0]
    # No Date at the top: judged against today.
    a, _, notes = fmt.settle_paper_year(vf, vt, None, {}, NOW)
    assert a.year == 2026 and "today (16/12/2026)" in notes[0]
    # Only To a year off.
    a, b, notes = fmt.settle_paper_year(vt.replace(year=2026), vt, None, {}, NOW)
    assert b == datetime(2026, 12, 17, 16, 0, tzinfo=IST) and "To date" in notes[0]
    # An older paper keeps its date; blanks stay blank.
    old = datetime(2026, 11, 20, 9, 0, tzinfo=IST)
    assert fmt.settle_paper_year(old, old + timedelta(hours=7), "2026-11-20", {}, NOW) == (old, old + timedelta(hours=7), [])
    assert fmt.settle_paper_year(None, None, None, {"receiver": {"at": None}}, NOW) == (None, None, [])


async def test_a_permit_a_year_off_its_paper_is_recorded_in_the_papers_year(importer):
    body = _paper_body(record={"workTypes": ["HOT_WORK"], "docDate": "2026-12-16"},
                       validFrom="2025-12-16T09:00", validTo="2025-12-16T16:00",
                       signatures={"receiver": {"signed": True, "writtenName": "Siddharth", "at": "2025-12-16T09:00"},
                                   "issuer": {"signed": True, "writtenName": "Ganta Naresh", "at": "2025-12-16T09:10"},
                                   "areaIncharge": {"signed": True, "writtenName": "Nitin", "at": "2025-12-16T09:00"}})
    out = await fmt.import_paper(FakeDb(), USER, body)
    p = importer["payload"]
    assert (p.validFrom, p.validTo) == (datetime(2026, 12, 16, 9, 0, tzinfo=IST), datetime(2026, 12, 16, 16, 0, tzinfo=IST))
    assert any("From date on the form was 16/12/2025" in w for w in out["warnings"])
    assert not any("Date at the top of the paper is" in w for w in out["warnings"])  # From and the top Date agree now
    assert importer["sigs"]["issuer"]["at"].startswith("2026-12-16")
    assert body["validFrom"] == "2025-12-16T09:00"  # what was sent stays as sent (OCR Accuracy reads it)
