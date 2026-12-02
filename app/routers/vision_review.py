"""App-facing SafeOps Vision API — overview, review queue, performance, patrol,
analytics and dataset export (docs/vision/ARCHITECTURE.md §5, pipeline rows).

Every mutating endpoint loads its target, then calls `access.require(perm,
plant)` server-side before doing anything — independently of what the UI hides.
List endpoints are plant-scoped through `access.scope(...).apply(...)` and fail
closed. Errors are FastAPI `detail` strings. No response carries a model name,
token count, cost or latency.
"""

from __future__ import annotations

import base64
import json
import logging
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from sqlalchemy import and_, case, func, or_, select

from app.core.db import get_db
from app.core.deps import get_current_user
from app.models.user import User
from app.models.vision import (
    CANDIDATE_REVIEWABLE,
    VisionCamera,
    VisionCandidate,
    VisionClipAccessLog,
    VisionDetectionEvent,
    VisionEvidence,
    VisionPatrolRun,
    VisionPatrolSchedule,
    VisionReview,
    VisionRuleBinding,
    VisionRuleDef,
    VisionZone,
)
from app.schemas.vision_review import (
    AutoPromoteIn,
    BulkReviewIn,
    MergeIn,
    PatrolScheduleIn,
    PatrolSchedulePatch,
    ReviewIn,
)
from app.services.vision import access
from app.services.vision.templates import as_utc

router = APIRouter(prefix="/api/vision", tags=["vision-review"])
log = logging.getLogger("safeops360.vision.api")

VIEWS = ("my_areas", "high", "suppressed", "spot_check", "pending")
SEV_RANK = case(
    (VisionCandidate.severity == "CRITICAL", 3), (VisionCandidate.severity == "HIGH", 2),
    (VisionCandidate.severity == "MEDIUM", 1), else_=0,
)
_RANK = {"CRITICAL": 3, "HIGH": 2, "MEDIUM": 1, "LOW": 0}


# ── helpers ──────────────────────────────────────────────────────────────────
def _iso(dt: datetime | None) -> str | None:
    return as_utc(dt).isoformat() if dt else None  # type: ignore[union-attr]


def _parse_dt(v: str | None, name: str) -> datetime | None:
    if not v:
        return None
    try:
        return as_utc(datetime.fromisoformat(v.replace("Z", "+00:00")))
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"'{name}' must be an ISO date/time") from None


def _csv(v: str | None) -> list[str]:
    return [s.strip().upper() for s in (v or "").split(",") if s.strip()]


async def _read_scope(db: Any, user: User, plant_id: str | None, perm: str = access.READ) -> Any:
    if plant_id:
        await access.require(db, user.id, perm, plant_id)
    sc = await access.scope(db, user.id, perm)
    if not sc.all_plants and not sc.plant_ids:
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"Requires {perm}")
    return sc


async def _candidate(db: Any, candidate_id: str, *, lock: bool = False) -> VisionCandidate:
    c = await db.get(VisionCandidate, candidate_id, with_for_update=True) if lock else await db.get(VisionCandidate, candidate_id)
    if c is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Camera finding not found")
    return c


async def _tz(db: Any) -> str:
    from app.services.vision import settings as vsettings  # noqa: PLC0415

    return (await vsettings.load(db)).timezone or "Asia/Kolkata"


async def _labels(db: Any, cands: list[VisionCandidate]) -> dict[str, dict[str, str]]:
    from app.models.plant import Area  # noqa: PLC0415

    cam_ids = sorted({c.cameraId for c in cands})
    zone_ids = sorted({c.zoneId for c in cands if c.zoneId})
    area_ids = sorted({c.areaId for c in cands if c.areaId})
    from app.models.observation import Observation  # noqa: PLC0415

    obs_ids = sorted({c.observationId for c in cands if c.observationId})
    out: dict[str, dict[str, str]] = {"camera": {}, "zone": {}, "zoneType": {}, "area": {}, "rule": {}, "obs": {}}
    if cam_ids:
        out["camera"] = {c.id: c.name for c in (await db.execute(select(VisionCamera).where(VisionCamera.id.in_(cam_ids)))).scalars()}
    if zone_ids:
        for z in (await db.execute(select(VisionZone).where(VisionZone.id.in_(zone_ids)))).scalars():
            out["zone"][z.id], out["zoneType"][z.id] = z.name, z.zoneType
    if obs_ids:
        out["obs"] = dict((await db.execute(select(Observation.id, Observation.number).where(Observation.id.in_(obs_ids)))).all())
    if area_ids:
        out["area"] = {a.id: a.name for a in (await db.execute(select(Area).where(Area.id.in_(area_ids)))).scalars()}
    out["rule"] = {r.code: r.name for r in (await db.execute(select(VisionRuleDef))).scalars()}
    return out


