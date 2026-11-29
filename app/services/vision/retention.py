"""Evidence and raw-event retention with holds (ARCHITECTURE §7 "Retention").

  • `retentionUntil` = the candidate's final-status time + retentionDaysAccepted
    (ACCEPTED / AUTO_ACCEPTED) or retentionDaysRejected (REJECTED / MERGED /
    EXPIRED). Pending candidates' evidence has no date and is never deleted.
  • Hold: evidence of a candidate whose observation (or a split observation) has
    a `capaId` whose CAPA is not closed, or a `contributedToIncidentId` whose
    incident is not closed, is kept past its date until that record closes.
  • Deletion removes the blob (`storage.delete_storage_object`) and keeps the row
    with `deletedAt` — the audit trail of what existed survives.
  • Raw detection events older than retentionDaysRawEvents are deleted when their
    candidate is terminal and was not promoted (promoted candidates keep theirs:
    they are the evidence behind an observation of record).
The run summary (counts, bytes, holds) is returned for the JobRun row.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, select

from app.models.vision import CANDIDATE_TERMINAL, VisionCandidate, VisionDetectionEvent, VisionEvidence
from app.services.vision.templates import as_utc

log = logging.getLogger("safeops360.vision.retention")

ACCEPTED_STATES = ("ACCEPTED", "AUTO_ACCEPTED")
REJECTED_STATES = ("REJECTED", "MERGED", "EXPIRED")
CAPA_CLOSED = frozenset({"CLOSED", "VERIFIED", "CANCELLED", "CLOSED_RECURRED", "REJECTED"})
INCIDENT_CLOSED = frozenset({"CLOSED"})
BATCH = 200


def retention_until(status: str, final_at: datetime | None, *, accepted_days: int,
                    rejected_days: int) -> datetime | None:
    """The deletion date for a candidate's evidence, or None while it is pending. Pure."""
    if final_at is None:
        return None
    if status in ACCEPTED_STATES:
        return as_utc(final_at) + timedelta(days=int(accepted_days))  # type: ignore[operator]
    if status in REJECTED_STATES:
        return as_utc(final_at) + timedelta(days=int(rejected_days))  # type: ignore[operator]
    return None


def is_held(links: list[dict[str, Any]]) -> bool:
    """`links`: one dict per observation the candidate produced —
    {capaState, incidentStatus, incidentDeleted}. Held while any CAPA or
    incident is still open. Pure."""
    for link in links:
        cs = link.get("capaState")
        if cs is not None and str(cs).upper() not in CAPA_CLOSED:
            return True
        ist = link.get("incidentStatus")
        if ist is not None and not link.get("incidentDeleted") and str(ist).upper() not in INCIDENT_CLOSED:
            return True
    return False


def final_time(cand: Any) -> datetime | None:
    return as_utc(cand.reviewedAt or cand.closedAt or cand.updatedAt)


async def assign_for_candidate(db: Any, cand: VisionCandidate, *, now: datetime | None = None) -> int:
    """Date the candidate's undated evidence once it is terminal. Returns rows dated."""
    from app.services.vision import settings as vsettings  # noqa: PLC0415

    if cand.status not in CANDIDATE_TERMINAL:
        return 0
    eff = await vsettings.for_plant(db, cand.plantId)
    until = retention_until(cand.status, final_time(cand) or as_utc(now) or datetime.now(timezone.utc),
                            accepted_days=eff.retention_days_accepted, rejected_days=eff.retention_days_rejected)
    if until is None:
        return 0
    rows = list((await db.execute(
        select(VisionEvidence).where(VisionEvidence.candidateId == cand.id, VisionEvidence.deletedAt.is_(None),
                                     VisionEvidence.retentionUntil.is_(None))
    )).scalars().all())
    for ev in rows:
        ev.retentionUntil = until
    return len(rows)


async def _links(db: Any, cand: VisionCandidate) -> list[dict[str, Any]]:
    from sqlalchemy import text  # noqa: PLC0415

    ids = [i for i in [cand.observationId, *(cand.splitObservationIds or [])] if i]
    if not ids:
        return []
    rows = (await db.execute(text(
        '''SELECT o.id, c.state AS capa_state, i.status::text AS incident_status, i."isDeleted" AS incident_deleted
             FROM "Observation" o
             LEFT JOIN "Capa" c ON c.id = o."capaId"
             LEFT JOIN "Incident" i ON i.id = o."contributedToIncidentId"
            WHERE o.id = ANY(:ids)'''), {"ids": ids})).mappings().all()
    return [{"capaState": r["capa_state"], "incidentStatus": r["incident_status"],
             "incidentDeleted": r["incident_deleted"]} for r in rows]


