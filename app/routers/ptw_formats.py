"""Plant permit formats (JSL Hisar "Common Work Permit", IS 17893:2023).

  GET  /api/ptw/formats/plants               plant id → format, for plants that have one (PTW.READ)
  GET  /api/ptw/formats/for-plant?plantId=   which format the plant uses + the
                                             whole form definition + set-up state (PTW.READ)
  POST /api/ptw/formats/jsl/check            the form's rules on a draft; writes nothing (PTW.CREATE)
  POST /api/ptw/formats/jsl/permits          create the permit in the tool (PTW.CREATE)
  POST /api/ptw/formats/jsl/scan             photos / PDF of a filled paper permit →
                                             review payload; writes nothing (PTW.CREATE)
  POST /api/ptw/formats/jsl/import           the reviewed paper permit → a full digital
                                             permit, positioned where the paper's
                                             signatures put it (PTW.CREATE)
  GET  /api/ptw/formats/jsl/ocr-accuracy     per digitised permit, how much was typed or
                                             corrected by hand, and the plant's rate (PTW.READ)
  GET  /api/ptw/{permit_id}/form             the format record of one permit (PTW.READ)
  POST /api/ptw/{permit_id}/form/gas-tests   add a row to the gas-test log (PTW.UPDATE)

Plants without a format keep the ordinary wizard: `for-plant` answers
{"format": null} and every other route refuses with 400.

⚠ MOUNT ORDER: like ptw_cc, mount BEFORE "ptw" in app/main.py `_ROUTERS` so
`/api/ptw/formats/...` is never read as a permit id.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.core.deps import get_current_user
from app.models.user import User
from app.services import ptw_cc as cc_svc
from app.services import ptw_scan as scan_svc
from app.services.ai.anthropic_client import is_configured
from app.services.permissions import PermissionContext, can
from app.services.ptw_access import load_permit_or_403
from app.services.ptw_formats import get_format, jsl_cwp, jsl_scan
from app.services.ptw_formats import service as fmt

router = APIRouter(prefix="/api/ptw", tags=["ptw-formats"])
log = logging.getLogger("safeops360.ptw_formats")

READ, CREATE, UPDATE = "PTW.READ", "PTW.CREATE", "PTW.UPDATE"


async def _require(db: AsyncSession, user: User, perm: str, plant_id: str | None = None) -> None:
    res = await can(db, user.id, perm, PermissionContext(plant_id=plant_id))
    if not res.allowed:
        raise HTTPException(status.HTTP_403_FORBIDDEN, res.reason or "Access denied")


# ── definition ─────────────────────────────────────────────────────────────
@router.get("/formats/for-plant")
async def format_for_plant(
    plantId: str = Query(..., min_length=1, max_length=64),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await _require(db, user, READ, plantId)
    code = await fmt.plant_format(db, plantId)
    module = get_format(code)
    if module is None:
        return {"format": None}
    return {"format": code, "definition": await fmt.plant_definition(db, plantId), "readiness": await fmt.readiness(db)}


@router.get("/formats/plants")
async def format_plants(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Plant id → format code, for every plant that uses a format. Lets the
    standard wizard hand over when a format plant is picked."""
    from sqlalchemy import select  # noqa: PLC0415

    from app.models.plant import Plant  # noqa: PLC0415
    from app.services.ptw_formats import format_for_plant_code  # noqa: PLC0415

    await _require(db, user, READ)
    rows = (await db.execute(select(Plant.id, Plant.code))).all()
    return {"plants": {pid: f for pid, code in rows if (f := format_for_plant_code(code))}}


# ── create in the tool ─────────────────────────────────────────────────────
class _Body(BaseModel):
    """The form is validated by jsl_cwp.clean_record / check_record, which
    report every problem by section; pydantic only bounds the envelope."""

    model_config = {"extra": "allow"}
    plantId: str = Field(min_length=1, max_length=64)


class _CheckIn(BaseModel):
    record: dict[str, Any] | None = None
    validFrom: str | None = Field(None, max_length=40)
    validTo: str | None = Field(None, max_length=40)
    location: str | None = Field(None, max_length=400)
    workDescription: str | None = Field(None, max_length=4000)
    # Where the permit will start: DIGITAL, or the paper stage the signatures
    # give (ISSUER, AREA_INCHARGE, ACTIVE, ...). Absent = validity not judged.
    stage: str | None = Field(None, max_length=20)
    # Paper only: flags a paper permit that is already digitised.
    plantId: str | None = Field(None, max_length=60)
    paperSerialNo: str | None = Field(None, max_length=60)