def _summary(c: VisionCandidate, lb: dict[str, dict[str, str]]) -> dict[str, Any]:
    draft = c.draftObservationJson or {}
    return {
        "id": c.id, "number": c.number, "plantId": c.plantId,
        "cameraId": c.cameraId, "cameraName": lb["camera"].get(c.cameraId),
        "areaId": c.areaId, "areaName": lb["area"].get(c.areaId or ""),
        "zoneId": c.zoneId, "zoneName": lb["zone"].get(c.zoneId or ""), "zoneType": lb["zoneType"].get(c.zoneId or ""),
        "ruleCode": c.ruleCode, "ruleName": lb["rule"].get(c.ruleCode, c.ruleCode), "source": c.source,
        "status": c.status, "isOpen": c.isOpen, "severity": c.severity, "title": draft.get("title"),
        "draftTitle": draft.get("title"), "observationNumber": lb["obs"].get(c.observationId or ""),
        "thumbEvidenceId": None,
        "firstSeenAt": _iso(c.firstSeenAt), "lastSeenAt": _iso(c.lastSeenAt), "closedAt": _iso(c.closedAt),
        "eventCount": c.eventCount, "distinctTrackCount": c.distinctTrackCount, "peakConfidence": c.peakConfidence,
        "contextFlags": list(c.contextFlags or []), "suppressedByContext": c.suppressedByContext,
        "suppressionReason": c.suppressionReason, "enrichmentStatus": c.enrichmentStatus,
        "spotCheck": c.spotCheck, "spotCheckResult": c.spotCheckResult, "escalationState": c.escalationState,
        "primaryEvidenceId": c.primaryEvidenceId, "observationId": c.observationId, "nearMissId": c.nearMissId,
        "mergedIntoId": c.mergedIntoId, "patrolRunId": c.patrolRunId,
        "reviewedAt": _iso(c.reviewedAt), "reviewedById": c.reviewedById, "createdAt": _iso(c.createdAt),
    }


async def _user_names(db: Any, ids: list[str | None]) -> dict[str, str]:
    want = sorted({i for i in ids if i})
    if not want:
        return {}
    return dict((await db.execute(select(User.id, User.name).where(User.id.in_(want)))).all())


def _encode_cursor(c: VisionCandidate) -> str:
    raw = json.dumps({"r": _RANK.get(c.severity, 0), "t": _iso(c.firstSeenAt), "id": c.id})
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_cursor(cursor: str) -> tuple[int, datetime, str]:
    try:
        d = json.loads(base64.urlsafe_b64decode(cursor.encode()).decode())
        return int(d["r"]), as_utc(datetime.fromisoformat(d["t"])), str(d["id"])  # type: ignore[return-value]
    except Exception:  # noqa: BLE001
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid cursor") from None


def _http(e: Exception) -> HTTPException:
    return HTTPException(getattr(e, "status_code", 400), getattr(e, "detail", str(e)))


# ── overview ─────────────────────────────────────────────────────────────────
@router.get("/overview")
async def vision_overview(
    plantId: str | None = None, user: User = Depends(get_current_user), db: Any = Depends(get_db),
) -> dict:
    from app.services.vision import analytics  # noqa: PLC0415

    sc = await _read_scope(db, user, plantId)
    return await analytics.overview(db, scope=sc, plant_id=plantId, tz_name=await _tz(db))


