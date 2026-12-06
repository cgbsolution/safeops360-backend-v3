"""Plant permit formats: create, digitise from paper, read, and the lifecycle hooks.

Two ways in, one permit out:

  create_digital()  the receiver fills the JSL form in the tool and signs the
                    declaration; the permit enters the JSL chain at the Issuer
                    (Receiver → Issuer → Area In-charge → Receiver accepts →
                    Receiver declares done → Issuer handback → Area In-charge closes).
  import_paper()    a filled-in paper permit, read by the scan and checked by a
                    person, becomes the same permit. Its status mirrors what is
                    signed on the paper (decided with the client 2026-12-03):
                    unsigned → Issuer approves in the tool; Issuer + Area
                    In-charge signed → Active; closure signed → Closed. Paper
                    signatures are recorded as such, never as digital ones.

Both build an ordinary PermitCreate and go through
routers.ptw.create_permit_record, so numbering, competency, isolations, gas
plan and readings behave exactly as for every other permit. Only the format's
own content lives in PermitFormRecord.

Hooks used by the generic PTW code (all return "no opinion" for permits
without a format, and survive a missing PermitFormRecord table):
  area_incharge_id()               workflow routing for the Area In-charge steps
  format_certification_blocker()   Issuer-step gate (the form must be complete)
  completion_blocker() / save_closure_items()   receiver's closure ticks
  is_named_format_issuer()       the named issuer may record the handback
  extension_blocker_for()          4 h total, same workers, gas re-test
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.permit import (
    Permit,
    PermitApproval,
    PermitClosureType,
    PermitCrewMember,
    PermitExecutionState,
    PermitExtension,
    PermitGasTestReading,
    PermitIsolation,
    PermitOutcome,
    PermitStatus,
)
from app.models.ptw_format import PermitFormRecord
from app.models.user import User
from app.services.ptw_formats import jsl_cwp

log = logging.getLogger("safeops360.ptw_formats")

AREA_STEP = "Area In-charge Approval"
CLOSE_STEP = "Area In-charge Closure"
ISSUER_STEP = "Issuer Approval"
LOCAL_TZ = timezone(timedelta(minutes=330))  # India; the paper's times are local
NOT_SET_UP = ("The JSL permit format is not set up on this server yet "
              "(run prisma/apply-ptw-format-ddl.ts). Use the standard permit form for now.")


# ── loading (safe when the table is missing) ───────────────────────────────
async def load_record(db: AsyncSession, permit_id: str) -> PermitFormRecord | None:
    """The permit's format record, or None. A SAVEPOINT keeps a missing table
    (DDL not run yet) from poisoning the caller's transaction."""
    try:
        async with db.begin_nested():
            return (await db.execute(
                select(PermitFormRecord).where(PermitFormRecord.permitId == permit_id)
            )).scalar_one_or_none()
    except Exception as e:  # noqa: BLE001
        log.warning("PermitFormRecord unavailable: %s", str(e)[:200])
        return None


async def table_ready(db: AsyncSession) -> bool:
    try:
        async with db.begin_nested():
            await db.execute(select(PermitFormRecord.id).limit(1))
        return True
    except Exception:  # noqa: BLE001
        return False


async def workflow_ready(db: AsyncSession) -> bool:
    from app.models.workflow import WorkflowDefinition  # noqa: PLC0415

    row = (await db.execute(
        select(WorkflowDefinition.id)
        .where(WorkflowDefinition.module == "PTW")
        .where(WorkflowDefinition.recordType == jsl_cwp.WORKFLOW_RECORD_TYPE)
        .where(WorkflowDefinition.isActive == True)  # noqa: E712
        .limit(1)
    )).scalar_one_or_none()
    return row is not None


async def plant_format(db: AsyncSession, plant_id: str) -> str | None:
    from app.models.plant import Plant  # noqa: PLC0415
    from app.services.ptw_formats import format_for_plant_code  # noqa: PLC0415

    plant = await db.get(Plant, plant_id)
    return format_for_plant_code(plant.code if plant else None)


async def readiness(db: AsyncSession) -> dict[str, Any]:
    t = await table_ready(db)
    w = await workflow_ready(db) if t else False
    return {"ready": t and w, "table": t, "workflow": w, "message": None if (t and w) else NOT_SET_UP}


# ── helpers ────────────────────────────────────────────────────────────────
def _aware(dt: datetime | None) -> datetime | None:
    """For times typed on the form (plant-local strings): no offset = plant time."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=LOCAL_TZ)


def _db(dt: datetime | None) -> datetime | None:
    """For times read from the database: the columns are TIMESTAMP(3) holding UTC, read back
    without an offset (the rest of the backend reads them the same way, e.g. ptw_cc.as_utc)."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_dt(v: Any) -> datetime | None:
    if not v:
        return None
    if isinstance(v, datetime):
        return _aware(v)
    s = str(v).strip().replace("Z", "+00:00")
    try:
        return _aware(datetime.fromisoformat(s))
    except ValueError:
        pass
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M"):
        try:
            return datetime.strptime(s[:16], fmt).replace(tzinfo=LOCAL_TZ)
        except ValueError:
            continue
    return None