@router.post("/formats/jsl/check")
async def check_jsl_permit(
    body: _CheckIn,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """The form's own rules on a draft, so the page lists exactly what the
    server will refuse. Pure: reads and writes nothing."""
    await _require(db, user, CREATE, body.plantId)
    rec = jsl_cwp.clean_record(body.record)
    valid_to = fmt.parse_dt(body.validTo)
    issues = jsl_cwp.check_record(rec, valid_from=fmt.parse_dt(body.validFrom), valid_to=valid_to,
                                  location=body.location, work_description=body.workDescription,
                                  require_unit=await fmt.unit_required(db, body.plantId) if body.plantId else True)
    if body.stage:
        vi = jsl_cwp.validity_issue(valid_to, datetime.now(timezone.utc), stage=body.stage.upper())
        if vi:
            issues.insert(0, vi)
    duplicate = None
    if body.paperSerialNo and body.plantId:
        dup = await fmt.paper_duplicate(db, body.plantId, body.paperSerialNo, rec["unit"], fmt.parse_dt(body.validFrom))
        if dup is not None:
            msg = fmt.duplicate_message(body.paperSerialNo, dup, closed_paper=(body.stage or "").upper() == "CLOSED")
            # An alert, not a refusal (client, 2026-12-16): a paper permit is never stopped.
            issues.insert(0, jsl_cwp.Issue("workDescription", msg, "warning"))
            # Shown at the top of the review with a link to the permit already made from this paper.
            duplicate = {"id": dup.id, "number": dup.number, "status": dup.status.value, "message": msg}
    return {"issues": [i.as_dict() for i in issues], "duplicate": duplicate,
            "applicableBlocks": jsl_cwp.applicable_blocks(rec["workTypes"]),
            "gasTestApplies": jsl_cwp.gas_test_applies(rec["workTypes"], rec["gasLog"]),
            "gasRows": [jsl_cwp.gas_row_verdict(g, hot_work="HOT_WORK" in rec["workTypes"]).__dict__ for g in rec["gasLog"]]}


@router.post("/formats/jsl/permits", status_code=status.HTTP_201_CREATED)
async def create_jsl_permit(
    body: _Body,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await _require(db, user, CREATE, body.plantId)
    return await fmt.create_digital(db, user, body.model_dump())


# ── scan a filled paper permit ─────────────────────────────────────────────
class _ScanFileIn(BaseModel):
    name: str = Field("scan", max_length=200)
    mimeType: str | None = Field(None, max_length=100)
    dataB64: str = Field(min_length=8, max_length=22_000_000)


class _ScanIn(BaseModel):
    plantId: str = Field(min_length=1, max_length=64)
    files: list[_ScanFileIn] = Field(min_length=1, max_length=scan_svc.MAX_IMAGES)


_NO_AI = ("Reading a scanned permit needs the AI reading service, which is not set up on this server. "
          "Fill the permit in the tool instead.")
_NO_AI_CLOSE = ("Reading the closed paper needs the AI reading service, which is not set up on this server, so a "
                "paper permit cannot be closed from its scan here.")


class _ScanFilesIn(BaseModel):
    files: list[_ScanFileIn] = Field(min_length=1, max_length=scan_svc.MAX_IMAGES)


@router.post("/formats/jsl/scan")
async def scan_jsl_permit(
    body: _ScanIn,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await _require(db, user, CREATE, body.plantId)
    if await fmt.plant_format(db, body.plantId) != jsl_cwp.FORMAT_CODE:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "This plant does not use the JSL Common Work Permit.")
    if not is_configured():
        return {"ok": False, "reason": "ai_not_configured", "message": _NO_AI}
    try:
        files = scan_svc.decode_files([f.model_dump() for f in body.files])
        masters = await scan_svc.load_masters(db, body.plantId, user.id)
        if masters.plant_name is None:
            raise HTTPException(422, "Unknown plant")
        today = cc_svc.utcnow().astimezone(cc_svc.LOCAL_TZ).date().isoformat()
        front_raw, back_raw, method = await jsl_scan.read_permit(files, today=today, plant_name=masters.plant_name)
    except scan_svc.ScanError as e:
        if e.message == "AI_NOT_CONFIGURED":
            return {"ok": False, "reason": "ai_not_configured", "message": _NO_AI}
        if e.status == 422:
            raise HTTPException(422, e.message) from e
        return {"ok": False, "reason": "read_failed", "message": e.message}
    front = jsl_scan.normalise_front(front_raw)
    if not front.get("isPermit"):
        return {"ok": False, "reason": "not_a_permit",
                "message": "This does not look like the JSL Common Work Permit. Check the photo and try again."}
    if front.get("draftForm"):  # checks 11-13 and the back side mean other things on the draft
        return {"ok": False, "reason": "draft_form", "message": jsl_scan.DRAFT_FORM_MESSAGE}
    back = jsl_scan.normalise_back(back_raw)
    review = jsl_scan.build_review(front, back, masters, today=today)
    return {
        "ok": True, **review,
        "source": {"kind": "pdf" if method != "vision" else "images", "files": len(files),
                   "textOnly": method == "pdf_text", "backRead": bool(back_raw)},
    }


# ── digitise the reviewed paper permit ─────────────────────────────────────
@router.post("/formats/jsl/import", status_code=status.HTTP_201_CREATED)
async def import_jsl_permit(
    body: _Body,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await _require(db, user, CREATE, body.plantId)
    return await fmt.import_paper(db, user, body.model_dump())


# ── OCR accuracy: how much of each scan was entered by hand ────────────────
@router.get("/formats/jsl/ocr-accuracy")
async def jsl_ocr_accuracy(
    plantId: str = Query(..., min_length=1, max_length=64),
    days: int = Query(90, ge=1, le=730),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await _require(db, user, READ, plantId)
    return await fmt.ocr_accuracy_view(db, user, plantId, days)


# ── one permit's format record ─────────────────────────────────────────────
@router.get("/{permit_id}/form")
async def get_permit_form(
    permit_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    permit = await load_permit_or_403(db, permit_id, user, READ)
    row = await fmt.load_record(db, permit.id)
    if row is None:
        return {"format": None}
    module = get_format(row.formatCode)
    view = await fmt.record_view(db, permit, row)
    # In the wording of the paper the permit was made on (a draft-form permit keeps the draft's lines).
    return {**view, "definition": await fmt.plant_definition(db, permit.plantId, row.formatVersion) if module else None}


# ── close a paper permit from the closed paper ─────────────────────────────
@router.post("/{permit_id}/form/closure-scan")
async def scan_paper_closure(
    permit_id: str,
    body: _ScanFilesIn,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Read the closed paper: its declaration and closure signatures and closure ticks,
    merged with the permit, for the person closing it to check. Nothing is saved."""
    permit = await load_permit_or_403(db, permit_id, user, UPDATE)
    row = await fmt.load_record(db, permit.id)
    why = fmt.paper_closable(permit, row)
    if why:
        raise HTTPException(status.HTTP_409_CONFLICT, why)
    if not is_configured():
        return {"ok": False, "reason": "ai_not_configured", "message": _NO_AI_CLOSE}
    try:
        files = scan_svc.decode_files([f.model_dump() for f in body.files])
        masters = await scan_svc.load_masters(db, permit.plantId, user.id)
        today = cc_svc.utcnow().astimezone(cc_svc.LOCAL_TZ).date().isoformat()
        front_raw, method = await jsl_scan.read_front(files, today=today, plant_name=masters.plant_name)
    except scan_svc.ScanError as e:
        if e.message == "AI_NOT_CONFIGURED":
            return {"ok": False, "reason": "ai_not_configured", "message": _NO_AI_CLOSE}
        if e.status == 422:
            raise HTTPException(422, e.message) from e
        return {"ok": False, "reason": "read_failed", "message": e.message}
    front = jsl_scan.normalise_front(front_raw)
    if not front.get("isPermit"):
        return {"ok": False, "reason": "not_a_permit",
                "message": "This does not look like the front of the JSL Common Work Permit. Photograph the side with "
                           "the declaration and the closure signatures."}
    review = jsl_scan.build_review(front, jsl_scan.normalise_back({}), masters, today=today)
    held = await fmt.held_signatures(db, permit, row)
    return {"ok": True, **fmt.closure_review(permit, row, review, held),
            "source": {"kind": "pdf" if method != "vision" else "images", "files": len(files)}}


class _CloseFromPaperIn(BaseModel):
    paperSerialNo: str | None = Field(None, max_length=60)
    signatures: dict[str, Any] = Field(default_factory=dict)
    closureItems: dict[str, Any] = Field(default_factory=dict)
    edited: list[str] = Field(default_factory=list, max_length=40)


@router.post("/{permit_id}/form/close-from-paper")
async def close_paper_permit(
    permit_id: str,
    body: _CloseFromPaperIn,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    permit = await load_permit_or_403(db, permit_id, user, UPDATE)
    row = await fmt.load_record(db, permit.id)
    return await fmt.close_from_paper(db, user, permit, row, body.model_dump())


class _GasTestIn(BaseModel):
    o2: float | None = Field(None, ge=0, le=100)
    lel: float | None = Field(None, ge=0, le=100)
    toxicGas: str | None = Field(None, max_length=40)
    toxicPpm: float | None = Field(None, ge=0, le=100000)
    toxicTlv: float | None = Field(None, ge=0, le=100000)
    testerName: str = Field(min_length=1, max_length=120)
    phase: str | None = Field(None, max_length=20)


@router.post("/{permit_id}/form/gas-tests")
async def add_permit_gas_test(
    permit_id: str,
    body: _GasTestIn,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    permit = await load_permit_or_403(db, permit_id, user, UPDATE)
    row = await fmt.load_record(db, permit.id)
    if row is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "This permit does not use a plant permit format.")
    return await fmt.add_gas_test(db, user, permit, row, {**body.model_dump(), "testerUserId": user.id})