# ── candidates: list / detail ────────────────────────────────────────────────
@router.get("/candidates")
async def list_candidates(
    plantId: str | None = None, areaId: str | None = None, cameraId: str | None = None,
    ruleCode: str | None = None, status_: str | None = Query(default=None, alias="status"),
    severity: str | None = None, date_from: str | None = Query(default=None, alias="from"),
    date_to: str | None = Query(default=None, alias="to"), flag: str | None = None,
    suppressed: bool | None = None, view: str | None = None, q: str | None = None, cursor: str | None = None,
    limit: int = Query(default=50, ge=1, le=200), age: str | None = None, reviewedFrom: str | None = None,
    user: User = Depends(get_current_user), db: Any = Depends(get_db),
) -> dict:
    """The review queue. Ordered severity desc, firstSeenAt asc; keyset cursor."""
    from app.models.plant import Area  # noqa: PLC0415
    from app.services.vision import analytics  # noqa: PLC0415

    sc = await _read_scope(db, user, plantId)
    if view and view not in VIEWS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"view must be one of {', '.join(VIEWS)}")
    statuses = _csv(status_)
    if not view and not statuses and suppressed is None and not flag:
        view = "pending"
    stmt = sc.apply(select(VisionCandidate), VisionCandidate)
    conds = []
    if plantId:
        conds.append(VisionCandidate.plantId == plantId)
    if areaId:
        conds.append(VisionCandidate.areaId == areaId)
    if cameraId:
        conds.append(VisionCandidate.cameraId == cameraId)
    if ruleCode:
        conds.append(VisionCandidate.ruleCode == ruleCode.upper())
    if statuses:
        conds.append(VisionCandidate.status.in_(statuses))
    if severity:
        conds.append(VisionCandidate.severity.in_(_csv(severity)))
    if (f := _parse_dt(date_from, "from")) is not None:
        conds.append(VisionCandidate.firstSeenAt >= f)
    if (t := _parse_dt(date_to, "to")) is not None:
        conds.append(VisionCandidate.firstSeenAt <= t)
    if (rf := _parse_dt(reviewedFrom, "reviewedFrom")) is not None:
        conds.append(VisionCandidate.reviewedAt >= rf)
    if flag:
        if flag.upper() == "ESCALATION_ACTIVE":
            conds.append(VisionCandidate.escalationState.in_(("NOTIFIED", "ESCALATED")))
        else:
            conds.append(VisionCandidate.contextFlags.any(flag.upper()))
    if suppressed is not None:
        conds.append(VisionCandidate.suppressedByContext.is_(bool(suppressed)))
    if age:
        try:
            after, before = analytics.age_bounds(age, datetime.now(timezone.utc))
        except ValueError as e:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e)) from None
        if after is not None:
            conds.append(VisionCandidate.createdAt > after)
        conds.append(VisionCandidate.createdAt <= before)
    if q:
        like = f"%{q.strip()}%"
        conds.append(or_(VisionCandidate.number.ilike(like), VisionCandidate.ruleCode.ilike(like)))
    if view == "pending":
        conds.append(VisionCandidate.status.in_(CANDIDATE_REVIEWABLE))
    elif view == "high":
        conds.append(VisionCandidate.status.in_(CANDIDATE_REVIEWABLE))
        conds.append(VisionCandidate.severity.in_(("HIGH", "CRITICAL")))
    elif view == "suppressed":
        conds.append(VisionCandidate.suppressedByContext.is_(True))
    elif view == "spot_check":
        conds.append(and_(VisionCandidate.status == "AUTO_ACCEPTED", VisionCandidate.spotCheck.is_(True),
                          VisionCandidate.spotCheckResult.is_(None)))
    elif view == "my_areas":
        mine = select(Area.id).where(Area.ownerUserId == user.id)
        conds.append(VisionCandidate.status.in_(CANDIDATE_REVIEWABLE))
        conds.append(or_(VisionCandidate.areaId.in_(mine),
                         and_(~select(Area.id).where(Area.ownerUserId == user.id).exists(),
                              VisionCandidate.plantId == (user.plantId or ""))))
    if conds:
        stmt = stmt.where(and_(*conds))
    total = int((await db.execute(select(func.count()).select_from(stmt.order_by(None).subquery()))).scalar() or 0)
    if cursor:
        r, t0, cid = _decode_cursor(cursor)
        stmt = stmt.where(or_(SEV_RANK < r, and_(SEV_RANK == r, VisionCandidate.firstSeenAt > t0),
                              and_(SEV_RANK == r, VisionCandidate.firstSeenAt == t0, VisionCandidate.id > cid)))
    rows = list((await db.execute(
        stmt.order_by(SEV_RANK.desc(), VisionCandidate.firstSeenAt.asc(), VisionCandidate.id.asc()).limit(limit + 1)
    )).scalars().all())
    more = len(rows) > limit
    rows = rows[:limit]
    lb = await _labels(db, rows)
    return {"items": [_summary(c, lb) for c in rows], "total": total,
            "nextCursor": _encode_cursor(rows[-1]) if more and rows else None, "view": view}