def _iso(dt: datetime | None) -> str | None:
    return _db(dt).isoformat() if dt else None


async def _user_names(db: AsyncSession, ids: list[str | None]) -> dict[str, str]:
    wanted = sorted({i for i in ids if i})
    if not wanted:
        return {}
    rows = (await db.execute(select(User.id, User.name).where(User.id.in_(wanted)))).all()
    return {i: n for i, n in rows}


async def _require_approver(db: AsyncSession, user_id: str, plant_id: str, label: str) -> User:
    from app.services.permissions import PermissionContext, can  # noqa: PLC0415

    u = await db.get(User, user_id)
    if u is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{label}: user not found.")
    res = await can(db, user_id, "PTW.APPROVE", PermissionContext(plant_id=plant_id))
    if not res.allowed:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"{label} {u.name} cannot sign permits at this plant (no PTW.APPROVE). Pick someone else or ask an admin to grant it.",
        )
    return u


async def _shift_id_for(db: AsyncSession, letter: str | None) -> str | None:
    """'A' → the SHIFT master row labelled A / Shift A / A Shift, if there is one."""
    if not letter:
        return None
    try:
        from app.models.masters import MasterItem  # noqa: PLC0415

        rows = (await db.execute(
            select(MasterItem.id, MasterItem.label).where(MasterItem.type == "SHIFT")
        )).all()
    except Exception:  # noqa: BLE001
        return None
    want = letter.strip().upper()
    for i, label in rows:
        norm = (label or "").upper().replace("SHIFT", "").replace("-", " ").strip()
        if norm == want or norm.split(" ")[0] == want:
            return i
    return None


# ── building the ordinary permit payload ───────────────────────────────────
def build_permit_create(
    rec: dict[str, Any], *, plant_id: str, area_id: str | None, location: str, work_description: str,
    valid_from: datetime, valid_to: datetime, receiver_id: str, issuer_id: str,
    department_id: str | None, contractor_company_id: str | None, shift_id: str | None,
    gps: tuple[float | None, float | None] = (None, None),
    hira: tuple[str | None, str | None] = (None, None),
):
    from app.schemas.permit import (  # noqa: PLC0415
        CrewMemberInput,
        GasTestParameterSpec,
        GasTestPlanInput,
        HazardAnnexureInput,
        IsolationInput,
        PermitCreate,
    )
    from app.services.ptw_scan import guess_isolation_type, to_ppe_codes  # noqa: PLC0415

    wt = rec["workTypes"]
    base = jsl_cwp.base_permit_type(wt)
    crew, seen = [], set()
    for p in rec["persons"]:
        uid = p.get("userId")
        if uid and uid not in seen:
            seen.add(uid)
            crew.append(CrewMemberInput(userId=uid, role="WORKER"))
    isolations = []
    for r in rec["loto"]["rows"]:
        control = r.get("control") or r.get("lockNo") or "Isolation point"
        isolations.append(IsolationInput(
            isolationType=r.get("controlType") or guess_isolation_type(control),
            description=(control + (f" ({r['remarks']})" if r.get("remarks") else ""))[:300],
            isolationPointTag=control[:120],
            lotoTagNumber=r.get("lockNo"),
        ))
    ppe_detail = ((rec["safetyChecks"].get("S7") or {}).get("detail")) or ""
    ppe = to_ppe_codes([x.strip() for x in ppe_detail.replace(";", ",").split(",") if x.strip()]) or None
    gas_plan = None
    if jsl_cwp.gas_test_applies(wt, rec["gasLog"]):
        gas_plan = GasTestPlanInput(
            refreshFrequencyMinutes=120 if "CONFINED_SPACE" in wt else 240,
            parametersToTest=[GasTestParameterSpec(**p) for p in jsl_cwp.gas_plan_parameters(wt, rec["gasLog"])],
        )
    return PermitCreate(
        type=base,
        hazards=[HazardAnnexureInput(hazardType=h) for h in jsl_cwp.extra_hazards(wt)],
        plantId=plant_id,
        location=(location or "").strip()[:300] or "—",
        scopeOfWork=work_description.strip(),
        validFrom=valid_from,
        validTo=valid_to,
        issuerId=issuer_id,
        receiverId=receiver_id,
        departmentId=department_id,
        shiftId=shift_id,
        areaId=area_id,
        specificLocation=(location or "").strip()[:200] or None,
        gpsLatitude=gps[0],
        gpsLongitude=gps[1],
        workOrderNumber=None,
        workCrew=crew,
        isolations=isolations,
        requiredPpe=ppe,
        gasTestPlan=gas_plan,
        gasTestRequired=jsl_cwp.gas_test_required(wt),
        flraRequired=False,   # the JSL form references the HIRA/JSA instead (check 1)
        contractorCompanyId=contractor_company_id,
        rescuePlan=None,
        # Raised from a HIRA hazard row: same provenance as the standard wizard.
        hiraEntryId=hira[0],
        hiraEntryHazardId=hira[1],
    )


