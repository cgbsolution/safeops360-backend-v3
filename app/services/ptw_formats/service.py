"""Plant permit formats: create, digitise from paper, read, and the lifecycle hooks.

Two ways in, one permit out:

  create_digital()  the receiver fills the JSL form in the tool and signs the
                    declaration; the permit enters the JSL chain at the Issuer
                    (Receiver → Issuer → Area In-charge → Receiver accepts →
                    Receiver declares done → Issuer handback → Area In-charge closes).
  import_paper()    a filled-in paper permit, read by the scan and checked by a
                    person, becomes the same permit. A paper permit is run on
                    paper, so it skips the approval steps in the tool (decided
                    with the client 2026-12-07): it starts Active (issued on
                    paper). A paper whose closure is already signed or dated is
                    recorded straight as closed, tagged Late submitted (2026-12-11).
                    Paper signatures are recorded as such, never as digital ones.
                    Nothing on the form stops it (client, 2026-12-16): gaps are
                    alerts on the page and notes on the permit.
  close_from_paper() the closed paper is scanned again (closure_scan_review) and the
                    permit is closed: work completed, handed back and closed as
                    signed. A missing signature or tick is noted, not refused.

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
from datetime import date, datetime, timedelta, timezone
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
from app.services.ptw_formats import jsl_cwp, ocr_accuracy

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


async def plant_code_name(db: AsyncSession, plant_id: str | None) -> tuple[str | None, str | None]:
    from app.models.plant import Plant  # noqa: PLC0415

    plant = await db.get(Plant, plant_id) if plant_id else None
    return (plant.code, plant.name) if plant else (None, None)


async def plant_definition(db: AsyncSession, plant_id: str | None, version: int | None = None) -> dict[str, Any]:
    """The form as that plant shows it (its own name; HRD / CRD units only at Jindal Hisar), in the
    wording of `version` (a stored record's paper; default the current one)."""
    code, name = await plant_code_name(db, plant_id)
    return jsl_cwp.definition(code, name, version)


async def unit_required(db: AsyncSession, plant_id: str | None) -> bool:
    """HRD / CRD is ticked only at Jindal Hisar."""
    code, _ = await plant_code_name(db, plant_id)
    return jsl_cwp.home_plant(code)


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


async def _user_departments(db: AsyncSession, ids: list[str | None]) -> dict[str, str]:
    """User id → the department on their account (User.department), where set."""
    wanted = sorted({i for i in ids if i})
    if not wanted:
        return {}
    rows = (await db.execute(select(User.id, User.department).where(User.id.in_(wanted)))).all()
    return {i: d for i, d in rows if d}


SIGNATORIES = (("receiver", "Permit Receiver"), ("issuer", "Permit Issuer"), ("areaIncharge", "Area In-charge"))
# A signature box on the paper -> whose it is.
SIGNATURE_ROLE = {"receiver": "receiver", "issuer": "issuer", "areaIncharge": "areaIncharge",
                  "closureReceiver": "receiver", "closureIssuer": "issuer", "closureAreaIncharge": "areaIncharge"}
_ROLE_ID = {"receiver": "receiverId", "issuer": "issuerId", "areaIncharge": "areaInchargeId"}


def _person_text(v: Any) -> str | None:
    s = " ".join(str(v or "").split())
    return s[:120] or None


def written_signatories(body: dict[str, Any], sigs: dict[str, Any]) -> dict[str, dict[str, str | None]]:
    """The Receiver, Issuer and Area In-charge of a paper permit: the name as written (in their
    declaration box, else their closure or back-side box) and the linked user, if any."""
    boxes = {"receiver": ("receiver", "closureReceiver", "checklistReceiver"),
             "issuer": ("issuer", "closureIssuer", "checklistIssuer"),
             "areaIncharge": ("areaIncharge", "closureAreaIncharge", "checklistAreaIncharge")}
    out: dict[str, dict[str, str | None]] = {}
    for key, _label in SIGNATORIES:
        name = next((n for b in boxes[key] if (n := _person_text((sigs.get(b) or {}).get("writtenName")))), None)
        uid = body.get(_ROLE_ID[key])
        out[key] = {"name": name, "userId": str(uid)[:64] if uid else None}
    return out


async def names_on_paper(db: AsyncSession, permit_ids: list[str]) -> dict[str, dict[str, str]]:
    """Permit id -> {receiver, issuer, areaIncharge: the name written on the paper}, for lists that
    otherwise only know user accounts. Empty when the format table is not there."""
    if not permit_ids:
        return {}
    try:
        async with db.begin_nested():
            rows = (await db.execute(
                select(PermitFormRecord.permitId, PermitFormRecord.data["people"])
                .where(PermitFormRecord.permitId.in_(permit_ids)).where(PermitFormRecord.source == "PAPER_SCAN")
            )).all()
    except Exception as e:  # noqa: BLE001
        log.warning("names on paper unavailable: %s", str(e)[:200])
        return {}
    return {pid: {k: v["name"] for k, v in people.items() if isinstance(v, dict) and v.get("name")}
            for pid, people in rows if isinstance(people, dict)}


def _department_text(v: Any) -> str | None:
    s = " ".join(str(v or "").split())
    return s[:120] or None


async def _master_ids(db: AsyncSession, plant_id: str, department_id: Any, contractor_id: Any) -> tuple[str | None, str | None]:
    """The department (of this plant) and contractor company picked on the form, or None for an
    id that is not one: the written text stays on the record either way."""
    from app.models.epc import ContractorCompany  # noqa: PLC0415
    from app.models.masters import Department  # noqa: PLC0415

    dep = str(department_id)[:64] if department_id else None
    con = str(contractor_id)[:64] if contractor_id else None
    if dep:
        dep = (await db.execute(select(Department.id).where(Department.id == dep, Department.plantId == plant_id))
               ).scalar_one_or_none()
    if con:
        con = (await db.execute(select(ContractorCompany.id).where(ContractorCompany.id == con))).scalar_one_or_none()
    return dep, con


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
    valid_from: datetime, valid_to: datetime, receiver_id: str | None, issuer_id: str | None,
    department_id: str | None, contractor_company_id: str | None, shift_id: str | None,
    gps: tuple[float | None, float | None] = (None, None),
    hira: tuple[str | None, str | None] = (None, None),
    paper: bool = False,
):
    """`paper`: a digitised paper permit, whose receiver and issuer may have no user account."""
    from app.schemas.permit import (  # noqa: PLC0415
        CrewMemberInput,
        GasTestParameterSpec,
        GasTestPlanInput,
        HazardAnnexureInput,
        IsolationInput,
        PaperPermitCreate,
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
    return (PaperPermitCreate if paper else PermitCreate)(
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
                                  work_description=body.get("workDescription"),
                                  require_unit=await unit_required(db, plant_id))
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
    dep_id, con_id = await _master_ids(db, plant_id, body.get("departmentId"), body.get("contractorCompanyId"))

    payload = build_permit_create(
        rec, plant_id=plant_id, area_id=body.get("areaId"), location=body.get("location") or "",
        work_description=body.get("workDescription") or "", valid_from=vf, valid_to=vt,
        receiver_id=user.id, issuer_id=issuer_id, department_id=dep_id,
        contractor_company_id=con_id, shift_id=await _shift_id_for(db, rec["shift"]),
        gps=(body.get("gpsLatitude"), body.get("gpsLongitude")),
        hira=(body.get("hiraEntryId") or None, body.get("hiraEntryHazardId") or None),
    )
    opts = CreateOptions(attach_annexures=False, workflow_record_type=jsl_cwp.WORKFLOW_RECORD_TYPE, start_workflow=False)
    permit = await create_permit_record(db, payload, user, opts)

    now = datetime.now(timezone.utc)
    sig = sig_img
    data = {**rec, "originalValidTo": _iso(vt), "signatures": {
        "receiver": {"name": user.name, "userId": user.id, "at": _iso(now), "source": "DIGITAL", "signatureImage": sig,
                     "department": _department_text(getattr(user, "department", None))},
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


SERIAL_MISSING = ("No PTW serial no. was entered, so the system cannot tell if this paper permit is registered "
                  "twice.")


def duplicate_message(serial: Any, dup: Permit, *, closed_paper: bool = False) -> str:
    """Said as an alert: since 2026-12-16 a paper already in the system is pointed out, not refused."""
    if closed_paper and dup.status in PAPER_CLOSABLE:
        return (f"Paper permit no. {str(serial).strip()} is already in the system as {dup.number}, still open. "
                f"Better to open {dup.number} and close it there with this closed paper.")
    if dup.status == PermitStatus.CLOSED:
        return (f"Paper permit no. {str(serial).strip()} is already recorded as {dup.number}, closed. "
                "Nothing more is needed for this paper.")
    return (f"Paper permit no. {str(serial).strip()} is already digitised as {dup.number}. "
            "Open that permit instead; saving this one makes a second copy.")


PAPER_DEFAULT_HOURS = 8


def _utcnow() -> datetime:
    """The clock import_paper goes by (tests pin it: a paper's year is judged against it)."""
    return datetime.now(timezone.utc)


def settle_paper_year(vf: datetime | None, vt: datetime | None, doc_date: Any, sigs: dict[str, Any],
                      now: datetime) -> tuple[datetime | None, datetime | None, list[str]]:
    """A year read wrongly is never recorded. Paper 03 (PTW-JSL-HSR-00012, 2026-12-16) was saved valid
    on 17/12/2025: its signature dates carry no year, the reader made up 2025, and the review went
    through with it although the Date at the top said 16/12/2026. Against the Date at the top of the
    paper (else today), a From, To or signature date about a year away gets the year it was written in
    (jsl_cwp.year_fixed: only the year changes; an old paper keeps its date). From and To move
    together. In place for `sigs`; every change is a note kept on the permit."""
    try:
        doc = date.fromisoformat(str(doc_date)[:10]) if doc_date else None
    except ValueError:
        doc = None
    ref = doc or now.astimezone(LOCAL_TZ).date()
    against = f"the Date at the top of the paper ({ref:%d/%m/%Y})" if doc else f"today ({ref:%d/%m/%Y})"
    notes: list[str] = []

    def fixed(when: datetime) -> tuple[datetime, date, date] | None:
        day = when.astimezone(LOCAL_TZ).date()
        c = jsl_cwp.year_fixed(day, ref)
        return (when + (c - day), day, c) if c else None

    if vf is not None and (f := fixed(vf)):
        vf, was, new = f
        if vt is not None:
            vt = vt + (new - was)
        notes.append(f"The From date on the form was {was:%d/%m/%Y}, a year away from {against}; recorded as "
                     f"{new:%d/%m/%Y} with the same times.")
    elif vt is not None and (f := fixed(vt)):
        vt, was, new = f
        notes.append(f"The To date on the form was {was:%d/%m/%Y}, a year away from {against}; recorded as "
                     f"{new:%d/%m/%Y}.")
    for key, label in (*jsl_cwp.DECLARATION_KEYS, *jsl_cwp.CLOSURE_SIGNATURE_KEYS, ("lotoConfirm", "LOTO confirmation")):
        s = sigs.get(key)
        when = parse_dt(s.get("at")) if isinstance(s, dict) else None
        if when is not None and (f := fixed(when)):
            sigs[key] = {**s, "at": f[0].astimezone(LOCAL_TZ).strftime("%Y-%m-%dT%H:%M")}
            notes.append(f"{label} date on the form was {f[1]:%d/%m/%Y}, a year away from {against}; recorded as "
                         f"{f[2]:%d/%m/%Y}.")
    return vf, vt, notes


def settle_paper_window(vf: datetime | None, vt: datetime | None, sigs: dict[str, Any],
                        now: datetime) -> tuple[datetime, datetime, list[str]]:
    """From / To for a paper permit, which is recorded whatever the form holds (client, 2026-12-16:
    gaps on the paper are alerts, never a refusal). No From: the earliest declaration signature
    time, else now. A To before From on the same date: the same day on the 12-hour clock when that
    makes a window of up to 12 hours ("09:00 to 06:00" is 09:00-18:00, 2026-12-17: the paper says
    "09 to 06" and means 6 PM), else the next day (a night shift written on one date). No To, or
    one that still does not fit: From + 8 h. Every fill-in is a note kept on the permit."""
    notes: list[str] = []
    if vf is None:
        signed = sorted(t for k, _ in jsl_cwp.DECLARATION_KEYS if (t := parse_dt((sigs.get(k) or {}).get("at"))))
        vf = signed[0] if signed else now.replace(second=0, microsecond=0)
        notes.append(f"The 'From' date and time was not filled in; recorded as {jsl_cwp.local_text(vf)} "
                     + ("(the first declaration signature)." if signed else "(when it was digitised)."))
    pm = vt + timedelta(hours=12) if vt is not None else None
    if (vt is not None and pm is not None and vt <= vf < pm and pm - vf <= timedelta(hours=12)
            and vt.astimezone(LOCAL_TZ).date() == vf.astimezone(LOCAL_TZ).date()
            and 1 <= vt.astimezone(LOCAL_TZ).hour < 12):
        vt = pm
        notes.append(f"The 'To' time is earlier than 'From' on the same date; taken as {jsl_cwp.local_text(vt)}, "
                     "the same day (12-hour clock).")
    elif vt is not None and vt < vf and vt + timedelta(days=1) > vf:
        vt = vt + timedelta(days=1)
        notes.append(f"The 'To' time is earlier than 'From'; taken as the next day, {jsl_cwp.local_text(vt)} "
                     "(a night shift).")
    elif vt is None or vt <= vf:
        why = "was not filled in" if vt is None else "is not after 'From'"
        vt = vf + timedelta(hours=PAPER_DEFAULT_HOURS)
        notes.append(f"The 'To' date and time {why}; recorded as {jsl_cwp.local_text(vt)} "
                     f"({PAPER_DEFAULT_HOURS} hrs from 'From').")
    return vf, vt, notes


def paper_work_description(text: Any, serial: Any) -> tuple[str, str | None]:
    """The work description, at least 10 characters (the permit needs it). A shorter one is
    kept and marked as written on the paper; the note says so."""
    wd = str(text or "").strip()
    if len(wd) >= 10:
        return wd, None
    where = f"paper permit no. {str(serial).strip()}" if _serial_key(serial) else "the paper permit"
    filled = f"{wd} (as written on {where})" if wd else f"Work as written on {where}"
    return filled, f"The work description was not filled in fully; recorded as \"{filled}\"."


def drop_future_closure_times(sigs: dict[str, Any], now: datetime) -> list[str]:
    """A closure time later than now is a misread date: it is not recorded (the closure falls back
    to the permit's own times) and a note says so. In place."""
    notes = []
    for key, label in jsl_cwp.CLOSURE_SIGNATURE_KEYS:
        s = sigs.get(key)
        when = parse_dt((s or {}).get("at")) if isinstance(s, dict) else None
        if when is not None and when > now + timedelta(minutes=10):
            sigs[key] = {**s, "at": None}
            notes.append(f"{label} time on the paper ({jsl_cwp.local_text(when)}) is later than now, so it was not "
                         "recorded. Check the dates on the paper.")
    return notes


async def import_paper(db: AsyncSession, user: User, body: dict[str, Any]) -> dict[str, Any]:
    from app.routers.ptw import CreateOptions, create_permit_record  # noqa: PLC0415
    from app.services import workflow_engine  # noqa: PLC0415

    plant_id = body["plantId"]
    if await plant_format(db, plant_id) != jsl_cwp.FORMAT_CODE:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "This plant does not use the JSL Common Work Permit.")
    ready = await readiness(db)
    if not ready["ready"]:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, NOT_SET_UP)

    # Nothing on the form stops a paper permit being recorded (client, 2026-12-16: "only pop up
    # alerts, no breaker"). The page shows every gap as an alert before it is sent; here each gap
    # is recorded as it is, or filled in where the permit needs a value, and noted on the permit.
    now = _utcnow()
    notes: list[str] = []
    rec = jsl_cwp.clean_record(body.get("record"))
    sigs_in = body.get("signatures") if isinstance(body.get("signatures"), dict) else {}
    sigs_in = {k: (dict(v) if isinstance(v, dict) else v) for k, v in sigs_in.items()}  # body stays as sent
    # The three signatories are taken as written on the paper; a user account is linked only when
    # the person has one (client, 2026-12-12; until then all three had to be users).
    people = written_signatories(body, sigs_in)
    seen: set[str] = set()
    for key, label in SIGNATORIES:
        uid = people[key]["userId"]
        if uid and uid in seen:  # one account in two roles: the name written stands for the second
            people[key]["userId"] = None
            notes.append(f"The {label} was linked to the same user account as another signatory; recorded by the "
                         "name written only.")
        elif uid:
            seen.add(uid)
    linked = [p["userId"] for p in people.values() if p["userId"]]
    stage, stage_notes = jsl_cwp.paper_stage(sigs_in)
    # Closure already signed or dated on the paper: submitted after the job was closed. It is
    # recorded with everything on the paper straight as CLOSED (never open) and tagged late
    # submitted (client, 2026-12-11). A closure time later than now is a misread: not recorded.
    late = stage == "CLOSED"
    # A year about a year off the paper's own Date (else today) is a misread: never recorded (paper 03).
    vf, vt, year_notes = settle_paper_year(parse_dt(body.get("validFrom")), parse_dt(body.get("validTo")),
                                           rec.get("docDate"), sigs_in, now)
    notes += year_notes
    if late:
        notes += drop_future_closure_times(sigs_in, now)
    vf, vt, window_notes = settle_paper_window(vf, vt, sigs_in, now)
    notes += window_notes
    rebase_gas_dates(rec["gasLog"], vf)
    work_description, wd_note = paper_work_description(body.get("workDescription"), body.get("paperSerialNo"))
    issues = jsl_cwp.check_record(rec, valid_from=vf, valid_to=vt, location=body.get("location"),
                                  work_description=work_description,
                                  require_unit=await unit_required(db, plant_id))
    if wd_note:
        notes.append(wd_note)
    vi = jsl_cwp.validity_issue(vt, now, stage=stage)
    if vi:
        issues.insert(0, vi)
    di = jsl_cwp.paper_dates_issue(vf, sigs_in)
    if di:
        issues.insert(0, di)
    # The Date at the top of the paper against the From date: one of them misread (paper 12546).
    dates_checked = body.get("datesChecked") is True
    hi = jsl_cwp.header_date_issue(vf, rec.get("docDate"), checked=dates_checked)
    if hi:
        issues.insert(0, hi)
    if _serial_key(body.get("paperSerialNo")) is None:  # the duplicate check cannot work without it
        notes.append(SERIAL_MISSING)
    else:
        dup = await paper_duplicate(db, plant_id, body.get("paperSerialNo"), rec["unit"], vf)
        if dup is not None:
            notes.append("Recorded although: " + duplicate_message(body.get("paperSerialNo"), dup, closed_paper=late))
            log.info("ptw paper %s recorded again (already %s)", body.get("paperSerialNo"), dup.number)

    names = await _user_names(db, [*linked, user.id])
    for p in people.values():
        if p["userId"] not in names:  # no such account: the written name stands
            p["userId"] = None
        p["name"] = p["name"] or names.get(p["userId"] or "")
    unnamed = [label for key, label in SIGNATORIES if not people[key]["name"]]
    if unnamed:
        notes.append(f"The name of the {' and the '.join(unnamed)} was not filled in; recorded without it.")
    receiver_id, issuer_id, aic_id = (people[k]["userId"] for k, _ in SIGNATORIES)
    dep_id, con_id = await _master_ids(db, plant_id, body.get("departmentId"), body.get("contractorCompanyId"))
    payload = build_permit_create(
        rec, plant_id=plant_id, area_id=body.get("areaId"), location=body.get("location") or "",
        work_description=work_description, valid_from=vf, valid_to=vt,
        receiver_id=receiver_id, issuer_id=issuer_id, department_id=dep_id,
        contractor_company_id=con_id, shift_id=await _shift_id_for(db, rec["shift"]), paper=True,
    )
    opts = CreateOptions(paper_import=True, attach_annexures=False,
                         workflow_record_type=jsl_cwp.WORKFLOW_RECORD_TYPE, start_workflow=False)
    permit = await create_permit_record(db, payload, user, opts)

    # Paper signatures: who (as written, linked to a user if there is one), when (as written,
    # else a sensible default).
    def sig_at(key: str, fallback: datetime) -> datetime:
        return parse_dt((sigs_in.get(key) or {}).get("at")) or fallback

    end_default = min(vt, now)
    signatures: dict[str, Any] = {}
    for key, role in SIGNATURE_ROLE.items():
        if (sigs_in.get(key) or {}).get("signed"):
            fallback = vf if not key.startswith("closure") else end_default
            signatures[key] = {"name": _person_text((sigs_in.get(key) or {}).get("writtenName")) or people[role]["name"],
                               "userId": people[role]["userId"], "at": _iso(sig_at(key, fallback)),
                               "source": "PAPER", "writtenName": (sigs_in.get(key) or {}).get("writtenName"),
                               "department": _department_text((sigs_in.get(key) or {}).get("department"))}
    loto_sig = sigs_in.get("lotoConfirm") or {}
    if loto_sig.get("signed"):
        signatures["lotoConfirm"] = {"name": loto_sig.get("writtenName"), "at": _iso(sig_at("lotoConfirm", vf)),
                                     "source": "PAPER"}
    # "CHECKLIST VERIFIED BY" under the back side.
    for key in jsl_cwp.CHECKLIST_SIGNATURE_KEYS:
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
                             for k in ("date", "timeFrom", "timeTo", "receiverName", "issuerName")}
                            | {k: bool(h.get(k)) for k in ("receiverSigned", "issuerSigned")} | {"source": "PAPER"})

    warnings = notes + [i.message for i in issues] + stage_notes + opts.warnings
    by = names.get(user.id) or "a user"
    if late:
        # Recorded as the paper is: what the paper misses is noted, not refused.
        check = jsl_cwp.paper_closure_check(sigs_in, closure_items, has_loto=bool((rec.get("loto") or {}).get("rows")))
        if not check["complete"]:
            warnings.append("Recorded as closed although the paper is missing: " + "; ".join(check["missing"]) + ".")
    data = {**rec, "originalValidTo": _iso(vt), "signatures": signatures, "people": people,
            "closure": {"receiverItems": closure_items} if closure_items else {}, "handover": handover}
    if late:
        data["lateSubmitted"] = {"by": user.id, "byName": by, "at": _iso(now)}
    reader = body.get("scanMeta") if isinstance(body.get("scanMeta"), dict) else None
    db.add(PermitFormRecord(
        permitId=permit.id, formatCode=jsl_cwp.FORMAT_CODE, formatVersion=jsl_cwp.VERSION, source="PAPER_SCAN",
        paperSerialNo=(body.get("paperSerialNo") or None) and str(body.get("paperSerialNo"))[:60],
        unit=rec["unit"], areaInchargeId=aic_id, data=data, createdById=user.id,
        scanMeta={"warnings": warnings[:60], "stage": stage, "digitisedBy": user.id, "lateSubmitted": late,
                  "digitisedAt": _iso(now), "reader": reader,
                  **({"datesChecked": dates_checked} if hi else {}),
                  "manual": await _entered_by_hand(db, plant_id, body, reader)},
    ))
    await db.flush()
    await _add_gas_rows(db, permit, _gas_rows_for_db(rec), user.id)

    # ── position the workflow and the permit where the paper is ──
    comment = f"Signed on paper; digitised from the scanned permit by {by}."
    if late:
        comment = (f"Issued, worked and closed on paper; submitted late (after it was closed) and recorded "
                   f"directly as closed from the scanned closed paper by {by}.")
    elif not all((sigs_in.get(k) or {}).get("signed") for k in ("receiver", "issuer", "areaIncharge")):
        comment = (f"Recorded as issued on paper (not every declaration signature was on the scan); digitised by {by}. "
                   "The signatures are checked again when it is closed from the paper.")
    record_data = {"type": jsl_cwp.WORKFLOW_RECORD_TYPE, "baseType": permit.type.value, "plantId": permit.plantId,
                   "originatorId": permit.originatorId, "issuerId": issuer_id, "receiverId": receiver_id,
                   "areaInchargeId": aic_id, "flraRequired": False}
    common = dict(module="PTW", record_id=permit.id, record_number=permit.number,
                  record_title=permit.scopeOfWork[:120], record_data=record_data, initiator_id=user.id,
                  plant_id=permit.plantId)
    # No open task: an Active paper permit is closed by scanning the closed paper, not in the tool.
    await workflow_engine.initiate_at(db, **common, start_step_name=CLOSE_STEP, passed_step_comment=comment,
                                      create_task=False)
    await _apply_paper_state(db, permit, stage, signatures, closure_items, comment, user.id,
                             issuer_id=issuer_id, aic_id=aic_id, receiver_id=receiver_id)
    if late:
        await workflow_engine.complete_on_paper(db, module="PTW", record_id=permit.id, actor_id=user.id,
                                                comment=comment)
        log.info("ptw late-submitted closed paper %s recorded as %s by %s", body.get("paperSerialNo"),
                 permit.number, user.id)
    await db.flush()
    await db.refresh(permit)
    return {"id": permit.id, "number": permit.number, "status": permit.status.value, "stage": stage,
            "stageLabel": jsl_cwp.STAGE_LABEL[stage], "warnings": warnings, "lateSubmitted": late}