def _delete_blob(path: str) -> None:
    from app.services import storage  # noqa: PLC0415

    storage.delete_storage_object(path)


async def run(db: Any, now: datetime | None = None) -> dict[str, Any]:
    """The daily retention pass."""
    from app.models.vision import VisionPatrolRun  # noqa: PLC0415
    from app.services.vision import settings as vsettings  # noqa: PLC0415

    now = as_utc(now) or datetime.now(timezone.utc)
    summary: dict[str, Any] = {"dated": 0, "deleted": 0, "bytes": 0, "held": 0, "rawEventsDeleted": 0, "errors": []}

    # 1. date evidence of terminal candidates that is still undated
    undated = list((await db.execute(
        select(VisionCandidate).join(VisionEvidence, VisionEvidence.candidateId == VisionCandidate.id)
        .where(VisionCandidate.status.in_(CANDIDATE_TERMINAL), VisionEvidence.retentionUntil.is_(None),
               VisionEvidence.deletedAt.is_(None)).distinct().limit(BATCH * 5)
    )).scalars().all())
    for c in undated:
        summary["dated"] += await assign_for_candidate(db, c, now=now)
    # patrol frames with no finding: dated from the run, rejected-days
    for ev, run_at, plant_id in (await db.execute(
        select(VisionEvidence, VisionPatrolRun.completedAt, VisionPatrolRun.plantId)
        .join(VisionPatrolRun, VisionPatrolRun.id == VisionEvidence.patrolRunId)
        .where(VisionEvidence.candidateId.is_(None), VisionEvidence.retentionUntil.is_(None),
               VisionEvidence.deletedAt.is_(None), VisionPatrolRun.completedAt.is_not(None)).limit(BATCH)
    )).all():
        eff = await vsettings.for_plant(db, plant_id)
        ev.retentionUntil = as_utc(run_at) + timedelta(days=eff.retention_days_rejected)  # type: ignore[operator]
        summary["dated"] += 1
    await db.flush()

    # 2. delete what is due, unless held
    due = list((await db.execute(
        select(VisionEvidence).where(VisionEvidence.deletedAt.is_(None), VisionEvidence.retentionUntil.is_not(None),
                                     VisionEvidence.retentionUntil <= now).limit(BATCH * 5)
    )).scalars().all())
    holds: dict[str, bool] = {}
    for ev in due:
        if ev.candidateId:
            if ev.candidateId not in holds:
                cand = await db.get(VisionCandidate, ev.candidateId)
                holds[ev.candidateId] = bool(cand) and is_held(await _links(db, cand))  # type: ignore[arg-type]
            if holds[ev.candidateId]:
                summary["held"] += 1
                continue
        try:
            await asyncio.to_thread(_delete_blob, ev.storagePath)
        except Exception as e:  # noqa: BLE001 — leave the row undeleted; retried tomorrow
            summary["errors"].append(f"{ev.id}: {str(e)[:120]}")
            continue
        ev.deletedAt = now
        summary["deleted"] += 1
        summary["bytes"] += int(ev.bytes or 0)
    await db.flush()

    # 3. raw events of terminal, unpromoted candidates past the raw-event window
    base = await vsettings.load(db)
    cutoff = now - timedelta(days=int(base.retentionDaysRawEvents))
    stale = select(VisionDetectionEvent.id).outerjoin(
        VisionCandidate, VisionCandidate.id == VisionDetectionEvent.candidateId
    ).where(
        VisionDetectionEvent.startedAt < cutoff,
        (VisionCandidate.id.is_(None))
        | (VisionCandidate.status.in_(REJECTED_STATES) & VisionCandidate.observationId.is_(None)),
    ).limit(BATCH * 10)
    ids = list((await db.execute(stale)).scalars().all())
    if ids:
        await db.execute(update_events_unlink(ids))
        await db.execute(delete(VisionDetectionEvent).where(VisionDetectionEvent.id.in_(ids)))
        summary["rawEventsDeleted"] = len(ids)
    summary["errors"] = summary["errors"][:10]
    return summary


def update_events_unlink(ids: list[str]) -> Any:
    """Evidence rows keep their own history; drop their pointer to a deleted event."""
    from sqlalchemy import update  # noqa: PLC0415

    return update(VisionEvidence).where(VisionEvidence.eventId.in_(ids)).values(eventId=None)


__all__ = ["ACCEPTED_STATES", "CAPA_CLOSED", "REJECTED_STATES", "assign_for_candidate", "final_time",
           "is_held", "retention_until", "run"]