async def _add_gas_rows(db: AsyncSession, permit: Permit, rows: list[dict[str, Any]], user_id: str) -> None:
    """The form's gas log → the platform's gas readings (control center, gas compliance)."""
    for g in rows:
        readings = jsl_cwp.gas_readings_payload(g)
        if not readings:
            continue
        at = parse_dt(g.get("at"))
        db.add(PermitGasTestReading(
            permitId=permit.id, recordedById=user_id, readings=readings,
            isExceedance=not jsl_cwp.gas_row_verdict(g, hot_work=g.get("_hot", False)).ok,
            isPreEntry=g.get("phase") == "BEFORE_ISSUE",
            **({"recordedAt": at} if at else {}),
        ))


def rebase_gas_dates(gas_log: list[dict[str, Any]], valid_from: datetime | None) -> None:
    """The paper's gas log has a Time column only, so a reading's date follows the permit:
    of the day before, the same day and the day after the permit's From date, the one that puts
    the reading closest to From (a night permit's after-midnight re-test lands on the next day).
    A date guessed by the scan, or left over after From was corrected, is replaced."""
    if not valid_from:
        return
    start = valid_from.astimezone(LOCAL_TZ).replace(tzinfo=None)
    for g in gas_log:
        at = str(g.get("at") or "")
        try:
            hh, mm = int(at[11:13]), int(at[14:16])
        except ValueError:
            continue
        cands = [datetime.combine(start.date() + timedelta(days=d), datetime.min.time()).replace(hour=hh, minute=mm)
                 for d in (-1, 0, 1)]
        g["at"] = min(cands, key=lambda c: abs((c - start).total_seconds())).strftime("%Y-%m-%dT%H:%M")


def _gas_rows_for_db(rec: dict[str, Any]) -> list[dict[str, Any]]:
    hot = "HOT_WORK" in rec["workTypes"]
    return [{**g, "_hot": hot} for g in rec["gasLog"]]


# ── create in the tool ─────────────────────────────────────────────────────
async def create_digital(db: AsyncSession, user: User, body: dict[str, Any]) -> dict[str, Any]:
    from app.routers.ptw import CreateOptions, create_permit_record  # noqa: PLC0415
    from app.services import workflow_engine  # noqa: PLC0415

    plant_id = body["plantId"]
    if await plant_format(db, plant_id) != jsl_cwp.FORMAT_CODE:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "This plant does not use the JSL Common Work Permit.")
    ready = await readiness(db)
    if not ready["ready"]:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, NOT_SET_UP)

    rec = jsl_cwp.clean_record(body.get("record"))
    vf, vt = parse_dt(body.get("validFrom")), parse_dt(body.get("validTo"))
    rebase_gas_dates(rec["gasLog"], vf)
    issues = jsl_cwp.check_record(rec, valid_from=vf, valid_to=vt, location=body.get("location"),
                                  work_description=body.get("workDescription"))
    vi = jsl_cwp.validity_issue(vt, datetime.now(timezone.utc), stage="DIGITAL")
    if vi:
        issues.insert(0, vi)
    if not body.get("areaId"):
        issues.append(jsl_cwp.Issue("workDescription", "Pick the area of the plant the work is in."))
    issuer_id, aic_id = body.get("issuerId"), body.get("areaInchargeId")
    if not issuer_id or not aic_id:
        issues.append(jsl_cwp.Issue("declaration", "Name the Permit Issuer and the Area In-charge."))
    elif len({user.id, issuer_id, aic_id}) < 3:
        issues.append(jsl_cwp.Issue("declaration", "Receiver, Issuer and Area In-charge must be three different people."))
    decl = body.get("declaration") or {}
    if not decl.get("accepted"):
        issues.append(jsl_cwp.Issue("declaration", "Read and accept the declaration."))
    sig_img = str(decl.get("signatureImageBase64") or "")
    if not sig_img.startswith("data:image/"):
        issues.append(jsl_cwp.Issue("declaration", "Sign the declaration."))
    elif len(sig_img) > 400_000:
        # Never truncate: a cut data URL is a corrupt image on the record.
        issues.append(jsl_cwp.Issue("declaration", "The signature image is too large. Clear it and sign again."))
    errs = jsl_cwp.errors(issues)
    if errs:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            {"message": errs[0].message, "issues": [i.as_dict() for i in issues]})
    await _require_approver(db, issuer_id, plant_id, "Permit Issuer")
    await _require_approver(db, aic_id, plant_id, "Area In-charge")

    payload = build_permit_create(
        rec, plant_id=plant_id, area_id=body.get("areaId"), location=body.get("location") or "",
        work_description=body.get("workDescription") or "", valid_from=vf, valid_to=vt,
        receiver_id=user.id, issuer_id=issuer_id, department_id=body.get("departmentId"),
        contractor_company_id=body.get("contractorCompanyId"), shift_id=await _shift_id_for(db, rec["shift"]),
        gps=(body.get("gpsLatitude"), body.get("gpsLongitude")),
        hira=(body.get("hiraEntryId") or None, body.get("hiraEntryHazardId") or None),
    )
    opts = CreateOptions(attach_annexures=False, workflow_record_type=jsl_cwp.WORKFLOW_RECORD_TYPE, start_workflow=False)
    permit = await create_permit_record(db, payload, user, opts)

    now = datetime.now(timezone.utc)
    sig = sig_img
    data = {**rec, "originalValidTo": _iso(vt), "signatures": {
        "receiver": {"name": user.name, "userId": user.id, "at": _iso(now), "source": "DIGITAL", "signatureImage": sig},
    }, "closure": {}, "handover": []}
    db.add(PermitFormRecord(permitId=permit.id, formatCode=jsl_cwp.FORMAT_CODE, formatVersion=jsl_cwp.VERSION,
                            source="DIGITAL", unit=rec["unit"], areaInchargeId=aic_id, data=data, createdById=user.id))
    await db.flush()
    await _add_gas_rows(db, permit, _gas_rows_for_db(rec), user.id)
    await workflow_engine.initiate(
        db, module="PTW", record_id=permit.id, record_number=permit.number,
        record_title=permit.scopeOfWork[:120],
        record_data={"type": jsl_cwp.WORKFLOW_RECORD_TYPE, "baseType": permit.type.value, "plantId": permit.plantId,
                     "originatorId": permit.originatorId, "issuerId": permit.issuerId,
                     "receiverId": permit.receiverId, "areaInchargeId": aic_id, "flraRequired": False},
        initiator_id=user.id, plant_id=permit.plantId,
    )
    await db.flush()
    await db.refresh(permit)
    return {"id": permit.id, "number": permit.number, "status": permit.status.value,
            "warnings": [i.message for i in issues if i.severity == "warning"]}