async def _detail(db: Any, c: VisionCandidate, user: User) -> dict[str, Any]:
    from app.models.observation import Observation  # noqa: PLC0415
    from app.models.vision import VisionCandidateEvent  # noqa: PLC0415
    from app.services.vision import promotion  # noqa: PLC0415

    lb = await _labels(db, [c])
    out = _summary(c, lb)
    events = (await db.execute(
        select(VisionDetectionEvent).join(VisionCandidateEvent, VisionCandidateEvent.eventId == VisionDetectionEvent.id)
        .where(VisionCandidateEvent.candidateId == c.id).order_by(VisionDetectionEvent.startedAt).limit(500)
    )).scalars().all()
    ev_rows = list((await db.execute(
        select(VisionEvidence).where(or_(VisionEvidence.candidateId == c.id, VisionEvidence.id == c.primaryEvidenceId))
        .order_by(VisionEvidence.capturedAt)
    )).scalars().all())
    reviews = (await db.execute(
        select(VisionReview).where(VisionReview.candidateId == c.id).order_by(VisionReview.decidedAt)
    )).scalars().all()
    obs_ids = [i for i in [c.observationId, *(c.splitObservationIds or [])] if i]
    obs = dict((await db.execute(select(Observation.id, Observation.number).where(Observation.id.in_(obs_ids)))).all()) \
        if obs_ids else {}
    plan = None
    try:
        plan = await promotion.plan_for(db, c) if c.status in CANDIDATE_REVIEWABLE else None
    except Exception as e:  # noqa: BLE001 — a preview must never break the detail
        log.warning("promotion preview failed for %s: %s", c.number, e)
    preview = plan.preview() if plan else None
    names = await _user_names(db, [r.reviewerId for r in reviews] + [c.escalationAckById, c.reviewedById])
    merged_into = await db.get(VisionCandidate, c.mergedIntoId) if c.mergedIntoId else None
    enrichment = {"status": c.enrichmentStatus, **{k: v for k, v in dict(c.enrichmentJson or {}).items()
                                                  if k in ("summary", "primary", "secondaryFindings", "note", "error",
                                                           "patrolFinding", "promptVersion")}}
    draft = dict(c.draftObservationJson or {})
    draft.setdefault("areaName", lb["area"].get(c.areaId or ""))
    if plan is not None:
        # The severity the observation will get (matrix suggestion, or the context's
        # raise with its reason) — so an edit form pre-filled from the draft passes the gate.
        draft["severity"] = plan.severity
        draft["severitySource"] = plan.severity_source
        if plan.override_reason:
            draft["severityOverrideReason"] = plan.override_reason
    out.update({
        "events": [{
            "id": e.id, "trackId": e.trackId, "trackCount": e.trackCount, "episodeUuid": e.episodeUuid,
            "zoneId": e.zoneId, "startedAt": _iso(e.startedAt), "endedAt": _iso(e.endedAt),
            "peakConfidence": e.peakConfidence, "framesCount": e.framesCount, "source": e.source,
            "payload": e.payloadJson or {}, "bbox": (e.payloadJson or {}).get("bbox"),
            "frameRatio": (e.payloadJson or {}).get("frameRatio"), "receivedAt": _iso(e.receivedAt),
        } for e in events],
        "evidence": [_evidence_ref(ev, c) for ev in ev_rows],
        "reviews": [{
            "id": r.id, "decision": r.decision, "rejectReason": r.rejectReason, "note": r.note,
            "reviewerId": r.reviewerId,
            "reviewerName": "SafeOps Vision (system)" if r.isSystem else names.get(r.reviewerId or ""),
            "isSystem": r.isSystem, "observationId": r.observationId, "mergedIntoId": r.mergedIntoId,
            "timeToDecisionMs": r.timeToDecisionMs, "decidedAt": _iso(r.decidedAt),
            "editedFieldsJson": r.editedFieldsJson, "editedFields": sorted((r.editedFieldsJson or {}).keys()),
        } for r in reviews],
        "context": c.contextJson or {}, "contextJson": c.contextJson or {},
        "enrichment": enrichment, "enrichmentJson": enrichment,
        "draft": draft, "draftObservationJson": draft,
        "promotion": preview,
        "observation": {"id": c.observationId, "number": obs.get(c.observationId or ""),
                        "href": f"/observations/{c.observationId}"} if c.observationId else None,
        "splitObservationIds": list(c.splitObservationIds or []),
        "splitObservations": [{"id": i, "number": obs.get(i), "href": f"/observations/{i}"}
                              for i in (c.splitObservationIds or [])],
        "mergedIntoNumber": merged_into.number if merged_into else None,
        "reviewedByName": names.get(c.reviewedById or ""),
        "escalation": {"state": c.escalationState, "level": c.escalationLevel,
                       "notifiedAt": _iso(c.escalationNotifiedAt), "ackAt": _iso(c.escalationAckAt),
                       "ackById": c.escalationAckById, "ackByName": names.get(c.escalationAckById or ""),
                       "alertId": c.alertId,
                       "log": ((c.contextJson or {}).get("escalation") or {}).get("log", [])},
    })
    if await access.allowed(db, user.id, access.PRIVACY_ADMIN, c.plantId):
        ids = [ev.id for ev in ev_rows]
        logs = (await db.execute(
            select(VisionClipAccessLog).where(VisionClipAccessLog.evidenceId.in_(ids))
            .order_by(VisionClipAccessLog.at.desc()).limit(200)
        )).scalars().all() if ids else []
        out["accessLog"] = [{"id": a.id, "evidenceId": a.evidenceId, "userId": a.userId, "action": a.action,
                             "ip": a.ip, "at": _iso(a.at)} for a in logs]
    return out


def _evidence_ref(ev: VisionEvidence, c: VisionCandidate) -> dict[str, Any]:
    return {"id": ev.id, "kind": ev.kind, "eventId": ev.eventId, "mimeType": ev.mimeType, "width": ev.width,
            "height": ev.height, "confidence": ev.confidence, "bytes": ev.bytes, "capturedAt": _iso(ev.capturedAt),
            "primary": ev.id == c.primaryEvidenceId, "deleted": ev.deletedAt is not None,
            "deletedAt": _iso(ev.deletedAt), "retentionUntil": _iso(ev.retentionUntil)}


@router.get("/candidates/{candidate_id}")
async def get_candidate(candidate_id: str, user: User = Depends(get_current_user), db: Any = Depends(get_db)) -> dict:
    c = await _candidate(db, candidate_id)
    await access.require(db, user.id, access.READ, c.plantId)
    return await _detail(db, c, user)