async def _entered_by_hand(db: AsyncSession, plant_id: str, body: dict[str, Any],
                           reader: dict[str, Any] | None) -> dict[str, Any] | None:
    """What was typed or corrected, against what the scan read (OCR Accuracy tab). None when the
    caller did not say what was read. Never stops a permit from being recorded."""
    from app.models.plant import Area  # noqa: PLC0415

    as_read = body.get("asRead") if isinstance(body.get("asRead"), dict) else None
    if as_read is None and (reader or {}).get("read") is not False:
        return None
    try:
        areas = {str(a) for a in (body.get("areaId"), (as_read or {}).get("areaId")) if a}
        rows = (await db.execute(select(Area.id, Area.name).where(Area.id.in_(areas), Area.plantId == plant_id))).all() \
            if areas else []
        return ocr_accuracy.compare(as_read, body, area_names={i: n for i, n in rows})
    except (TypeError, ValueError, KeyError, AttributeError) as e:
        log.warning("ptw ocr accuracy not recorded: %s", str(e)[:200])
        return None


async def _apply_paper_state(db: AsyncSession, permit: Permit, stage: str, sigs: dict[str, Any],
                             closure_items: dict[str, str], comment: str, user_id: str, *,
                             issuer_id: str | None, aic_id: str | None, receiver_id: str | None) -> None:
    """Bring the permit to `stage` (AREA_INCHARGE … CLOSED) as signed on the paper. Each step
    is written only if the permit has not passed it yet, so the same call positions a newly
    digitised permit and closes one digitised earlier (close_from_paper).

    A signatory with no user account has no id: the time is recorded, the "by" stays empty and no
    PermitApproval row is written (those are users' approvals; putting the person who scanned the
    paper there would say they approved it). Who signed is on the form record, as written."""
    def at(key: str) -> datetime:
        return parse_dt((sigs.get(key) or {}).get("at")) or _db(permit.validFrom)

    async def approved(step: str) -> bool:
        return (await db.execute(select(PermitApproval.id).where(PermitApproval.permitId == permit.id)
                                 .where(PermitApproval.step == step).where(PermitApproval.decision == "APPROVED")
                                 .limit(1))).scalar_one_or_none() is not None

    issuer_at, aic_at = at("issuer"), at("areaIncharge")
    if issuer_id and not await approved("ISSUER"):
        db.add(PermitApproval(permitId=permit.id, step="ISSUER", approverId=issuer_id, decision="APPROVED",
                              comments=comment, decidedAt=issuer_at))
    if permit.issuerApprovedAt is None:
        permit.issuerApprovedAt = issuer_at
    if permit.precautionsCertifiedAt is None:
        permit.precautionsCertifiedAt = issuer_at
        permit.precautionsCertifiedById = issuer_id
    if stage == "AREA_INCHARGE":
        permit.status = PermitStatus.SUBMITTED
        return
    if aic_id and not await approved(AREA_STEP):
        db.add(PermitApproval(permitId=permit.id, step=AREA_STEP, approverId=aic_id, decision="APPROVED",
                              comments=comment, decidedAt=aic_at))
    if permit.issuedAt is None:
        permit.issuedAt = aic_at
        permit.issuedById = aic_id
    if permit.activatedAt is None:
        permit.activatedAt = aic_at
        permit.activatedById = receiver_id
    isolations = (await db.execute(select(PermitIsolation).where(PermitIsolation.permitId == permit.id))).scalars().all()
    if "lotoConfirm" in sigs:
        for iso in isolations:
            if iso.isolationVerifiedAt is None:
                iso.isolationVerifiedAt = at("lotoConfirm")
                iso.isolationVerifiedById = user_id
    if stage == "ACTIVE":
        permit.executionState = PermitExecutionState.IN_PROGRESS
        permit.status = PermitStatus.ACTIVE
        return
    if permit.workCompletedAt is None:
        done_at = parse_dt((sigs.get("closureReceiver") or {}).get("at")) or min(_db(permit.validTo), datetime.now(timezone.utc))
        permit.workCompletedAt = permit.returnedAt = done_at
        permit.workCompletedById = permit.returnedById = receiver_id
        permit.outcome = (PermitOutcome.COMPLETED if closure_items.get("JOB_COMPLETED", "DONE") == "DONE"
                          else PermitOutcome.PARTIALLY_COMPLETED)
        permit.returnNotes = comment
        for iso in isolations:
            if iso.restoredAt is None:
                iso.restoredAt = done_at
                iso.restoredById = user_id
    done_at = _db(permit.workCompletedAt)
    permit.executionState = PermitExecutionState.COMPLETED
    permit.closureType = PermitClosureType.WORK_COMPLETED
    permit.status = PermitStatus.WORK_COMPLETED
    if stage == "WORK_COMPLETED":
        return
    if permit.siteVerifiedAt is None:
        permit.siteVerifiedAt = parse_dt((sigs.get("closureIssuer") or {}).get("at")) or done_at
        permit.siteVerifiedById = issuer_id
        permit.siteVerificationChecklist = {k: True for k in closure_items} or None
    hb_at = _db(permit.siteVerifiedAt)
    permit.status = PermitStatus.HANDBACK_INSPECTION
    if stage == "HANDBACK":
        return
    close_at = parse_dt((sigs.get("closureAreaIncharge") or {}).get("at")) or hb_at
    # Only a closure the Area In-charge signed is an approval (a paper closed without that
    # signature is recorded since 2026-12-16; the gap is in the notes, not an approval row).
    aic_signed = "closureAreaIncharge" in sigs and (sigs["closureAreaIncharge"] or {}).get("signed") is not False
    if aic_id and aic_signed and not await approved("CLOSURE"):
        db.add(PermitApproval(permitId=permit.id, step="CLOSURE", approverId=aic_id, decision="APPROVED",
                              comments=comment, decidedAt=close_at))
    permit.closedAt = close_at
    permit.closedById = aic_id
    permit.closingRemark = comment
    permit.status = PermitStatus.CLOSED