# ── digitise a paper permit ────────────────────────────────────────────────
DUPLICATE_WINDOW = timedelta(days=45)  # paper books restart their numbers; within this it is the same permit


def _serial_key(serial: Any) -> str | None:
    """'0458', '458', ' 0458 ' → '458'. None when blank."""
    s = str(serial or "").strip().lower()
    return (s.lstrip("0") or "0") if s else None


async def paper_duplicate(db: AsyncSession, plant_id: str | None, serial: Any, unit: str | None,
                          valid_from: datetime | None) -> Permit | None:
    """A permit already digitised from the same paper: same plant, paper serial no.
    (leading zeros ignored), unit and about the same dates. A cancelled or rejected
    copy does not count, so a wrong digitisation can be withdrawn and done again."""
    key = _serial_key(serial)
    if not (plant_id and key):
        return None
    q = (select(Permit).join(PermitFormRecord, PermitFormRecord.permitId == Permit.id)
         .where(Permit.plantId == plant_id, Permit.isDeleted.is_(False),
                Permit.status.notin_((PermitStatus.CANCELLED, PermitStatus.REJECTED)),
                PermitFormRecord.formatCode == jsl_cwp.FORMAT_CODE,
                func.coalesce(func.nullif(func.ltrim(func.lower(func.trim(PermitFormRecord.paperSerialNo)), "0"), ""),
                              "0") == key)
         .order_by(Permit.createdAt.desc()).limit(5))
    if unit:
        q = q.where((PermitFormRecord.unit == unit) | PermitFormRecord.unit.is_(None))
    try:
        async with db.begin_nested():
            rows = (await db.execute(q)).scalars().all()
    except Exception as e:  # noqa: BLE001 — format table missing: nothing to compare with
        log.warning("paper duplicate check skipped: %s", str(e)[:200])
        return None
    for p in rows:
        if valid_from is None or p.validFrom is None or abs(_db(p.validFrom) - valid_from) <= DUPLICATE_WINDOW:
            return p
    return None


def duplicate_message(serial: Any, dup: Permit) -> str:
    return (f"Paper permit no. {str(serial).strip()} is already digitised as {dup.number}. "
            "Open that permit instead; to digitise it again, cancel that one first.")


