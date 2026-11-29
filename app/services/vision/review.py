"""Human review of candidates: accept / accept-edited / reject / spot-check /
merge / bulk-reject (ARCHITECTURE §5, §7).

Every decision writes, in the caller's transaction:
  • a `VisionReview` row (append-only — a DB trigger refuses UPDATE/DELETE);
  • an explicit audit entry (`record_event`), because a review is a decision the
    ORM capture would only see as a status change;
  • `reviewedAt` / `reviewedById` on the candidate.
Bulk is reject-only by design (no bulk accept: each accepted finding becomes an
observation of record and deserves a look). A review also acknowledges any open
escalation on the candidate, and re-derives the binding's auto-promote state.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select, update

from app.models.vision import (
    CANDIDATE_REVIEWABLE,
    REJECT_REASONS,
    VisionCandidate,
    VisionCandidateEvent,
    VisionDetectionEvent,
    VisionEvidence,
    VisionReview,
)
from app.services.vision.templates import as_utc

log = logging.getLogger("safeops360.vision.review")

HUMAN_DECISIONS = ("ACCEPT", "ACCEPT_EDITED", "REJECT", "SPOT_CHECK_CONFIRM", "SPOT_CHECK_OVERTURN")
SPOT_DECISIONS = ("SPOT_CHECK_CONFIRM", "SPOT_CHECK_OVERTURN")
MERGE_TARGET_BLOCKED = ("MERGED", "EXPIRED")


class ReviewError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code, self.detail = status_code, detail


def validate_decision(*, status: str, spot_check: bool, spot_result: str | None, decision: str,
                      reject_reason: str | None, note: str | None) -> None:
    """Raise ReviewError unless this decision is allowed on this candidate. Pure."""
    if decision not in HUMAN_DECISIONS:
        raise ReviewError(400, f"decision must be one of {', '.join(HUMAN_DECISIONS)}")
    if decision in SPOT_DECISIONS:
        if status != "AUTO_ACCEPTED" or not spot_check:
            raise ReviewError(409, "Only auto-accepted findings sampled for spot-check take a spot-check decision.")
        if spot_result:
            raise ReviewError(409, f"This spot-check was already decided ({spot_result.lower()}).")
    elif status not in CANDIDATE_REVIEWABLE:
        hint = " Use SPOT_CHECK_CONFIRM or SPOT_CHECK_OVERTURN." if status == "AUTO_ACCEPTED" and spot_check else ""
        raise ReviewError(409, f"This finding has already been decided ({status.replace('_', ' ').lower()}).{hint}")
    if decision == "REJECT" or (decision == "SPOT_CHECK_OVERTURN" and reject_reason):
        if decision == "REJECT" and not reject_reason:
            raise ReviewError(400, "A reject reason is required.")
        if reject_reason not in REJECT_REASONS:
            raise ReviewError(400, f"rejectReason must be one of {', '.join(REJECT_REASONS)}")
        if reject_reason == "OTHER" and not (note or "").strip():
            raise ReviewError(400, "Add a note explaining the 'Other' reason.")


def validate_merge(src: Any, into: Any) -> None:
    if src.id == into.id:
        raise ReviewError(400, "A finding cannot be merged into itself.")
    if src.cameraId != into.cameraId or src.ruleCode != into.ruleCode:
        raise ReviewError(400, "Only findings from the same camera and rule can be merged.")
    if src.status not in CANDIDATE_REVIEWABLE:
        raise ReviewError(409, "Only a finding still awaiting review can be merged into another.")
    if into.status in MERGE_TARGET_BLOCKED:
        raise ReviewError(409, "The target finding was itself merged or expired; merge into the surviving finding.")


async def _audit(db: Any, cand: VisionCandidate, *, before: str, after: dict[str, Any], reason: str) -> None:
    try:
        from app.services.audit_log import record_event  # noqa: PLC0415

        await record_event(
            db, entity_type="VisionCandidate", entity_id=cand.id, entity_code=cand.number, plant_id=cand.plantId,
            action="STATE_TRANSITION", before={"status": before}, after=after, reason=reason,
        )
    except Exception as e:  # noqa: BLE001 — the VisionReview row is the record of the decision
        log.warning("review audit failed for %s: %s", cand.number, e)


async def _after_review(db: Any, cand: VisionCandidate, user_id: str, now: datetime) -> None:
    from app.services.vision import escalation, performance, retention  # noqa: PLC0415

    if cand.escalationState in escalation.ACTIVE_STATES:
        await escalation.acknowledge(db, cand, user_id=user_id, now=now)
    await retention.assign_for_candidate(db, cand, now=now)
    try:
        async with db.begin_nested():
            await performance.recompute_binding_state(db, camera_id=cand.cameraId, rule_code=cand.ruleCode, now=now)
    except Exception as e:  # noqa: BLE001 — never fail a review over the rollup
        log.warning("auto-promote recompute failed after review of %s: %s", cand.number, e)


async def decide(db: Any, cand: VisionCandidate, *, user: Any, body: dict[str, Any],
                 now: datetime | None = None) -> dict[str, Any]:
    """Apply one review decision. Raises ReviewError / PromotionError /
    HTTPException (from the observation create path)."""
    from app.services.vision import promotion  # noqa: PLC0415

    now = as_utc(now) or datetime.now(timezone.utc)
    decision = str(body.get("decision") or "").upper()
    reason, note = body.get("rejectReason"), (body.get("note") or None)
    validate_decision(status=cand.status, spot_check=bool(cand.spotCheck), spot_result=cand.spotCheckResult,
                      decision=decision, reject_reason=reason, note=note)
    before = cand.status
    ttd = body.get("timeToDecisionMs")
    ttd = int(ttd) if isinstance(ttd, (int, float)) and 0 <= ttd < 2**31 else None
    out: dict[str, Any] = {"candidateId": cand.id, "decision": decision}
    observation_id = None
    edits = body.get("edits") if decision == "ACCEPT_EDITED" else None

    if decision in ("ACCEPT", "ACCEPT_EDITED"):
        res = await promotion.accept(db, cand, actor=user, decision=decision, edits=edits,
                                     split_findings=body.get("splitFindings") or [], now=now)
        observation_id = res.get("observationId")
        out.update(res)
    elif decision == "REJECT":
        cand.status = "REJECTED"
    elif decision == "SPOT_CHECK_CONFIRM":
        cand.spotCheckResult = "CONFIRMED"
    else:
        cand.spotCheckResult = "OVERTURNED"
    if decision not in ("ACCEPT", "ACCEPT_EDITED"):
        cand.reviewedAt, cand.reviewedById = now, user.id
    db.add(VisionReview(
        plantId=cand.plantId, candidateId=cand.id, reviewerId=user.id, isSystem=False, decision=decision,
        rejectReason=reason if decision in ("REJECT", "SPOT_CHECK_OVERTURN") else None, note=note,
        editedFieldsJson=edits or None, observationId=observation_id or cand.observationId,
        timeToDecisionMs=ttd, decidedAt=now,
    ))
    await _audit(db, cand, before=before, reason=f"Camera finding reviewed: {decision}",
                 after={"status": cand.status, "decision": decision, "rejectReason": reason,
                        "observationId": observation_id, "spotCheckResult": cand.spotCheckResult})
    await db.flush()
    await _after_review(db, cand, user.id, now)
    out["status"] = cand.status
    out["spotCheckResult"] = cand.spotCheckResult
    return out


async def bulk_reject(db: Any, cands: list[VisionCandidate], *, user: Any, reject_reason: str,
                      note: str | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Reject several findings with one reason. Never accepts."""
    now = as_utc(now) or datetime.now(timezone.utc)
    rejected, skipped = [], []
    for c in cands:
        try:
            out = await decide(db, c, user=user, body={"decision": "REJECT", "rejectReason": reject_reason,
                                                      "note": note}, now=now)
            rejected.append(out["candidateId"])
        except ReviewError as e:
            if e.status_code == 400:
                raise
            skipped.append({"id": c.id, "number": c.number, "reason": e.detail})
    return {"rejected": rejected, "skipped": skipped}


