"""PTW / LOTO / HIRA context for a candidate (docs/vision/ARCHITECTURE.md §7).

Split in two so the rules are testable without a database:

  • `evaluate(ContextInputs) -> ContextResult` — PURE. Every PTW/LOTO rule lives
    here, over rows already loaded.
  • `load_inputs(db, ...)` / `build(db, ...)` — the loader: reads the area's
    running permits (+ fire-watch controls + hazard annexures) and the zone
    equipment's open lockouts, then calls `evaluate`.

Definitions (Phase 0 A11–A13; the codebase has four "live permit" spellings, this
is the one the contract fixes):
  • live permit at t   = status ACTIVE and validFrom ≤ t < validTo (validTo read
                         live — approved extensions overwrite it in place), same areaId;
  • running permit     = ISSUED | ACTIVE | SUSPENDED (ptw_ops/derived.RUNNING_STATUSES);
  • hot work           = type HOT_WORK, effectiveRiskType HOT_WORK, or a HOT_WORK annexure;
  • fire watch         = fireWatchPersonId, or PermitControl(controlKey='fire_watch')
                         (the PTW Control Center's rule, ptw_ops/loaders.py);
  • active isolation   = LotoExecution.status ∈ OPEN_EXECUTION_STATUSES whose
                         procedure's equipmentId = the zone's equipmentId;
  • HIRA PPE           = UNSTRUCTURED everywhere (no structured PPE exists); the
                         required set is the binding's PTW-wizard codes, made
                         stricter (union) by a live permit's ppeChecklist.

Permit status is the status NOW: a late (store-and-forward) event is checked
against today's status and the event-time validity window. Lockouts carry no
history table, so isolation state is likewise as-of evaluation; both are stamped
(`evaluatedAt`) on the snapshot so the reviewer can see when it was taken.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from app.services.vision.templates import as_utc, max_severity, severity_rank

RUNNING_STATUSES = frozenset({"ISSUED", "ACTIVE", "SUSPENDED"})  # = ptw_ops.derived.RUNNING_STATUSES
LIVE_STATUS = "ACTIVE"
OPEN_LOTO = frozenset({"locks_applied", "verified", "work_in_progress", "locks_removed"})  # = models.loto

# Rules whose detection is a person inside a zone — the SIMOPS overlap check
# applies to these (a flame or a blocked exit is not a person working).
PERSON_IN_ZONE_RULES = frozenset({
    "PPE_HELMET_MISSING", "PPE_VEST_MISSING", "ZONE_INTRUSION", "PEDESTRIAN_OFF_WALKWAY",
    "WORK_AT_HEIGHT_NO_HARNESS", "PHONE_NEAR_MACHINERY", "GUARD_ZONE_ENTRY_NO_LOTO",
})
# PPE rule → the PTW wizard code it detects (FE src/lib/ptw/wizard-config.ts).
PPE_RULE_CODE = {
    "PPE_HELMET_MISSING": "helmet",
    "PPE_VEST_MISSING": "high_vis",
    "WORK_AT_HEIGHT_NO_HARNESS": "harness",
}

FLAG_NO_ACTIVE_PERMIT = "NO_ACTIVE_PERMIT"
FLAG_FIREWATCH_UNCONFIRMED = "PERMIT_VALID_FIREWATCH_UNCONFIRMED"
FLAG_NO_ACTIVE_ISOLATION = "NO_ACTIVE_ISOLATION"
FLAG_EQUIPMENT_NOT_LINKED = "EQUIPMENT_NOT_LINKED"
FLAG_SIMOPS = "SIMOPS_OVERLAP"
FLAG_PERMIT_PPE = "PERMIT_PPE_REQUIRED"
SUPPRESS_REASON = "AUTHORISED_ACTIVITY"


@dataclass
class PermitRow:
    id: str
    number: str
    type: str
    status: str
    validFrom: datetime
    validTo: datetime
    areaId: str | None
    effectiveRiskType: str | None = None
    fireWatchPersonId: str | None = None
    controls: set[str] = field(default_factory=set)
    annexures: set[str] = field(default_factory=set)
    ppeChecklist: str | None = None

    @property
    def hot_work(self) -> bool:
        return "HOT_WORK" in (self.type, self.effectiveRiskType) or "HOT_WORK" in self.annexures

    @property
    def fire_watch(self) -> bool:
        return bool(self.fireWatchPersonId) or "fire_watch" in self.controls

    def live_at(self, t: datetime) -> bool:
        return self.status == LIVE_STATUS and as_utc(self.validFrom) <= t < as_utc(self.validTo)  # type: ignore[operator]

    def ppe_codes(self) -> set[str]:
        return parse_ppe_checklist(self.ppeChecklist)


@dataclass
class IsolationRow:
    id: str
    number: str
    status: str
    equipmentId: str | None
    procedureCode: str | None = None


@dataclass
class ContextInputs:
    rule_code: str
    at: datetime
    base_severity: str
    area_id: str | None
    zone_type: str | None = None
    zone_equipment_id: str | None = None
    binding_required_ppe: list[str] = field(default_factory=list)
    permits: list[PermitRow] = field(default_factory=list)
    isolations: list[IsolationRow] = field(default_factory=list)
    evaluated_at: datetime | None = None


@dataclass
class ContextResult:
    snapshot: dict[str, Any]
    flags: list[str]
    severity: str
    severity_raised: bool
    severity_reason: str | None
    suppress: bool
    suppression_reason: str | None


def parse_ppe_checklist(raw: str | None) -> set[str]:
    """`Permit.ppeChecklist` is TEXT holding a JSON `{code: bool}` over the wizard
    codes; tolerate a list, a comma string, or junk (→ empty)."""
    if not raw:
        return set()
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {s.strip().lower() for s in str(raw).split(",") if s.strip()}
    if isinstance(data, dict):
        return {str(k).strip().lower() for k, v in data.items() if v}
    if isinstance(data, list):
        return {str(x).strip().lower() for x in data if x}
    return set()


def _permit_view(p: PermitRow, t: datetime) -> dict[str, Any]:
    return {
        "id": p.id, "number": p.number, "type": p.type, "effectiveRiskType": p.effectiveRiskType,
        "status": p.status, "validFrom": as_utc(p.validFrom).isoformat(),  # type: ignore[union-attr]
        "validTo": as_utc(p.validTo).isoformat(), "liveAtFinding": p.live_at(t),  # type: ignore[union-attr]
        "live": p.live_at(t), "hotWork": p.hot_work, "fireWatchAssigned": p.fire_watch,
        "ppe": sorted(p.ppe_codes()), "requiredPpe": sorted(p.ppe_codes()), "href": f"/ptw/{p.id}",
    }


def evaluate(inp: ContextInputs) -> ContextResult:
    """Apply the PTW / LOTO / PPE context rules. Pure."""
    t = as_utc(inp.at)
    assert t is not None
    in_area = [p for p in inp.permits if inp.area_id and p.areaId == inp.area_id]
    running = [p for p in in_area if p.status in RUNNING_STATUSES]
    live = [p for p in in_area if p.live_at(t)]
    flags: list[str] = []
    notes: list[str] = []
    severity = inp.base_severity
    reason: str | None = None
    suppress = False
    code = inp.rule_code

    def raise_to(target: str, why: str) -> None:
        nonlocal severity, reason
        if severity_rank(target) > severity_rank(severity):
            severity = target
            reason = why

    # ── hot work ──
    if code == "HOT_WORK_NO_PERMIT":
        live_hot = [p for p in live if p.hot_work]
        if not live_hot:
            flags.append(FLAG_NO_ACTIVE_PERMIT)
            raise_to("HIGH", "Vision context: no live hot-work permit covered the area when hot work was seen.")
            notes.append("No live hot-work permit in the area at the time of the finding.")
        elif any(p.fire_watch for p in live_hot):
            suppress = True
            notes.append("Live hot-work permit with an assigned fire watch — authorised activity.")
        else:
            flags.append(FLAG_FIREWATCH_UNCONFIRMED)
            notes.append("Live hot-work permit, but no fire watch recorded on it.")

    # ── machine guard / LOTO ──
    active_iso: list[IsolationRow] = []
    if code == "GUARD_ZONE_ENTRY_NO_LOTO":
        if not inp.zone_equipment_id:
            flags.extend([FLAG_EQUIPMENT_NOT_LINKED, FLAG_NO_ACTIVE_ISOLATION])
            raise_to("HIGH", "Vision context: the guard zone has no equipment link, so no isolation could be confirmed.")
        else:
            active_iso = [i for i in inp.isolations
                          if i.equipmentId == inp.zone_equipment_id and i.status in OPEN_LOTO]
            if active_iso:
                suppress = True
                notes.append("Active LOTO isolation on the zone's equipment — authorised entry.")
            else:
                flags.append(FLAG_NO_ACTIVE_ISOLATION)
                raise_to("HIGH", "Vision context: no active LOTO isolation on the guarded equipment at entry.")

    # ── SIMOPS ──
    if code in PERSON_IN_ZONE_RULES and len(live) >= 2:
        flags.append(FLAG_SIMOPS)
        notes.append(f"{len(live)} permits live in the area at the same time.")

    # ── PPE (HIRA is unstructured; binding ∪ live permits) ──
    binding_ppe = {c.strip().lower() for c in (inp.binding_required_ppe or []) if c}
    permit_ppe: set[str] = set()
    for p in live:
        permit_ppe |= p.ppe_codes()
    required = binding_ppe | permit_ppe
    if binding_ppe and permit_ppe - binding_ppe:
        ppe_source = "BINDING+PERMIT"
    elif permit_ppe and not binding_ppe:
        ppe_source = "PERMIT"
    elif binding_ppe:
        ppe_source = "BINDING"
    else:
        ppe_source = "RULE_DEFAULT"
    detected = PPE_RULE_CODE.get(code)
    if detected and detected in permit_ppe:
        flags.append(FLAG_PERMIT_PPE)

    if suppress:
        severity, reason = inp.base_severity, None

    iso_view = [
        {"id": i.id, "number": i.number, "status": i.status, "procedureName": i.procedureCode,
         "equipmentId": i.equipmentId, "href": f"/loto/executions/{i.id}"}
        for i in (active_iso or [i for i in inp.isolations
                                 if i.equipmentId == inp.zone_equipment_id and i.status in OPEN_LOTO])
    ]
    evaluated = as_utc(inp.evaluated_at or datetime.now(timezone.utc)).isoformat()  # type: ignore[union-attr]
    snapshot = {
        "version": 1,
        # flat keys the review UI reads (frontend CandidateContext); the nested
        # ptw / loto / hira blocks below carry the same facts in full
        "permits": [_permit_view(p, t) for p in running],
        "isolations": iso_view,
        "hira_ppe": "UNSTRUCTURED",
        "hiraPpe": "UNSTRUCTURED",
        "requiredPpe": sorted(required),
        "reasons": notes,
        "builtAt": evaluated,
        "evaluatedAt": evaluated,
        "findingAt": t.isoformat(),
        "areaId": inp.area_id,
        "ptw": {
            "livePermits": [_permit_view(p, t) for p in live],
            "runningPermits": [_permit_view(p, t) for p in running],
            "hotWorkLive": any(p.hot_work for p in live),
            "definition": "live = status ACTIVE and validFrom <= t < validTo, same area",
        },
        "loto": {
            "equipmentId": inp.zone_equipment_id,
            "activeIsolations": iso_view,
            "checked": code == "GUARD_ZONE_ENTRY_NO_LOTO" or bool(inp.zone_equipment_id),
        },
        "hira": {
            "hira_ppe": "UNSTRUCTURED",
            "requiredPpe": sorted(required),
            "requiredPpeSource": ppe_source,
            "detectedPpe": detected,
        },
        "notes": notes,
        "flags": list(flags),
        "severity": {
            "base": inp.base_severity, "final": severity,
            "raised": severity != inp.base_severity, "reason": reason,
        },
        "suppressed": suppress,
    }
    return ContextResult(
        snapshot=snapshot, flags=flags, severity=severity,
        severity_raised=severity != inp.base_severity and not suppress,
        severity_reason=reason, suppress=suppress,
        suppression_reason=SUPPRESS_REASON if suppress else None,
    )


# ── loader ───────────────────────────────────────────────────────────────────
async def load_permits(db: Any, *, plant_id: str, area_id: str | None) -> list[PermitRow]:
    """Running permits in the area (a live permit is always running). Small set:
    validity is filtered in Python so no naive/aware datetime crosses the wire."""
    if not area_id:
        return []
    from sqlalchemy import select  # noqa: PLC0415

    from app.models.permit import Permit, PermitHazardAnnexure, PermitStatus  # noqa: PLC0415
    from app.models.ptw_ops import PermitControl  # noqa: PLC0415

    rows = (await db.execute(
        select(Permit.id, Permit.number, Permit.type, Permit.status, Permit.validFrom, Permit.validTo,
               Permit.areaId, Permit.effectiveRiskType, Permit.fireWatchPersonId, Permit.ppeChecklist)
        .where(Permit.plantId == plant_id, Permit.areaId == area_id, Permit.isDeleted.is_(False))
        .where(Permit.status.in_([PermitStatus(s) for s in sorted(RUNNING_STATUSES)]))
    )).all()
    if not rows:
        return []
    ids = [r.id for r in rows]
    controls: dict[str, set[str]] = {}
    for pid, key in (await db.execute(
        select(PermitControl.permitId, PermitControl.controlKey).where(PermitControl.permitId.in_(ids))
    )).all():
        controls.setdefault(pid, set()).add(key)
    annex: dict[str, set[str]] = {}
    for pid, ht in (await db.execute(
        select(PermitHazardAnnexure.permitId, PermitHazardAnnexure.hazardType)
        .where(PermitHazardAnnexure.permitId.in_(ids))
    )).all():
        annex.setdefault(pid, set()).add(str(getattr(ht, "value", ht)))

    def s(v: Any) -> str | None:
        return None if v is None else str(getattr(v, "value", v))

    return [
        PermitRow(
            id=r.id, number=r.number, type=s(r.type) or "", status=s(r.status) or "",
            validFrom=as_utc(r.validFrom), validTo=as_utc(r.validTo), areaId=r.areaId,  # type: ignore[arg-type]
            effectiveRiskType=s(r.effectiveRiskType), fireWatchPersonId=r.fireWatchPersonId,
            controls=controls.get(r.id, set()), annexures=annex.get(r.id, set()), ppeChecklist=r.ppeChecklist,
        )
        for r in rows
    ]


async def load_isolations(db: Any, *, equipment_id: str | None) -> list[IsolationRow]:
    if not equipment_id:
        return []
    from sqlalchemy import select  # noqa: PLC0415

    from app.models.loto import LotoExecution, LotoProcedure  # noqa: PLC0415

    rows = (await db.execute(
        select(LotoExecution.id, LotoExecution.number, LotoExecution.status, LotoProcedure.equipmentId,
               LotoProcedure.procedureCode)
        .join(LotoProcedure, LotoProcedure.id == LotoExecution.procedureId)
        .where(LotoProcedure.equipmentId == equipment_id, LotoExecution.isDeleted.is_(False))
        .where(LotoExecution.status.in_(sorted(OPEN_LOTO)))
    )).all()
    return [IsolationRow(id=r.id, number=r.number, status=r.status, equipmentId=r.equipmentId,
                         procedureCode=r.procedureCode) for r in rows]


async def build(
    db: Any, *, rule_code: str, plant_id: str, area_id: str | None, at: datetime, base_severity: str,
    zone_type: str | None = None, zone_equipment_id: str | None = None,
    binding_required_ppe: list[str] | None = None, now: datetime | None = None,
) -> ContextResult:
    """Load the rows a candidate's context depends on and evaluate the rules."""
    permits = await load_permits(db, plant_id=plant_id, area_id=area_id)
    needs_loto = rule_code == "GUARD_ZONE_ENTRY_NO_LOTO" or zone_type == "MACHINE_GUARD"
    isolations = await load_isolations(db, equipment_id=zone_equipment_id) if needs_loto else []
    return evaluate(ContextInputs(
        rule_code=rule_code, at=at, base_severity=base_severity, area_id=area_id, zone_type=zone_type,
        zone_equipment_id=zone_equipment_id, binding_required_ppe=list(binding_required_ppe or []),
        permits=permits, isolations=isolations, evaluated_at=now,
    ))


__all__ = [
    "ContextInputs", "ContextResult", "IsolationRow", "PERSON_IN_ZONE_RULES", "PermitRow",
    "build", "evaluate", "load_isolations", "load_permits", "max_severity", "parse_ppe_checklist",
]