async def import_paper(db: AsyncSession, user: User, body: dict[str, Any]) -> dict[str, Any]:
    from app.routers.ptw import CreateOptions, create_permit_record  # noqa: PLC0415
    from app.services import workflow_engine  # noqa: PLC0415

    plant_id = body["plantId"]
    if await plant_format(db, plant_id) != jsl_cwp.FORMAT_CODE:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "This plant does not use the JSL Common Work Permit.")
    ready = await readiness(db)
    if not ready["ready"]:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, NOT_SET_UP)

    rec = jsl_cwp.clean_record(body.get("record"))
    vf, vt = parse_dt(body.get("validFrom")), parse_dt(body.get("validTo"))
    rebase_gas_dates(rec["gasLog"], vf)
    if vf is None or vt is None or vt <= vf:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Check the permit's From and To date and time.")
    receiver_id, issuer_id, aic_id = body.get("receiverId"), body.get("issuerId"), body.get("areaInchargeId")
    if not (receiver_id and issuer_id and aic_id):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "Pick the Permit Receiver, Permit Issuer and Area In-charge as users.")
    if len({receiver_id, issuer_id, aic_id}) < 3:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "Receiver, Issuer and Area In-charge must be three different people.")
    sigs_in = body.get("signatures") if isinstance(body.get("signatures"), dict) else {}
    stage, stage_notes = jsl_cwp.paper_stage(sigs_in)
    issues = jsl_cwp.check_record(rec, valid_from=vf, valid_to=vt, location=body.get("location"),
                                  work_description=body.get("workDescription"))
    vi = jsl_cwp.validity_issue(vt, datetime.now(timezone.utc), stage=stage)
    if vi and vi.severity == "error":
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            {"message": vi.message, "issues": [vi.as_dict(), *(i.as_dict() for i in issues)]})
    if vi:
        issues.insert(0, vi)
    if len((body.get("workDescription") or "").strip()) < 10:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "The work description needs at least 10 characters.")
    dup = await paper_duplicate(db, plant_id, body.get("paperSerialNo"), rec["unit"], vf)
    if dup is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, duplicate_message(body.get("paperSerialNo"), dup))
    if stage == "ISSUER":
        # Nobody signed yet: the issuer approves in the tool and must see a complete form.
        errs = jsl_cwp.errors(issues)
        if errs:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, {
                "message": "This paper permit is not signed by the issuer yet, so the form must be complete before it "
                           "goes to them: " + errs[0].message,
                "issues": [i.as_dict() for i in issues]})
    if stage in ("ISSUER", "AREA_INCHARGE"):
        await _require_approver(db, issuer_id, plant_id, "Permit Issuer")
        await _require_approver(db, aic_id, plant_id, "Area In-charge")

    receiver = await db.get(User, receiver_id)
    if receiver is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Permit Receiver: user not found.")
    payload = build_permit_create(
        rec, plant_id=plant_id, area_id=body.get("areaId"), location=body.get("location") or "",
        work_description=body.get("workDescription") or "", valid_from=vf, valid_to=vt,
        receiver_id=receiver_id, issuer_id=issuer_id, department_id=body.get("departmentId"),
        contractor_company_id=body.get("contractorCompanyId"), shift_id=await _shift_id_for(db, rec["shift"]),
    )
    opts = CreateOptions(paper_import=True, attach_annexures=False,
                         workflow_record_type=jsl_cwp.WORKFLOW_RECORD_TYPE, start_workflow=False)
    permit = await create_permit_record(db, payload, user, opts)
    names = await _user_names(db, [receiver_id, issuer_id, aic_id, user.id])

    # Paper signatures: who (the matched user), when (as written, else a sensible default).
    def sig_at(key: str, fallback: datetime) -> datetime:
        return parse_dt((sigs_in.get(key) or {}).get("at")) or fallback

    end_default = min(vt, datetime.now(timezone.utc))
    signatures: dict[str, Any] = {}
    for key, uid in (("receiver", receiver_id), ("issuer", issuer_id), ("areaIncharge", aic_id),
                     ("closureReceiver", receiver_id), ("closureIssuer", issuer_id),
                     ("closureAreaIncharge", aic_id)):
        if (sigs_in.get(key) or {}).get("signed"):
            fallback = vf if not key.startswith("closure") else end_default
            signatures[key] = {"name": names.get(uid), "userId": uid, "at": _iso(sig_at(key, fallback)),
                               "source": "PAPER", "writtenName": (sigs_in.get(key) or {}).get("writtenName")}
    loto_sig = sigs_in.get("lotoConfirm") or {}
    if loto_sig.get("signed"):
        signatures["lotoConfirm"] = {"name": loto_sig.get("writtenName"), "at": _iso(sig_at("lotoConfirm", vf)),
                                     "source": "PAPER"}
    for key in ("checklistGasTester",):
        if (sigs_in.get(key) or {}).get("signed"):
            signatures[key] = {"name": (sigs_in.get(key) or {}).get("writtenName"), "source": "PAPER"}

    closure_items = {}
    for code, v in ((body.get("closure") or {}).get("items") or {}).items():
        if code in jsl_cwp.CLOSURE_ITEM_CODES and str(v).upper() in ("DONE", "NA"):
            closure_items[code] = str(v).upper()
    handover = []
    for h in (body.get("handover") or [])[:jsl_cwp.MAX_HANDOVER_ROWS]:
        if isinstance(h, dict) and any(h.get(k) for k in ("date", "timeFrom", "timeTo")):
            handover.append({k: (str(h.get(k))[:40] if h.get(k) else None)
                             for k in ("date", "timeFrom", "timeTo", "receiverName", "issuerName")} | {"source": "PAPER"})

    warnings = [i.message for i in issues] + stage_notes + opts.warnings
    data = {**rec, "originalValidTo": _iso(vt), "signatures": signatures,
            "closure": {"receiverItems": closure_items} if closure_items else {}, "handover": handover}
    db.add(PermitFormRecord(
        permitId=permit.id, formatCode=jsl_cwp.FORMAT_CODE, formatVersion=jsl_cwp.VERSION, source="PAPER_SCAN",
        paperSerialNo=(body.get("paperSerialNo") or None) and str(body.get("paperSerialNo"))[:60],
        unit=rec["unit"], areaInchargeId=aic_id, data=data, createdById=user.id,
        scanMeta={"warnings": warnings[:60], "stage": stage, "digitisedBy": user.id,
                  "digitisedAt": _iso(datetime.now(timezone.utc)),
                  "reader": body.get("scanMeta") if isinstance(body.get("scanMeta"), dict) else None},
    ))
    await db.flush()
    await _add_gas_rows(db, permit, _gas_rows_for_db(rec), user.id)

    # ── position the workflow and the permit where the paper is ──
    by = names.get(user.id) or "a user"
    comment = f"Signed on paper; digitised from the scanned permit by {by}."
    record_data = {"type": jsl_cwp.WORKFLOW_RECORD_TYPE, "baseType": permit.type.value, "plantId": permit.plantId,
                   "originatorId": permit.originatorId, "issuerId": issuer_id, "receiverId": receiver_id,
                   "areaInchargeId": aic_id, "flraRequired": False}
    common = dict(module="PTW", record_id=permit.id, record_number=permit.number,
                  record_title=permit.scopeOfWork[:120], record_data=record_data, initiator_id=user.id,
                  plant_id=permit.plantId)
    if stage == "ISSUER":
        await workflow_engine.initiate(db, **common)
    else:
        start = {"AREA_INCHARGE": AREA_STEP, "CLOSED": None}.get(stage, CLOSE_STEP)
        await workflow_engine.initiate_at(db, **common, start_step_name=start, passed_step_comment=comment)
        await _apply_paper_state(db, permit, stage, signatures, closure_items, comment, user.id,
                                 issuer_id=issuer_id, aic_id=aic_id, receiver_id=receiver_id)
    await db.flush()
    await db.refresh(permit)
    return {"id": permit.id, "number": permit.number, "status": permit.status.value, "stage": stage,
            "stageLabel": jsl_cwp.STAGE_LABEL[stage], "warnings": warnings}