async def merge(db: Any, src: VisionCandidate, into: VisionCandidate, *, user: Any,
                now: datetime | None = None) -> dict[str, Any]:
    """Fold `src` into `into` (same camera + rule): events and evidence move."""
    from app.services.vision.aggregator import pick_primary  # noqa: PLC0415

    now = as_utc(now) or datetime.now(timezone.utc)
    validate_merge(src, into)
    before = src.status
    await db.execute(update(VisionCandidateEvent).where(VisionCandidateEvent.candidateId == src.id)
                     .values(candidateId=into.id))
    await db.execute(update(VisionDetectionEvent).where(VisionDetectionEvent.candidateId == src.id)
                     .values(candidateId=into.id))
    await db.execute(update(VisionEvidence).where(VisionEvidence.candidateId == src.id)
                     .values(candidateId=into.id))
    into.firstSeenAt = min(as_utc(into.firstSeenAt), as_utc(src.firstSeenAt))  # type: ignore[type-var]
    into.lastSeenAt = max(as_utc(into.lastSeenAt), as_utc(src.lastSeenAt))  # type: ignore[type-var]
    into.eventCount = int(into.eventCount or 0) + int(src.eventCount or 0)
    keys = list(dict.fromkeys([*(into.trackKeys or []), *(src.trackKeys or [])]))
    into.trackKeys = keys
    into.distinctTrackCount = max(len(keys), int(into.distinctTrackCount or 0), int(src.distinctTrackCount or 0))
    peaks = [p for p in (into.peakConfidence, src.peakConfidence) if p is not None]
    into.peakConfidence = max(peaks) if peaks else None
    await db.flush()
    rows = (await db.execute(
        select(VisionEvidence.id, VisionEvidence.kind, VisionEvidence.confidence, VisionEvidence.capturedAt)
        .where(VisionEvidence.candidateId == into.id, VisionEvidence.deletedAt.is_(None))
    )).all()
    into.primaryEvidenceId = pick_primary([(r[0], r[1], r[2], r[3]) for r in rows]) or into.primaryEvidenceId

    src.status, src.mergedIntoId, src.isOpen = "MERGED", into.id, False
    src.closedAt = src.closedAt or now
    src.eventCount = 0
    src.reviewedAt, src.reviewedById = now, user.id
    db.add(VisionReview(plantId=src.plantId, candidateId=src.id, reviewerId=user.id, isSystem=False,
                        decision="MERGE", mergedIntoId=into.id, decidedAt=now))
    await _audit(db, src, before=before, reason=f"Merged into {into.number}",
                 after={"status": "MERGED", "mergedIntoId": into.id})
    await db.flush()
    from app.services.vision import escalation  # noqa: PLC0415

    if src.escalationState in escalation.ACTIVE_STATES:
        await escalation.acknowledge(db, src, user_id=user.id, now=now)
    return {"candidateId": src.id, "status": "MERGED", "mergedIntoId": into.id, "intoNumber": into.number,
            "intoEventCount": into.eventCount}


__all__ = ["HUMAN_DECISIONS", "ReviewError", "bulk_reject", "decide", "merge", "validate_decision", "validate_merge"]