# ── review decisions ─────────────────────────────────────────────────────────
@router.post("/candidates/bulk-review")
async def bulk_review(body: BulkReviewIn, user: User = Depends(get_current_user), db: Any = Depends(get_db)) -> dict:
    """Reject several findings with one reason. There is no bulk accept."""
    from app.services.vision import review  # noqa: PLC0415

    ids = list(dict.fromkeys(body.candidateIds))
    cands, missing = [], []
    for cid in ids:
        c = await db.get(VisionCandidate, cid, with_for_update=True)
        if c is None:
            missing.append(cid)
        else:
            cands.append(c)
    for plant in sorted({c.plantId for c in cands}):
        await access.require(db, user.id, access.REVIEW, plant)
    try:
        out = await review.bulk_reject(db, cands, user=user, reject_reason=body.rejectReason, note=body.note)
    except review.ReviewError as e:
        raise _http(e) from None
    await db.commit()
    out["skipped"].extend({"id": m, "reason": "not found"} for m in missing)
    return out


@router.post("/candidates/{candidate_id}/review")
async def review_candidate(candidate_id: str, body: ReviewIn, user: User = Depends(get_current_user),
                           db: Any = Depends(get_db)) -> dict:
    from app.services.vision import promotion, review  # noqa: PLC0415

    c = await _candidate(db, candidate_id, lock=True)
    await access.require(db, user.id, access.REVIEW, c.plantId)
    payload = body.model_dump()
    if body.edits is not None:
        payload["edits"] = body.edits.model_dump(exclude_none=True)
    try:
        out = await review.decide(db, c, user=user, body=payload)
    except (review.ReviewError, promotion.PromotionError) as e:
        raise _http(e) from None
    await db.commit()
    out.pop("plan", None)
    return out


@router.post("/candidates/{candidate_id}/merge")
async def merge_candidate(candidate_id: str, body: MergeIn, user: User = Depends(get_current_user),
                          db: Any = Depends(get_db)) -> dict:
    from app.services.vision import review  # noqa: PLC0415

    src = await _candidate(db, candidate_id, lock=True)
    await access.require(db, user.id, access.REVIEW, src.plantId)
    into = await _candidate(db, body.intoId, lock=True)
    if into.plantId != src.plantId:
        await access.require(db, user.id, access.REVIEW, into.plantId)
    try:
        out = await review.merge(db, src, into, user=user)
    except review.ReviewError as e:
        raise _http(e) from None
    await db.commit()
    return out


@router.post("/candidates/{candidate_id}/escalation/ack")
async def ack_escalation(candidate_id: str, user: User = Depends(get_current_user), db: Any = Depends(get_db)) -> dict:
    from app.services.vision import escalation  # noqa: PLC0415

    c = await _candidate(db, candidate_id, lock=True)
    await access.require(db, user.id, access.READ, c.plantId)
    if c.escalationState == "NONE":
        raise HTTPException(status.HTTP_409_CONFLICT, "This finding has no active escalation.")
    state = await escalation.acknowledge(db, c, user_id=user.id)
    await db.commit()
    return {"candidateId": c.id, "escalationState": state, "ackAt": _iso(c.escalationAckAt),
            "ackById": c.escalationAckById}


# ── observation detail panel ─────────────────────────────────────────────────
@router.get("/observations/{observation_id}/vision")
async def observation_vision(observation_id: str, user: User = Depends(get_current_user),
                             db: Any = Depends(get_db)) -> dict:
    from app.models.observation import Observation  # noqa: PLC0415
    from app.services.observation_access import observation_access_record  # noqa: PLC0415
    from app.services.permissions import PermissionContext, can  # noqa: PLC0415

    obs = await db.get(Observation, observation_id)
    if obs is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Observation not found")
    rec = await observation_access_record(db, obs)
    res = await can(db, user.id, "OBSERVATION.READ", PermissionContext(record_id=obs.id, plant_id=obs.plantId, record=rec))
    if not res.allowed:
        raise HTTPException(status.HTTP_403_FORBIDDEN, res.reason or "Access denied")
    await access.require(db, user.id, access.READ, obs.plantId)
    cid = getattr(obs, "visionCandidateId", None)
    c = await db.get(VisionCandidate, cid) if cid else None
    if c is None:
        c = (await db.execute(select(VisionCandidate).where(or_(
            VisionCandidate.observationId == obs.id, VisionCandidate.splitObservationIds.any(obs.id))).limit(1)
        )).scalars().first()
    if c is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This observation did not come from a camera finding")
    lb = await _labels(db, [c])
    ev_rows = (await db.execute(
        select(VisionEvidence).where(or_(VisionEvidence.candidateId == c.id, VisionEvidence.id == c.primaryEvidenceId))
        .order_by(VisionEvidence.capturedAt)
    )).scalars().all()
    return {
        "candidate": {**_summary(c, lb), "draft": c.draftObservationJson or {}},
        "evidence": [_evidence_ref(ev, c) for ev in ev_rows],
        "context": c.contextJson or {},
        "href": f"/vision/review?candidate={c.id}",
    }


# ── performance + auto-promote ───────────────────────────────────────────────
@router.get("/performance")
async def performance_matrix(
    plantId: str | None = None, cameraId: str | None = None, ruleCode: str | None = None,
    date_from: str | None = Query(default=None, alias="from"), date_to: str | None = Query(default=None, alias="to"),
    user: User = Depends(get_current_user), db: Any = Depends(get_db),
) -> dict:
    from app.services.vision import performance  # noqa: PLC0415

    sc = await _read_scope(db, user, plantId)
    return await performance.matrix(db, scope=sc, plant_id=plantId, camera_id=cameraId,
                                    rule_code=ruleCode.upper() if ruleCode else None,
                                    date_from=_parse_dt(date_from, "from"), date_to=_parse_dt(date_to, "to"))