async def _apply_paper_state(db: AsyncSession, permit: Permit, stage: str, sigs: dict[str, Any],
                             closure_items: dict[str, str], comment: str, user_id: str, *,
                             issuer_id: str, aic_id: str, receiver_id: str) -> None:
    def at(key: str) -> datetime:
        return parse_dt((sigs.get(key) or {}).get("at")) or _db(permit.validFrom)

    issuer_at, aic_at = at("issuer"), at("areaIncharge")
    db.add(PermitApproval(permitId=permit.id, step="ISSUER", approverId=issuer_id, decision="APPROVED",
                          comments=comment, decidedAt=issuer_at))
    permit.issuerApprovedAt = issuer_at
    permit.precautionsCertifiedAt = issuer_at
    permit.precautionsCertifiedById = issuer_id
    if stage == "AREA_INCHARGE":
        permit.status = PermitStatus.SUBMITTED
        return
    db.add(PermitApproval(permitId=permit.id, step=AREA_STEP, approverId=aic_id, decision="APPROVED",
                          comments=comment, decidedAt=aic_at))
    permit.issuedAt = aic_at
    permit.issuedById = aic_id
    permit.activatedAt = aic_at
    permit.activatedById = receiver_id
    permit.executionState = PermitExecutionState.IN_PROGRESS
    permit.status = PermitStatus.ACTIVE
    isolations = (await db.execute(select(PermitIsolation).where(PermitIsolation.permitId == permit.id))).scalars().all()
    if "lotoConfirm" in sigs:
        for iso in isolations:
            iso.isolationVerifiedAt = at("lotoConfirm")
            iso.isolationVerifiedById = user_id
    if stage == "ACTIVE":
        return
    done_at = parse_dt((sigs.get("closureReceiver") or {}).get("at")) or min(_db(permit.validTo), datetime.now(timezone.utc))
    permit.workCompletedAt = permit.returnedAt = done_at
    permit.workCompletedById = permit.returnedById = receiver_id
    permit.outcome = (PermitOutcome.COMPLETED if closure_items.get("JOB_COMPLETED", "DONE") == "DONE"
                      else PermitOutcome.PARTIALLY_COMPLETED)
    permit.returnNotes = comment
    permit.executionState = PermitExecutionState.COMPLETED
    permit.closureType = PermitClosureType.WORK_COMPLETED
    for iso in isolations:
        iso.restoredAt = done_at
        iso.restoredById = user_id
    permit.status = PermitStatus.WORK_COMPLETED
    if stage == "WORK_COMPLETED":
        return
    hb_at = parse_dt((sigs.get("closureIssuer") or {}).get("at")) or done_at
    permit.siteVerifiedAt = hb_at
    permit.siteVerifiedById = issuer_id
    permit.siteVerificationChecklist = {k: True for k in closure_items} or None
    permit.status = PermitStatus.HANDBACK_INSPECTION
    if stage == "HANDBACK":
        return
    close_at = parse_dt((sigs.get("closureAreaIncharge") or {}).get("at")) or hb_at
    db.add(PermitApproval(permitId=permit.id, step="CLOSURE", approverId=aic_id, decision="APPROVED",
                          comments=comment, decidedAt=close_at))
    permit.closedAt = close_at
    permit.closedById = aic_id
    permit.closingRemark = comment
    permit.status = PermitStatus.CLOSED