# Statuses a paper permit can be closed from by scanning the closed paper. EXPIRED: the
# scheduler marks an Active permit expired at its To time; the paper closes it all the same.
PAPER_CLOSABLE = (PermitStatus.SUBMITTED, PermitStatus.APPROVED, PermitStatus.ISSUED, PermitStatus.ACTIVE,
                  PermitStatus.SUSPENDED, PermitStatus.EXPIRED, PermitStatus.WORK_COMPLETED,
                  PermitStatus.HANDBACK_INSPECTION)


def _same_serial(a: Any, b: Any) -> bool:
    ka, kb = _serial_key(a), _serial_key(b)
    return ka is not None and ka == kb


def paper_closable(permit: Permit, rec_row: PermitFormRecord | None) -> str | None:
    """Why this permit cannot be closed from the paper, or None."""
    if rec_row is None or rec_row.formatCode != jsl_cwp.FORMAT_CODE or rec_row.source != "PAPER_SCAN":
        return "Only a permit digitised from a paper permit is closed from the paper."
    if permit.status not in PAPER_CLOSABLE:
        return f"This permit is {permit.status.value.replace('_', ' ').lower()}, so it cannot be closed."
    return None


def closure_review(permit: Permit, rec_row: PermitFormRecord, review: dict[str, Any],
                   held: dict[str, Any] | None = None) -> dict[str, Any]:
    """The closure read from the scanned paper, merged with what the permit already holds
    (`held`, from held_signatures; the record's paper signatures when not given), for the
    person closing it to check against the scan (nothing is saved)."""
    data = rec_row.data or {}
    held = held if held is not None else (data.get("signatures") or {})
    sigs: dict[str, Any] = {}
    for key, _label in (*jsl_cwp.DECLARATION_KEYS, *jsl_cwp.CLOSURE_SIGNATURE_KEYS):
        read = review["signatures"].get(key) or {}
        if key in held:  # already on the permit (from the paper when digitised, or given in the tool)
            sigs[key] = {"signed": True, "at": (held[key] or {}).get("at"), "writtenName": (held[key] or {}).get("writtenName"),
                         "fromPermit": True}
        else:
            sigs[key] = {"signed": bool(read.get("signed")), "at": read.get("at"), "writtenName": read.get("writtenName"),
                         "fromPermit": False}
    items = {k: v for k, v in (review.get("closure") or {}).get("items", {}).items()}
    has_loto = bool((data.get("loto") or {}).get("rows"))
    check = jsl_cwp.paper_closure_check(sigs, items, has_loto=has_loto, version=rec_row.formatVersion)
    warnings = [review["dateCorrection"]] if review.get("dateCorrection") else []
    read_serial = review.get("paperSerialNo")
    if rec_row.paperSerialNo and read_serial and not _same_serial(read_serial, rec_row.paperSerialNo):
        warnings.append(f"This scan is paper permit no. {read_serial}, but this permit was digitised from no. "
                        f"{rec_row.paperSerialNo}. Scan the right paper, or correct the number if it was misread.")
    elif rec_row.paperSerialNo and not read_serial:
        warnings.append(f"The paper permit number could not be read. Check that this is paper no. {rec_row.paperSerialNo}.")
    return {"paperSerialNo": read_serial, "permitSerialNo": rec_row.paperSerialNo, "signatures": sigs,
            "closureItems": items, "check": check, "hasLoto": has_loto, "warnings": warnings}