@router.post("/bindings/{binding_id}/auto-promote")
async def auto_promote_action(binding_id: str, body: AutoPromoteIn, user: User = Depends(get_current_user),
                              db: Any = Depends(get_db)) -> dict:
    from app.services.vision import performance  # noqa: PLC0415

    b = await db.get(VisionRuleBinding, binding_id, with_for_update=True)
    if b is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Rule binding not found")
    await access.require(db, user.id, access.PERFORMANCE_ADMIN, b.plantId)
    try:
        out = await performance.admin_action(db, b, action=body.action, reason=body.reason, user_id=user.id)
    except ValueError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from None
    await db.commit()
    return {"id": b.id, "bindingId": b.id, "plantId": b.plantId, "cameraId": getattr(b, "cameraId", None),
            "zoneId": getattr(b, "zoneId", None), "ruleCode": getattr(b, "ruleCode", None),
            "autoPromoteEnabled": b.autoPromoteEnabled, "autoPromoteState": out["state"],
            "autoPromoteStateReason": out["reason"], "reason": out["reason"],
            "autoPromoteThreshold": getattr(b, "autoPromoteThreshold", None),
            "autoPromoteMinReviews": getattr(b, "autoPromoteMinReviews", None)}


# ── patrol ───────────────────────────────────────────────────────────────────
def _schedule_out(s: VisionPatrolSchedule, cams: dict[str, str] | None = None) -> dict[str, Any]:
    return {"id": s.id, "plantId": s.plantId, "cameraId": s.cameraId, "cameraName": (cams or {}).get(s.cameraId),
            "name": s.name,
            "timesOfDay": list(s.timesOfDay or []), "shiftCodes": list(s.shiftCodes or []), "enabled": s.enabled,
            "lastRunAt": _iso(s.lastRunAt), "nextRunAt": _iso(s.nextRunAt)}


async def _camera_names(db: Any, ids: list[str]) -> dict[str, str]:
    want = sorted({i for i in ids if i})
    if not want:
        return {}
    return {c.id: c.name for c in (await db.execute(select(VisionCamera).where(VisionCamera.id.in_(want)))).scalars()}


def _run_out(r: VisionPatrolRun, cams: dict[str, str] | None = None,
             schedules: dict[str, str] | None = None) -> dict[str, Any]:
    return {"id": r.id, "plantId": r.plantId, "scheduleId": r.scheduleId,
            "scheduleName": (schedules or {}).get(r.scheduleId or ""), "cameraId": r.cameraId,
            "cameraName": (cams or {}).get(r.cameraId),
            "trigger": r.trigger, "status": r.status, "frameEvidenceId": r.frameEvidenceId,
            "findingsCount": r.findingsCount, "candidateIds": list(r.candidateIds or []),
            "summary": (r.enrichmentJson or {}).get("summary"), "error": r.error,
            "videoName": ((r.enrichmentJson or {}).get("video") or {}).get("name"),
            "videoAt": ((r.enrichmentJson or {}).get("video") or {}).get("at"),
            "requestedAt": _iso(r.requestedAt), "completedAt": _iso(r.completedAt)}


def _validate_times(times: list[str]) -> list[str]:
    from app.services.vision import patrol  # noqa: PLC0415

    bad = [t for t in times if patrol.parse_hhmm(t) is None]
    if bad:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"timesOfDay must be HH:MM (24 h); got {bad[0]!r}")
    return sorted({f"{patrol.parse_hhmm(t)[0]:02d}:{patrol.parse_hhmm(t)[1]:02d}" for t in times})  # type: ignore[index]


async def _next_run(db: Any, s: VisionPatrolSchedule) -> datetime | None:
    from app.services.ptw_cc import load_shifts  # noqa: PLC0415
    from app.services.vision import patrol  # noqa: PLC0415

    return patrol.next_run_at(list(s.timesOfDay or []), list(s.shiftCodes or []), await load_shifts(db),
                              await _tz(db), datetime.now(timezone.utc))


async def _patrol_disabled(db: Any, plant_id: str) -> str | None:
    from app.services.vision import patrol  # noqa: PLC0415
    from app.services.vision import settings as vsettings  # noqa: PLC0415

    return patrol.disabled_reason(await vsettings.for_plant(db, plant_id), vsettings.is_airgapped())


@router.get("/patrol/schedules")
async def list_patrol_schedules(plantId: str | None = None, cameraId: str | None = None,
                                user: User = Depends(get_current_user), db: Any = Depends(get_db)) -> dict:
    sc = await _read_scope(db, user, plantId)
    stmt = sc.apply(select(VisionPatrolSchedule), VisionPatrolSchedule)
    if plantId:
        stmt = stmt.where(VisionPatrolSchedule.plantId == plantId)
    if cameraId:
        stmt = stmt.where(VisionPatrolSchedule.cameraId == cameraId)
    rows = (await db.execute(stmt.order_by(VisionPatrolSchedule.name))).scalars().all()
    cams = await _camera_names(db, [s.cameraId for s in rows])
    return {"items": [_schedule_out(s, cams) for s in rows],
            "disabledReason": await _patrol_disabled(db, plantId) if plantId else None}