# ── read ───────────────────────────────────────────────────────────────────
async def record_view(db: AsyncSession, permit: Permit, rec_row: PermitFormRecord) -> dict[str, Any]:
    data = rec_row.data or {}
    sigs = dict(data.get("signatures") or {})
    approvals = (await db.execute(
        select(PermitApproval).where(PermitApproval.permitId == permit.id)
        .where(PermitApproval.decision == "APPROVED").order_by(PermitApproval.decidedAt)
    )).scalars().all()
    extensions = (await db.execute(
        select(PermitExtension).where(PermitExtension.permitId == permit.id).order_by(PermitExtension.requestedAt)
    )).scalars().all()
    ids = [permit.receiverId, permit.issuerId, rec_row.areaInchargeId, permit.workCompletedById,
           permit.siteVerifiedById, permit.closedById, rec_row.createdById]
    ids += [a.approverId for a in approvals] + [e.requestedById for e in extensions] + [e.approvedById for e in extensions]
    names = await _user_names(db, ids)

    def digital(key: str, uid: str | None, when: datetime | None) -> None:
        if key not in sigs and uid and when:
            sigs[key] = {"name": names.get(uid), "userId": uid, "at": _iso(when), "source": "DIGITAL"}

    for a in approvals:
        if a.step == "ISSUER":
            digital("issuer", a.approverId, a.decidedAt)
        elif a.step == AREA_STEP:
            digital("areaIncharge", a.approverId, a.decidedAt)
        elif a.step == "CLOSURE":
            digital("closureAreaIncharge", a.approverId, a.decidedAt)
    digital("closureReceiver", permit.workCompletedById, permit.workCompletedAt)
    digital("closureIssuer", permit.siteVerifiedById, permit.siteVerifiedAt)
    for s in sigs.values():
        if isinstance(s, dict):
            s["hasImage"] = bool(s.pop("signatureImage", None))

    handover = list(data.get("handover") or [])
    # Each extension runs from where the validity stood when it was asked for:
    # the original To, moved on by every extension approved before it.
    prev_end = parse_dt(data.get("originalValidTo")) or _db(permit.validTo)

    def hhmm(dt: datetime | None) -> str | None:
        return _db(dt).astimezone(LOCAL_TZ).strftime("%H:%M") if dt else None

    for e in extensions:
        handover.append({
            "date": _db(e.requestedAt).astimezone(LOCAL_TZ).strftime("%d/%m/%Y") if e.requestedAt else None,
            "timeFrom": hhmm(prev_end),
            "timeTo": hhmm(e.newValidTo),
            "receiverName": names.get(e.requestedById), "issuerName": names.get(e.approvedById),
            "status": e.status, "reason": e.reason, "source": "DIGITAL",
        })
        if e.status == "APPROVED" and e.newValidTo:
            prev_end = _db(e.newValidTo)
    clean = jsl_cwp.clean_record(data)
    issues = jsl_cwp.check_record(clean, valid_from=_db(permit.validFrom), valid_to=parse_dt(data.get("originalValidTo")) or _db(permit.validTo),
                                  location=permit.specificLocation or permit.location, work_description=permit.scopeOfWork)
    return {
        "format": rec_row.formatCode, "version": rec_row.formatVersion, "source": rec_row.source,
        "paperSerialNo": rec_row.paperSerialNo, "unit": rec_row.unit,
        "people": {
            "receiver": {"id": permit.receiverId, "name": names.get(permit.receiverId or "")},
            "issuer": {"id": permit.issuerId, "name": names.get(permit.issuerId or "")},
            "areaIncharge": {"id": rec_row.areaInchargeId, "name": names.get(rec_row.areaInchargeId or "")},
        },
        "digitisedBy": names.get(rec_row.createdById) if rec_row.source == "PAPER_SCAN" else None,
        "record": {**clean, "closure": data.get("closure") or {}, "originalValidTo": data.get("originalValidTo")},
        "signatures": sigs,
        "handover": handover,
        "issues": [i.as_dict() for i in issues],
        "gasVerdicts": [jsl_cwp.gas_row_verdict(g, hot_work="HOT_WORK" in clean["workTypes"]).__dict__
                        for g in clean["gasLog"]],
        "applicableBlocks": jsl_cwp.applicable_blocks(clean["workTypes"]),
        "scanWarnings": (rec_row.scanMeta or {}).get("warnings") if rec_row.source == "PAPER_SCAN" else None,
        "createdAt": _iso(rec_row.createdAt),
    }