async def close_from_paper(db: AsyncSession, user: User, permit: Permit, rec_row: PermitFormRecord,
                           body: dict[str, Any]) -> dict[str, Any]:
    """Close a paper permit as signed on the closed paper: the person closing it has checked
    the scan. A missing signature or closure tick, or another paper number, does not stop it
    (client, 2026-12-16: alerts only); what was missing is kept with the closure."""
    from app.services import workflow_engine  # noqa: PLC0415

    why = paper_closable(permit, rec_row)
    if why:
        raise HTTPException(status.HTTP_409_CONFLICT, why)
    now = datetime.now(timezone.utc)
    notes: list[str] = []
    if rec_row.paperSerialNo and not _same_serial(body.get("paperSerialNo"), rec_row.paperSerialNo):
        notes.append(f"Closed from paper no. {str(body.get('paperSerialNo') or '').strip() or '(not entered)'}; "
                     f"this permit was digitised from no. {rec_row.paperSerialNo}.")
    data = dict(rec_row.data or {})
    held = dict(data.get("signatures") or {})
    have = await held_signatures(db, permit, rec_row)
    sigs_in = body.get("signatures") if isinstance(body.get("signatures"), dict) else {}
    sigs = {}
    for key, _label in (*jsl_cwp.DECLARATION_KEYS, *jsl_cwp.CLOSURE_SIGNATURE_KEYS):
        sigs[key] = {"signed": True} if key in have else {"signed": bool((sigs_in.get(key) or {}).get("signed")),
                                                          "at": (sigs_in.get(key) or {}).get("at"),
                                                          "writtenName": (sigs_in.get(key) or {}).get("writtenName")}
    notes += drop_future_closure_times(sigs, now)
    items = {}
    for code, v in (body.get("closureItems") or {}).items():
        if code in jsl_cwp.CLOSURE_ITEM_CODES and str(v or "").upper() in ("DONE", "NA"):
            items[code] = str(v).upper()
    has_loto = bool((data.get("loto") or {}).get("rows"))
    check = jsl_cwp.paper_closure_check(sigs, items, has_loto=has_loto, version=rec_row.formatVersion)
    if not check["complete"]:
        notes.append("Closed although the paper is missing: " + "; ".join(check["missing"]) + ".")

    names = await _user_names(db, [permit.receiverId, permit.issuerId, rec_row.areaInchargeId, user.id])
    ids = {"receiver": permit.receiverId, "issuer": permit.issuerId, "areaIncharge": rec_row.areaInchargeId}
    written = data.get("people") or {}
    for key, s in sigs.items():
        if key in have:  # on the paper record already, or given in the tool (shown from there)
            continue
        if not s.get("signed"):  # not on the paper: not recorded as signed (it is in the notes)
            continue
        role = SIGNATURE_ROLE[key]
        uid = ids[role]
        fallback = _db(permit.validFrom) if not key.startswith("closure") else min(_db(permit.validTo), datetime.now(timezone.utc))
        held[key] = {"name": _person_text(s.get("writtenName")) or (written.get(role) or {}).get("name") or names.get(uid or ""),
                     "userId": uid, "at": _iso(parse_dt(s.get("at")) or fallback),
                     "source": "PAPER", "writtenName": s.get("writtenName")}
    by = names.get(user.id) or "a user"
    comment = f"Closed on paper; closed from the scanned closed paper permit by {by}."
    if not check["complete"]:
        comment += " Missing on the paper: " + "; ".join(check["missing"]) + "."
    data["signatures"] = held
    data["closure"] = {**(data.get("closure") or {}), "receiverItems": items}
    data["closedFromPaper"] = {"by": user.id, "byName": by, "at": _iso(now),
                               "paperSerialNo": body.get("paperSerialNo"),
                               "edited": [str(k)[:40] for k in (body.get("edited") or [])][:40],
                               **({"notes": notes} if notes else {})}
    rec_row.data = data
    # A closure time written in a box that is not signed still dates the closure.
    times = {**{k: {"at": s["at"], "signed": False} for k, s in sigs.items()
                if k not in have and not s.get("signed") and s.get("at")},
             **held}
    await _apply_paper_state(db, permit, "CLOSED", times, items, comment, user.id,
                             issuer_id=permit.issuerId,
                             # A permit from before names were kept, with no Area In-charge: the issuer's.
                             aic_id=rec_row.areaInchargeId or (None if written else permit.issuerId),
                             receiver_id=permit.receiverId)
    if permit.status == PermitStatus.CLOSED:
        permit.outcome = PermitOutcome.COMPLETED if check["outcome"] == "COMPLETED" else PermitOutcome.PARTIALLY_COMPLETED
    await workflow_engine.complete_on_paper(db, module="PTW", record_id=permit.id, actor_id=user.id, comment=comment)
    await db.flush()
    await db.refresh(permit)
    log.info("ptw paper permit %s closed from the paper by %s", permit.number, user.id)
    return {"id": permit.id, "number": permit.number, "status": permit.status.value, "outcome": permit.outcome.value
            if permit.outcome else None, "warnings": notes}