@router.post("/patrol/schedules", status_code=status.HTTP_201_CREATED)
async def create_patrol_schedule(body: PatrolScheduleIn, user: User = Depends(get_current_user),
                                 db: Any = Depends(get_db)) -> dict:
    cam = await db.get(VisionCamera, body.cameraId)
    if cam is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Camera not found")
    await access.require(db, user.id, access.PATROL_MANAGE, cam.plantId)
    times = _validate_times(body.timesOfDay)
    if not times and not body.shiftCodes:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Give at least one time of day or shift.")
    s = VisionPatrolSchedule(plantId=cam.plantId, cameraId=cam.id, name=body.name.strip(), timesOfDay=times,
                             shiftCodes=body.shiftCodes, enabled=body.enabled, createdById=user.id)
    s.nextRunAt = await _next_run(db, s)
    db.add(s)
    await db.flush()
    await db.commit()
    return {**_schedule_out(s), "disabledReason": await _patrol_disabled(db, cam.plantId)}


@router.patch("/patrol/schedules/{schedule_id}")
async def update_patrol_schedule(schedule_id: str, body: PatrolSchedulePatch, user: User = Depends(get_current_user),
                                 db: Any = Depends(get_db)) -> dict:
    s = await db.get(VisionPatrolSchedule, schedule_id)
    if s is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Patrol schedule not found")
    await access.require(db, user.id, access.PATROL_MANAGE, s.plantId)
    if body.name is not None:
        s.name = body.name.strip()
    if body.timesOfDay is not None:
        s.timesOfDay = _validate_times(body.timesOfDay)
    if body.shiftCodes is not None:
        s.shiftCodes = body.shiftCodes
    if body.enabled is not None:
        s.enabled = body.enabled
    s.nextRunAt = await _next_run(db, s)
    await db.commit()
    return _schedule_out(s)


@router.delete("/patrol/schedules/{schedule_id}")
async def delete_patrol_schedule(schedule_id: str, user: User = Depends(get_current_user),
                                 db: Any = Depends(get_db)) -> dict:
    s = await db.get(VisionPatrolSchedule, schedule_id)
    if s is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Patrol schedule not found")
    await access.require(db, user.id, access.PATROL_MANAGE, s.plantId)
    await db.delete(s)
    await db.commit()
    return {"ok": True}


@router.get("/patrol/runs")
async def list_patrol_runs(plantId: str | None = None, cameraId: str | None = None,
                           limit: int = Query(default=50, ge=1, le=200),
                           user: User = Depends(get_current_user), db: Any = Depends(get_db)) -> dict:
    sc = await _read_scope(db, user, plantId)
    stmt = sc.apply(select(VisionPatrolRun), VisionPatrolRun)
    if plantId:
        stmt = stmt.where(VisionPatrolRun.plantId == plantId)
    if cameraId:
        stmt = stmt.where(VisionPatrolRun.cameraId == cameraId)
    rows = (await db.execute(stmt.order_by(VisionPatrolRun.requestedAt.desc()).limit(limit))).scalars().all()
    cams = await _camera_names(db, [r.cameraId for r in rows])
    sids = sorted({r.scheduleId for r in rows if r.scheduleId})
    scheds = dict((await db.execute(select(VisionPatrolSchedule.id, VisionPatrolSchedule.name)
                                    .where(VisionPatrolSchedule.id.in_(sids)))).all()) if sids else {}
    return {"items": [_run_out(r, cams, scheds) for r in rows],
            "disabledReason": await _patrol_disabled(db, plantId) if plantId else None}


@router.get("/patrol/runs/{run_id}")
async def get_patrol_run(run_id: str, user: User = Depends(get_current_user), db: Any = Depends(get_db)) -> dict:
    r = await db.get(VisionPatrolRun, run_id)
    if r is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Patrol run not found")
    await access.require(db, user.id, access.READ, r.plantId)
    cands = list((await db.execute(select(VisionCandidate).where(VisionCandidate.patrolRunId == r.id))).scalars().all())
    lb = await _labels(db, cands)
    found = [_summary(c, lb) for c in cands]
    return {**_run_out(r, await _camera_names(db, [r.cameraId])), "candidates": found, "findings": found}


@router.post("/patrol/run-now/{camera_id}")
async def patrol_run_now(camera_id: str, user: User = Depends(get_current_user), db: Any = Depends(get_db)) -> dict:
    from app.services.vision import patrol  # noqa: PLC0415

    cam = await db.get(VisionCamera, camera_id)
    if cam is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Camera not found")
    await access.require(db, user.id, access.PATROL_MANAGE, cam.plantId)
    try:
        run = await patrol.run_now(db, cam, user_id=user.id)
    except ValueError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from None
    await db.commit()
    return _run_out(run)