# ── living sections ────────────────────────────────────────────────────────
async def add_gas_test(db: AsyncSession, user: User, permit: Permit, rec_row: PermitFormRecord,
                       row_in: dict[str, Any]) -> dict[str, Any]:
    from app.services.gas_test import record_gas_reading  # noqa: PLC0415

    if permit.status in (PermitStatus.CLOSED, PermitStatus.CANCELLED, PermitStatus.REJECTED):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Cannot add a gas test to a {permit.status.value} permit.")
    rows = jsl_cwp.clean_record({"workTypes": ["HOT_WORK"], "gasLog": [row_in]})["gasLog"]
    if not rows:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Enter at least the O2 and LEL readings.")
    row = rows[0]
    if not row.get("testerName"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Name the gas tester.")
    row["at"] = _iso(datetime.now(timezone.utc))
    if permit.status in (PermitStatus.ACTIVE, PermitStatus.SUSPENDED) and row["phase"] == "BEFORE_ISSUE":
        row["phase"] = "RETEST"
    data = dict(rec_row.data or {})
    hot = "HOT_WORK" in (data.get("workTypes") or [])
    verdict = jsl_cwp.gas_row_verdict(row, hot_work=hot)
    data["gasLog"] = [*(data.get("gasLog") or []), {**row, "recordedById": user.id}][-jsl_cwp.MAX_GAS_ROWS:]
    rec_row.data = data
    res = await record_gas_reading(db, permit_id=permit.id, user_id=user.id,
                                   readings=jsl_cwp.gas_readings_payload(row), instrument_serial=None,
                                   is_pre_entry=row["phase"] == "BEFORE_ISSUE")
    await db.flush()
    return {"ok": verdict.ok, "problems": verdict.problems, "autoSuspended": res.auto_suspended}


# ── hooks for the generic lifecycle ────────────────────────────────────────
async def area_incharge_id(db: AsyncSession, permit_id: str) -> str | None:
    rec = await load_record(db, permit_id)
    return rec.areaInchargeId if rec else None


async def format_certification_blocker(db: AsyncSession, permit: Permit) -> str | None:
    rec = await load_record(db, permit.id)
    if rec is None or rec.formatCode != jsl_cwp.FORMAT_CODE:
        return None
    data = rec.data or {}
    clean = jsl_cwp.clean_record(data)
    issues = jsl_cwp.errors(jsl_cwp.check_record(
        clean, valid_from=_db(permit.validFrom), valid_to=parse_dt(data.get("originalValidTo")) or _db(permit.validTo),
        location=permit.specificLocation or permit.location, work_description=permit.scopeOfWork))
    if not issues:
        return None
    return "The JSL work permit is not complete:\n• " + "\n• ".join(i.message for i in issues[:8])


async def completion_blocker(db: AsyncSession, permit: Permit, items: dict[str, Any] | None, outcome: str) -> str | None:
    rec = await load_record(db, permit.id)
    if rec is None or rec.formatCode != jsl_cwp.FORMAT_CODE:
        return None
    has_loto = bool(((rec.data or {}).get("loto") or {}).get("rows"))
    return jsl_cwp.closure_blocker(items, outcome=outcome, has_loto=has_loto)


async def save_closure_items(db: AsyncSession, permit: Permit, items: dict[str, Any] | None) -> None:
    rec = await load_record(db, permit.id)
    if rec is None or not items:
        return
    data = dict(rec.data or {})
    data["closure"] = {**(data.get("closure") or {}),
                       "receiverItems": {k: str(v).upper() for k, v in items.items() if k in jsl_cwp.CLOSURE_ITEM_CODES}}
    rec.data = data


async def is_named_format_issuer(db: AsyncSession, permit: Permit, user_id: str) -> bool:
    if permit.issuerId != user_id:
        return False
    rec = await load_record(db, permit.id)
    return rec is not None


async def is_format_permit(db: AsyncSession, permit_id: str) -> bool:
    return (await load_record(db, permit_id)) is not None


async def extension_blocker_for(db: AsyncSession, permit: Permit, new_valid_to: datetime,
                                same_workers: bool | None) -> str | None:
    rec = await load_record(db, permit.id)
    if rec is None or rec.formatCode != jsl_cwp.FORMAT_CODE:
        return None
    data = rec.data or {}
    original = parse_dt(data.get("originalValidTo")) or _db(permit.validTo)
    crew = (await db.execute(select(PermitCrewMember).where(PermitCrewMember.permitId == permit.id))).scalars().all()
    since = permit.activatedAt or permit.issuedAt
    crew_changed = any(c.removedAt is not None or (since and c.addedAt and _db(c.addedAt) > _db(since) + timedelta(minutes=5))
                       for c in crew)
    gas_needed = jsl_cwp.gas_test_applies(data.get("workTypes") or [], data.get("gasLog") or [])
    recent = (await db.execute(
        select(PermitGasTestReading.id).where(PermitGasTestReading.permitId == permit.id)
        .where(PermitGasTestReading.recordedAt >= datetime.now(timezone.utc) - timedelta(minutes=60))
        .where(PermitGasTestReading.isExceedance.is_(False)).limit(1)
    )).scalar_one_or_none()
    return jsl_cwp.extension_blocker(
        original_valid_to=original, current_valid_to=_db(permit.validTo), new_valid_to=_db(new_valid_to),
        same_workers=bool(same_workers), crew_changed=crew_changed, gas_needed=gas_needed, gas_retested=recent is not None,
    )