# ── read ───────────────────────────────────────────────────────────────────
def _merge_tool_signatures(sigs: dict[str, Any], permit: Permit, approvals: list[Any], names: dict[str, str]) -> None:
    """Adds the signatures given in the tool (approvals, work completed, handback) that the
    record does not already hold from the paper. In place."""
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


async def _approved(db: AsyncSession, permit_id: str) -> list[Any]:
    return list((await db.execute(
        select(PermitApproval).where(PermitApproval.permitId == permit_id)
        .where(PermitApproval.decision == "APPROVED").order_by(PermitApproval.decidedAt)
    )).scalars().all())


async def held_signatures(db: AsyncSession, permit: Permit, rec_row: PermitFormRecord) -> dict[str, Any]:
    """Every signature the permit already holds: from the paper when it was digitised, and
    given in the tool (a paper permit digitised before 2026-12-07 may have been approved in
    the tool). Closing from the paper does not ask for these again."""
    sigs = dict((rec_row.data or {}).get("signatures") or {})
    approvals = await _approved(db, permit.id)
    names = await _user_names(db, [a.approverId for a in approvals] + [permit.workCompletedById, permit.siteVerifiedById])
    _merge_tool_signatures(sigs, permit, approvals, names)
    return sigs


async def record_view(db: AsyncSession, permit: Permit, rec_row: PermitFormRecord) -> dict[str, Any]:
    data = rec_row.data or {}
    sigs = dict(data.get("signatures") or {})
    approvals = await _approved(db, permit.id)
    extensions = (await db.execute(
        select(PermitExtension).where(PermitExtension.permitId == permit.id).order_by(PermitExtension.requestedAt)
    )).scalars().all()
    ids = [permit.receiverId, permit.issuerId, rec_row.areaInchargeId, permit.workCompletedById,
           permit.siteVerifiedById, permit.closedById, rec_row.createdById]
    ids += [a.approverId for a in approvals] + [e.requestedById for e in extensions] + [e.approvedById for e in extensions]
    names = await _user_names(db, ids)
    _merge_tool_signatures(sigs, permit, approvals, names)
    # Signed in the tool: the department is the one on the signer's account.
    depts = await _user_departments(db, [s.get("userId") for s in sigs.values()
                                         if isinstance(s, dict) and s.get("source") == "DIGITAL"])
    for s in sigs.values():
        if isinstance(s, dict):
            s["hasImage"] = bool(s.pop("signatureImage", None))
            if s.get("source") == "DIGITAL" and not s.get("department") and depts.get(s.get("userId") or ""):
                s["department"] = depts[s["userId"]]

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
    clean = jsl_cwp.clean_record(data, rec_row.formatVersion)
    issues = jsl_cwp.check_record(clean, valid_from=_db(permit.validFrom), valid_to=parse_dt(data.get("originalValidTo")) or _db(permit.validTo),
                                  location=permit.specificLocation or permit.location, work_description=permit.scopeOfWork,
                                  require_unit=await unit_required(db, getattr(permit, "plantId", None)),
                                  version=rec_row.formatVersion)
    return {
        "format": rec_row.formatCode, "version": rec_row.formatVersion, "source": rec_row.source,
        "paperSerialNo": rec_row.paperSerialNo, "unit": rec_row.unit,
        # Paper: the name as written; `id` only when that person has a user account.
        "people": {key: {"id": uid, "name": ((data.get("people") or {}).get(key) or {}).get("name") or names.get(uid or "")}
                   for key, uid in (("receiver", permit.receiverId), ("issuer", permit.issuerId),
                                    ("areaIncharge", rec_row.areaInchargeId))},
        "digitisedBy": names.get(rec_row.createdById) if rec_row.source == "PAPER_SCAN" else None,
        "record": {**clean, "closure": data.get("closure") or {}, "originalValidTo": data.get("originalValidTo")},
        "signatures": sigs,
        "handover": handover,
        "issues": [i.as_dict() for i in issues],
        "gasVerdicts": [jsl_cwp.gas_row_verdict(g, hot_work="HOT_WORK" in clean["workTypes"]).__dict__
                        for g in clean["gasLog"]],
        "applicableBlocks": jsl_cwp.applicable_blocks(clean["workTypes"]),
        "scanWarnings": (rec_row.scanMeta or {}).get("warnings") if rec_row.source == "PAPER_SCAN" else None,
        # Paper permits are closed by scanning the closed paper (close_from_paper).
        "closedFromPaper": data.get("closedFromPaper") if rec_row.source == "PAPER_SCAN" else None,
        "lateSubmitted": data.get("lateSubmitted") if rec_row.source == "PAPER_SCAN" else None,
        "paperClosable": rec_row.source == "PAPER_SCAN" and paper_closable(permit, rec_row) is None,
        # How much of the scan was typed or corrected by hand (None: digitised before it was tracked).
        "manualEntry": ocr_accuracy.stored(rec_row.scanMeta) if rec_row.source == "PAPER_SCAN" else None,
        "createdAt": _iso(rec_row.createdAt),
    }