@router.post("/cameras/{camera_id}/video-frames")
async def analyse_video_frames(camera_id: str, frames: list[UploadFile] = File(...),
                               offsets: str = Form(...), clipName: str = Form(default="video"),
                               blurModelVersion: str = Form(default=""), facesBlurred: str = Form(default=""),
                               recordedAt: str | None = Form(default=None),
                               user: User = Depends(get_current_user), db: Any = Depends(get_db)) -> dict:
    """"Analyse a video": frames the uploader's browser picked from a recorded video and face-blurred
    before sending. Each frame is read on the virtual safety walk; findings land in the Review Queue.
    Open to safety-walk managers and to reviewers (the people who film on site)."""
    from app.services.vision import patrol  # noqa: PLC0415
    from app.services.vision.evidence import LIMITS  # noqa: PLC0415

    cam = await db.get(VisionCamera, camera_id)
    if cam is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Camera not found")
    if not (await access.allowed(db, user.id, access.PATROL_MANAGE, cam.plantId)
            or await access.allowed(db, user.id, access.REVIEW, cam.plantId)):
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "You need VISION.REVIEW or VISION_PATROL.MANAGE at this plant to analyse a video.")
    if facesBlurred.strip().lower() != "true" or not blurModelVersion.strip():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "Frames must be face-blurred on this computer before upload.")
    try:
        times = [float(x) for x in json.loads(offsets)]
    except (ValueError, TypeError):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "offsets must be a JSON list of seconds") from None
    if len(times) != len(frames):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Give one offset per frame.")
    if len(frames) > patrol.MAX_VIDEO_FRAMES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            f"Send at most {patrol.MAX_VIDEO_FRAMES} frames per video.")
    data = []
    for f, t in zip(frames, times):
        if (f.content_type or "").split(";")[0].strip().lower() != "image/jpeg":
            raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "Frames must be JPEG images.")
        data.append((await f.read(LIMITS["image"] + 1), t))
    try:
        runs = await patrol.video_frames(db, cam, user_id=user.id, frames=data, clip_name=clipName,
                                         blur_version=blurModelVersion,
                                         recorded_at=_parse_dt(recordedAt, "recordedAt") if recordedAt else None)
    except ValueError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from None
    except patrol.TooManyReads as e:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, str(e)) from None
    except patrol.VideoFrameRejected as e:
        raise HTTPException(e.status, e.detail) from None
    await db.commit()
    return {"runs": [_run_out(r, {cam.id: cam.name}) for r in runs], "framesPerHour": patrol.VIDEO_FRAMES_PER_HOUR}


# ── analytics ────────────────────────────────────────────────────────────────
@router.get("/analytics/heatmap")
async def analytics_heatmap(plantId: str | None = None, date_from: str | None = Query(default=None, alias="from"),
                            date_to: str | None = Query(default=None, alias="to"),
                            user: User = Depends(get_current_user), db: Any = Depends(get_db)) -> dict:
    from app.services.vision import analytics  # noqa: PLC0415

    sc = await _read_scope(db, user, plantId)
    return await analytics.heatmap(db, scope=sc, plant_id=plantId, date_from=_parse_dt(date_from, "from"),
                                   date_to=_parse_dt(date_to, "to"), tz_name=await _tz(db))


@router.get("/analytics/coverage")
async def analytics_coverage(plantId: str | None = None, date_from: str | None = Query(default=None, alias="from"),
                             date_to: str | None = Query(default=None, alias="to"),
                             user: User = Depends(get_current_user), db: Any = Depends(get_db)) -> dict:
    from app.services.vision import analytics  # noqa: PLC0415

    sc = await _read_scope(db, user, plantId)
    return await analytics.coverage(db, scope=sc, plant_id=plantId, date_from=_parse_dt(date_from, "from"),
                                    date_to=_parse_dt(date_to, "to"))


# ── dataset export ───────────────────────────────────────────────────────────
@router.get("/dataset/export")
async def dataset_export(request: Request, plantId: str | None = None,
                         date_from: str | None = Query(default=None, alias="from"),
                         date_to: str | None = Query(default=None, alias="to"),
                         user: User = Depends(get_current_user), db: Any = Depends(get_db)) -> dict:
    from app.services.vision import dataset  # noqa: PLC0415
    from app.services.vision import settings as vsettings  # noqa: PLC0415

    await access.require(db, user.id, access.PRIVACY_ADMIN, plantId)
    if not (await vsettings.load(db)).datasetExportEnabled:
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "Dataset export is switched off in SafeOps Vision privacy settings.")
    sc = await _read_scope(db, user, plantId, perm=access.PRIVACY_ADMIN)
    out = await dataset.export(db, scope=sc, user_id=user.id, plant_id=plantId,
                               date_from=_parse_dt(date_from, "from"), date_to=_parse_dt(date_to, "to"),
                               ip=request.client.host if request.client else None,
                               user_agent=request.headers.get("user-agent"))
    await db.commit()  # the access-log rows written per URL
    return out
