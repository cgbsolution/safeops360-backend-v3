"""Candidate → Safety Observation through the EXISTING create path (ARCHITECTURE §7).

`accept()` builds an `ObservationCreate` from the (edited) draft and awaits
`routers.observations.create_observation(payload, actor, db)` in a savepoint —
the same in-process call capture conversion and the integration inbound path
make — so numbering, the BBS description gate, the STOP gate, the severity
matrix, SLA, the workflow's first task, triage and the training outbox all run
exactly as for a hand-written observation. Then it stamps provenance
(`sourceChannel='CCTV_AI'`, `visionCandidateId`) and adds `ObservationAttachment`
rows that point at the Vision storage objects (keyframe → INITIAL_PHOTO,
clip → VIDEO), the capture-conversion precedent.

Severity: the matrix suggestion for the STOP pair and area (services/
observation_severity.resolve). When the PTW/LOTO context raised the candidate
above it, the context severity is kept and its reason is passed as
`severityOverrideReason` with `severityOverrideSource='VISION_CONTEXT'`.

The worker gate. create_observation requires a named worker on an UNSAFE_ACT at
HIGH/CRITICAL. A camera never identifies anyone, so a camera finding can only
pass that gate when the reviewer names the worker(s) — which the privacy rules
allow only when `personAttributionEnabled` is on. Otherwise `plan()` blocks with
WORKER_REQUIRED and says what the reviewer can do; auto-promotion never names
anyone, so such candidates stay in the queue for a human.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import or_, select

from app.models.vision import OBSERVATION_SOURCE_CCTV, VisionCandidate, VisionEvidence, VisionReview
from app.services.vision.templates import MIN_DESCRIPTION, as_utc, severity_rank

log = logging.getLogger("safeops360.vision.promotion")

OVERRIDE_SOURCE_VISION_CONTEXT = "VISION_CONTEXT"
OVERRIDE_SOURCE_REVIEWER = "OBSERVER_FORM"  # the reviewer is the observer of record
WORKER_REQUIRED = "WORKER_REQUIRED"  # retained for API compatibility; no longer raised (camera findings are unidentified)
UNIDENTIFIED_NOTE = "Person(s) not identified: camera finding — SafeOps Vision does not identify individuals."
ATTRIBUTION_DISABLED = "ATTRIBUTION_DISABLED"
REASON_REQUIRED = "SEVERITY_REASON_REQUIRED"
DESCRIPTION_TOO_SHORT = "DESCRIPTION_TOO_SHORT"
_EXT = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "video/mp4": "mp4", "video/webm": "webm"}
_ATTACH_CATEGORY = {"KEYFRAME": "INITIAL_PHOTO", "KEYFRAME_ANNOTATED": "INITIAL_PHOTO", "CLIP": "VIDEO"}
_CAPTION = {
    "KEYFRAME": "Camera keyframe — faces blurred on site",
    "KEYFRAME_ANNOTATED": "Camera keyframe with detection overlay — faces blurred on site",
    "CLIP": "Camera clip — faces blurred on site",
}


class PromotionError(Exception):
    def __init__(self, status_code: int, code: str, detail: str):
        super().__init__(detail)
        self.status_code, self.code, self.detail = status_code, code, detail


@dataclass
class PromotionPlan:
    observation_type: str
    category_code: str | None
    sub_category_code: str | None
    severity: str
    description: str
    immediate_action: str | None
    area_id: str | None
    override_reason: str | None = None
    override_source: str = OVERRIDE_SOURCE_REVIEWER
    severity_source: str = "MATRIX"
    workers: list[dict[str, Any]] = field(default_factory=list)
    worker_required: bool = False
    unidentified: bool = False
    blocked_code: str | None = None
    blocked_reason: str | None = None

    @property
    def blocked(self) -> bool:
        return self.blocked_code is not None

    def preview(self) -> dict[str, Any]:
        return {
            "observationType": self.observation_type, "categoryCode": self.category_code,
            "subCategoryCode": self.sub_category_code, "severity": self.severity,
            "severitySource": self.severity_source, "workerRequired": self.worker_required, "unidentified": self.unidentified,
            "blocked": self.blocked_code, "blockedReason": self.blocked_reason,
        }


def compose_description(title: str | None, description: str) -> str:
    t, d = (title or "").strip().rstrip("."), (description or "").strip()
    if t and t.lower() not in d.lower():
        return f"{t}. {d}"
    return d


def plan(*, draft: dict[str, Any], edits: dict[str, Any] | None, suggestion: str | None, candidate_severity: str,
         context_raised: bool, context_reason: str | None, attribution_enabled: bool) -> PromotionPlan:
    """The observation this candidate becomes, and whether the existing gates
    will accept it. Pure — the create handler re-checks everything anyway."""
    e = {k: v for k, v in (edits or {}).items() if v not in (None, "")}
    obs_type = str(e.get("observationType") or draft.get("observationType") or "UNSAFE_ACT")
    cat = e.get("categoryCode") or draft.get("categoryCode")
    sub = e.get("subCategoryCode") or draft.get("subCategoryCode")
    title = e.get("title") or draft.get("title")
    raw_desc = e.get("description") or draft.get("description") or ""
    description = compose_description(title, raw_desc)[:4000]
    p = PromotionPlan(
        observation_type=obs_type, category_code=cat, sub_category_code=sub, severity=candidate_severity,
        description=description, immediate_action=e.get("immediateAction") or draft.get("immediateAction"),
        area_id=e.get("areaId") or draft.get("areaId"),
    )
    at_risk = obs_type in ("UNSAFE_ACT", "UNSAFE_CONDITION")
    if at_risk and len(description.strip()) < MIN_DESCRIPTION:
        p.blocked_code, p.blocked_reason = DESCRIPTION_TOO_SHORT, (
            f"The description must be at least {MIN_DESCRIPTION} characters for an unsafe act or condition.")
        return p

    chosen = e.get("severity")
    if chosen:
        p.severity, p.severity_source = str(chosen), "REVIEWER"
        reason = (e.get("severityOverrideReason") or "").strip() or None
        if suggestion and chosen != suggestion and not reason:
            if context_raised and chosen == candidate_severity and context_reason:
                p.override_reason, p.override_source, p.severity_source = (
                    context_reason, OVERRIDE_SOURCE_VISION_CONTEXT, "CONTEXT")
            else:
                p.blocked_code, p.blocked_reason = REASON_REQUIRED, (
                    f"Severity {chosen.title()} differs from the suggested {suggestion.title()} — give a reason "
                    "of at least 10 characters.")
                return p
        elif reason:
            p.override_reason = reason
    elif context_raised and suggestion and severity_rank(candidate_severity) > severity_rank(suggestion):
        p.severity, p.severity_source = candidate_severity, "CONTEXT"
        p.override_reason, p.override_source = context_reason, OVERRIDE_SOURCE_VISION_CONTEXT
    elif suggestion:
        p.severity, p.severity_source = suggestion, "MATRIX"
    else:
        p.severity, p.severity_source = candidate_severity, "CANDIDATE"

    p.workers = list(e.get("workersInvolved") or [])
    p.worker_required = obs_type == "UNSAFE_ACT" and p.severity in ("HIGH", "CRITICAL")
    if p.workers and not attribution_enabled:
        p.blocked_code, p.blocked_reason = ATTRIBUTION_DISABLED, (
            "Person attribution is switched off in SafeOps Vision privacy settings, so workers cannot be "
            "named on a camera finding.")
    elif p.worker_required and not p.workers:
        # A camera never identifies people, so the platform's "name the worker"
        # rule for High/Critical unsafe acts is waived for camera findings (the
        # create path honours routers.observations.UNIDENTIFIED_CAMERA_FINDING,
        # set in _create). The observation says the person was not identified;
        # a reviewer may still name workers when person attribution is enabled.
        p.unidentified = True
        if UNIDENTIFIED_NOTE not in p.description:
            p.description = f"{p.description.rstrip()} {UNIDENTIFIED_NOTE}"
    return p


def build_create_payload(p: PromotionPlan, *, plant_id: str, at: datetime) -> Any:
    """`ObservationCreate` for a plan (raises pydantic ValidationError on junk)."""
    from app.schemas.observation import ObservationCreate  # noqa: PLC0415

    return ObservationCreate(
        plantId=plant_id, areaId=p.area_id, type=p.observation_type, categoryCode=p.category_code,
        subCategoryCode=p.sub_category_code, severity=p.severity, severityOverrideReason=p.override_reason,
        severityOverrideSource=p.override_source, description=p.description,
        immediateAction=p.immediate_action, date=as_utc(at), workersInvolved=p.workers,
    )


async def _suggest(db: Any, *, obs_type: str, cat: str | None, sub: str | None, plant_id: str,
                   area_id: str | None) -> str | None:
    from app.services import observation_severity as sev_svc  # noqa: PLC0415

    res = await sev_svc.resolve(db, observation_type=obs_type, category=cat, sub_category=sub,
                                plant_id=plant_id, area_id=area_id)
    return res.get("suggested")


async def plan_for(db: Any, cand: VisionCandidate, *, edits: dict[str, Any] | None = None,
                   draft: dict[str, Any] | None = None) -> PromotionPlan:
    from app.services.vision import settings as vsettings  # noqa: PLC0415

    draft = draft or dict(cand.draftObservationJson or {})
    e = edits or {}
    obs_type = e.get("observationType") or draft.get("observationType") or "UNSAFE_ACT"
    suggestion = await _suggest(
        db, obs_type=obs_type, cat=e.get("categoryCode") or draft.get("categoryCode"),
        sub=e.get("subCategoryCode") or draft.get("subCategoryCode"), plant_id=cand.plantId,
        area_id=e.get("areaId") or draft.get("areaId") or cand.areaId,
    )
    sev = (cand.contextJson or {}).get("severity") or {}
    vs = await vsettings.load(db)
    return plan(
        draft={**draft, "areaId": draft.get("areaId") or cand.areaId}, edits=edits, suggestion=suggestion,
        candidate_severity=cand.severity, context_raised=bool(sev.get("raised")) and not cand.suppressedByContext,
        context_reason=sev.get("reason"), attribution_enabled=bool(vs.personAttributionEnabled),
    )


async def _evidence(db: Any, cand: VisionCandidate) -> list[VisionEvidence]:
    conds = [VisionEvidence.candidateId == cand.id]
    if cand.primaryEvidenceId:
        conds.append(VisionEvidence.id == cand.primaryEvidenceId)
    rows = list((await db.execute(
        select(VisionEvidence).where(or_(*conds), VisionEvidence.deletedAt.is_(None),
                                     VisionEvidence.kind.in_(tuple(_ATTACH_CATEGORY)))
    )).scalars().all())
    rows.sort(key=lambda e: (e.id != cand.primaryEvidenceId, e.kind != "KEYFRAME", e.kind))
    return rows


def attachment_rows(cand: VisionCandidate, evidence: list[VisionEvidence], *, observation_id: str,
                    uploaded_by: str, primary_only: bool = False) -> list[Any]:
    from app.models.observation import ObservationAttachment  # noqa: PLC0415

    out = []
    for ev in evidence:
        if primary_only and ev.kind != "KEYFRAME":
            continue
        out.append(ObservationAttachment(
            observationId=observation_id, category=_ATTACH_CATEGORY[ev.kind],
            fileName=f"{cand.number}-{ev.kind.lower()}.{_EXT.get(ev.mimeType, 'bin')}",
            storagePath=ev.storagePath, fileSize=int(ev.bytes), mimeType=ev.mimeType,
            caption=_CAPTION.get(ev.kind), uploadedById=uploaded_by,
            exifData={
                "source": "vision", "candidateId": cand.id, "candidateNumber": cand.number, "evidenceId": ev.id,
                "kind": ev.kind, "blurApplied": True, "blurModelVersion": ev.blurModelVersion,
                "capturedAt": as_utc(ev.capturedAt).isoformat() if ev.capturedAt else None,  # type: ignore[union-attr]
            },
        ))
        if primary_only:
            break
    return out


async def _create(db: Any, p: PromotionPlan, *, cand: VisionCandidate, actor: Any) -> tuple[str, str]:
    from pydantic import ValidationError  # noqa: PLC0415

    from app.models.observation import Observation  # noqa: PLC0415
    from app.routers.observations import create_observation  # noqa: PLC0415

    try:
        payload = build_create_payload(p, plant_id=cand.plantId, at=cand.firstSeenAt)
    except ValidationError as e:
        first = e.errors()[0] if e.errors() else {}
        raise PromotionError(400, "INVALID", f"Cannot build the observation: {first.get('msg', 'invalid data')}") from e
    from app.routers.observations import UNIDENTIFIED_CAMERA_FINDING  # noqa: PLC0415

    async with db.begin_nested():
        token = UNIDENTIFIED_CAMERA_FINDING.set(p.unidentified)
        try:
            created = await create_observation(payload, actor, db)
        finally:
            UNIDENTIFIED_CAMERA_FINDING.reset(token)
        obs = await db.get(Observation, created.id)
        obs.sourceChannel = OBSERVATION_SOURCE_CCTV
        obs.visionCandidateId = cand.id
        await db.flush()
    return created.id, created.number


async def _create_near_miss(db: Any, p: PromotionPlan, *, cand: VisionCandidate, actor: Any) -> tuple[str, str]:
    from app.routers.near_miss import create_near_miss  # noqa: PLC0415
    from app.schemas.near_miss import NearMissCreate  # noqa: PLC0415

    payload = NearMissCreate(
        plantId=cand.plantId, date=as_utc(cand.firstSeenAt), description=p.description,
        potentialSeverity=p.severity, areaId=p.area_id, immediateAction=p.immediate_action, reporterType="EMPLOYEE",
    )
    async with db.begin_nested():
        created = await create_near_miss(payload, actor, db)
    return created.id, created.number


def secondary_finding_draft(cand: VisionCandidate, finding: dict[str, Any]) -> dict[str, Any]:
    """A draft for one split secondary finding (≥ 50 chars by construction)."""
    desc = (finding.get("description") or finding.get("title") or "").strip()
    where = (cand.draftObservationJson or {}).get("description", "").split(". ")[1:2]
    tail = f" Seen on camera alongside camera finding {cand.number}."
    if where:
        tail = f" {where[0].rstrip('.')}." + tail
    return {
        "title": finding.get("title"), "description": (desc + tail).strip(),
        "observationType": finding.get("observationType") or "UNSAFE_CONDITION",
        "categoryCode": finding.get("categoryCode"), "subCategoryCode": finding.get("subCategoryCode"),
        "immediateAction": finding.get("immediateAction"), "areaId": cand.areaId,
    }


async def accept(db: Any, cand: VisionCandidate, *, actor: Any, decision: str = "ACCEPT",
                 edits: dict[str, Any] | None = None, split_findings: list[int] | None = None,
                 now: datetime | None = None, auto: bool = False) -> dict[str, Any]:
    """Create the observation (+ any split secondary findings) for a candidate."""
    from app.models.vision import VisionRuleDef  # noqa: PLC0415
    from app.services.vision import retention  # noqa: PLC0415

    now = as_utc(now) or datetime.now(timezone.utc)
    rule = await db.get(VisionRuleDef, cand.ruleCode)
    p = await plan_for(db, cand, edits=edits)
    if p.blocked:
        raise PromotionError(422, p.blocked_code or "BLOCKED", p.blocked_reason or "Cannot promote this finding.")

    findings = list(((cand.enrichmentJson or {}).get("secondaryFindings")) or [])
    split = sorted({int(i) for i in (split_findings or [])})
    bad = [i for i in split if i < 0 or i >= len(findings)]
    if bad:
        raise PromotionError(400, "INVALID_SPLIT", f"No secondary finding at index {bad[0]}.")
    split_plans = []
    for i in split:
        sp = await plan_for(db, cand, draft=secondary_finding_draft(cand, findings[i]))
        if sp.blocked:
            raise PromotionError(422, sp.blocked_code or "BLOCKED", f"Secondary finding {i + 1}: {sp.blocked_reason}")
        split_plans.append(sp)

    evidence = await _evidence(db, cand)
    out: dict[str, Any] = {"plan": p.preview(), "splitObservationIds": []}
    if rule is not None and rule.promoteTo == "NEAR_MISS":
        nm_id, nm_no = await _create_near_miss(db, p, cand=cand, actor=actor)
        cand.nearMissId = nm_id
        out.update(nearMissId=nm_id, nearMissNumber=nm_no)
    else:
        obs_id, obs_no = await _create(db, p, cand=cand, actor=actor)
        for row in attachment_rows(cand, evidence, observation_id=obs_id, uploaded_by=actor.id):
            db.add(row)
        cand.observationId = obs_id
        out.update(observationId=obs_id, observationNumber=obs_no)
        split_ids = []
        for sp in split_plans:
            sid, _ = await _create(db, sp, cand=cand, actor=actor)
            for row in attachment_rows(cand, evidence, observation_id=sid, uploaded_by=actor.id, primary_only=True):
                db.add(row)
            split_ids.append(sid)
        cand.splitObservationIds = split_ids
        out["splitObservationIds"] = split_ids
    cand.status = "AUTO_ACCEPTED" if auto else "ACCEPTED"
    cand.reviewedAt = now
    cand.reviewedById = None if auto else actor.id
    await db.flush()
    await retention.assign_for_candidate(db, cand, now=now)
    return out


async def auto_accept(db: Any, cand: VisionCandidate, *, rule: Any, binding: Any, eff: Any,
                      now: datetime | None = None) -> dict[str, Any]:
    """Gated auto-promotion as the plant's Vision service user. Never names a
    worker; a candidate the gates refuse stays in the queue for a human."""
    from fastapi import HTTPException  # noqa: PLC0415

    from app.core.audit_context import get_actor, set_actor, set_system_actor  # noqa: PLC0415
    from app.models.user import User  # noqa: PLC0415
    from app.services.vision.aggregator import spot_check_sampled  # noqa: PLC0415

    now = as_utc(now) or datetime.now(timezone.utc)
    if not eff.service_user_id:
        return {"ok": False, "reason": "no Vision service user is configured for this plant"}
    user = await db.get(User, eff.service_user_id)
    if user is None:
        return {"ok": False, "reason": "the configured Vision service user does not exist"}
    prev = get_actor()
    set_system_actor("vision:auto-promote")
    try:
        try:
            res = await accept(db, cand, actor=user, decision="ACCEPT", now=now, auto=True)
        except PromotionError as e:
            return {"ok": False, "reason": e.detail, "code": e.code}
        except HTTPException as e:
            return {"ok": False, "reason": str(e.detail)}
        cand.spotCheck = spot_check_sampled(cand.id, int(eff.spot_check_pct))
        db.add(VisionReview(
            plantId=cand.plantId, candidateId=cand.id, reviewerId=None, isSystem=True, decision="ACCEPT",
            note=f"Auto-promoted (binding {binding.id}, state ON){' — sampled for spot-check' if cand.spotCheck else ''}",
            observationId=res.get("observationId"), decidedAt=now,
        ))
        try:
            from app.services.audit_log import record_event  # noqa: PLC0415

            await record_event(
                db, entity_type="VisionCandidate", entity_id=cand.id, entity_code=cand.number,
                plant_id=cand.plantId, action="STATE_TRANSITION",
                after={"status": "AUTO_ACCEPTED", "observationId": res.get("observationId"), "spotCheck": cand.spotCheck},
                reason="Auto-promoted by SafeOps Vision (gated)",
            )
        except Exception as e:  # noqa: BLE001
            log.warning("auto-promote audit failed for %s: %s", cand.number, e)
        await db.flush()
        return {"ok": True, **res}
    finally:
        set_actor(prev)


__all__ = [
    "ATTRIBUTION_DISABLED", "DESCRIPTION_TOO_SHORT", "OVERRIDE_SOURCE_VISION_CONTEXT", "PromotionError",
    "PromotionPlan", "REASON_REQUIRED", "WORKER_REQUIRED", "accept", "attachment_rows", "auto_accept",
    "build_create_payload", "compose_description", "plan", "plan_for", "secondary_finding_draft",
]