async def ocr_accuracy_view(db: AsyncSession, user: User, plant_id: str, days: int) -> dict[str, Any]:
    """The OCR Accuracy tab: the plant's digitised permits of the last `days`, newest first. The
    caller sees the same permits as in the register."""
    from app.services.access_scope import build_record_scope  # noqa: PLC0415
    from app.services.ptw_access import permit_party_clause  # noqa: PLC0415

    if not await table_ready(db):
        return {"days": days, "truncated": False, **ocr_accuracy.summarise([])}
    limit = 500
    scope = await build_record_scope(db, user.id, "PTW.READ")
    stmt = (select(Permit.id, Permit.number, Permit.status, PermitFormRecord.paperSerialNo, PermitFormRecord.createdAt,
                   PermitFormRecord.scanMeta, User.name)
            .join(PermitFormRecord, PermitFormRecord.permitId == Permit.id)
            .outerjoin(User, User.id == PermitFormRecord.createdById)
            .where(Permit.plantId == plant_id, Permit.isDeleted.is_(False))
            .where(PermitFormRecord.source == "PAPER_SCAN")
            .where(PermitFormRecord.createdAt >= datetime.now(timezone.utc) - timedelta(days=days)))
    stmt = scope.apply(stmt, Permit.plantId, owner=permit_party_clause(user.id),
                       department_col=Permit.departmentId, owner_always=True)
    rows = (await db.execute(stmt.order_by(PermitFormRecord.createdAt.desc()).limit(limit + 1))).all()
    return {"days": days, "truncated": len(rows) > limit, **ocr_accuracy.summarise([
        {"id": i, "number": number, "status": st.value, "paperSerialNo": serial, "createdAt": _db(created),
         "digitisedBy": by, "manual": ocr_accuracy.stored(meta)}
        for i, number, st, serial, created, meta, by in rows[:limit]])}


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
    # Checked on the paper the permit was made on: a draft-form permit still in approval keeps its rules.
    clean = jsl_cwp.clean_record(data, rec.formatVersion)
    issues = jsl_cwp.errors(jsl_cwp.check_record(
        clean, valid_from=_db(permit.validFrom), valid_to=parse_dt(data.get("originalValidTo")) or _db(permit.validTo),
        location=permit.specificLocation or permit.location, work_description=permit.scopeOfWork,
        require_unit=await unit_required(db, getattr(permit, "plantId", None)), version=rec.formatVersion))
    if not issues:
        return None
    return "The JSL work permit is not complete:\n• " + "\n• ".join(i.message for i in issues[:8])


async def completion_blocker(db: AsyncSession, permit: Permit, items: dict[str, Any] | None, outcome: str) -> str | None:
    rec = await load_record(db, permit.id)
    if rec is None or rec.formatCode != jsl_cwp.FORMAT_CODE:
        return None
    has_loto = bool(((rec.data or {}).get("loto") or {}).get("rows"))
    return jsl_cwp.closure_blocker(items, outcome=outcome, has_loto=has_loto, version=rec.formatVersion)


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
