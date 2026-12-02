"""Virtual Safety Walk — scheduled frames read by the enrichment model (BRIEF §5.8).

Requires enrichment: without it (plant setting off, or the deployment is
air-gapped) patrol is disabled and every entry point says why. Flow:

  schedule due  → VisionPatrolRun(REQUESTED) + a PATROL_FRAME command (fleet.enqueue_command);
                  the gateway answers on its next heartbeat cycle with a blurred frame;
  on_frame      → (hooks.on_command_result, inside the edge request) FRAME_RECEIVED;
  process_runs  → (the 60 s tick, outside the edge request — a model call can take
                  30 s) ENRICHING → one PATROL_VLM candidate per finding → DONE.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select

from app.models.vision import VisionCamera, VisionPatrolRun, VisionPatrolSchedule
from app.services.vision.templates import as_utc, local_tz

log = logging.getLogger("safeops360.vision.patrol")

MAX_RUNS_PER_TICK = 3


def disabled_reason(eff: Any, airgapped: bool) -> str | None:
    """Why patrol cannot run for this plant, in the user's words; None if it can."""
    if airgapped:
        return ("The virtual safety walk needs the optional enrichment model, and this deployment is air-gapped "
                "(no outbound model calls), so patrol is disabled.")
    if not eff.enrichment_enabled:
        return "The virtual safety walk needs enrichment, which is switched off for this plant."
    if not eff.patrol_enabled:
        return "The virtual safety walk is switched off for this plant."
    return None


def parse_hhmm(s: str) -> tuple[int, int] | None:
    try:
        h, m = str(s).strip().split(":", 1)
        h_i, m_i = int(h), int(m)
    except (ValueError, AttributeError):
        return None
    return (h_i, m_i) if 0 <= h_i <= 23 and 0 <= m_i <= 59 else None


def next_run_at(times_of_day: list[str], shift_codes: list[str] | None, shifts: list[dict[str, Any]],
                tz_name: str, after: datetime) -> datetime | None:
    """Earliest scheduled moment strictly after `after` (UTC). Times are plant-
    local HH:MM; a shift code runs one hour after that shift starts. Pure."""
    tz = local_tz(tz_name)
    slots: set[tuple[int, int]] = {p for p in (parse_hhmm(t) for t in times_of_day or []) if p}
    by_code = {s.get("code"): s for s in shifts or []}
    for code in shift_codes or []:
        s = by_code.get(code)
        if s is not None:
            slots.add(((int(s["startHour"]) + 1) % 24, 0))
    if not slots:
        return None
    local = as_utc(after).astimezone(tz)  # type: ignore[union-attr]
    best: datetime | None = None
    for day in range(0, 3):
        base = (local + timedelta(days=day)).replace(second=0, microsecond=0)
        for h, m in slots:
            cand = base.replace(hour=h, minute=m)
            if cand > local and (best is None or cand < best):
                best = cand
        if best is not None:
            break
    return best.astimezone(timezone.utc) if best else None


async def _fleet() -> Any:
    from app.services.vision import fleet  # noqa: PLC0415 — the core workstream's module

    return fleet


async def _enqueue(db: Any, camera: VisionCamera, *, trigger: str, schedule_id: str | None,
                   requested_by: str | None, now: datetime, payload: dict[str, Any] | None = None) -> tuple[VisionPatrolRun, Any]:
    run = VisionPatrolRun(plantId=camera.plantId, scheduleId=schedule_id, cameraId=camera.id, trigger=trigger,
                          status="REQUESTED", requestedById=requested_by, requestedAt=now, candidateIds=[])
    db.add(run)
    await db.flush()
    fleet = await _fleet()
    cmd = await fleet.enqueue_command(db, gateway_id=camera.gatewayId, camera_id=camera.id, kind="PATROL_FRAME",
                                      payload={"patrolRunId": run.id, **(payload or {})}, requested_by=requested_by,
                                      patrol_run_id=run.id)
    run.commandId = cmd.id
    return run, cmd


async def request_frame(db: Any, camera: VisionCamera, *, trigger: str, schedule_id: str | None,
                        requested_by: str | None, now: datetime) -> VisionPatrolRun:
    run, _cmd = await _enqueue(db, camera, trigger=trigger, schedule_id=schedule_id, requested_by=requested_by, now=now)
    return run


# Cost guard for reads a gateway asks for itself (frames of recorded clips): about 10 clips an hour.
GATEWAY_READS_PER_HOUR = 30


class TooManyReads(Exception):
    """The gateway asked for more reads in the last hour than GATEWAY_READS_PER_HOUR."""


async def gateway_request(db: Any, camera: VisionCamera, *, now: datetime | None = None) -> tuple[VisionPatrolRun, Any]:
    """The camera's own gateway asks for one of its frames to be read on the virtual safety walk — for
    example a frame of a recorded clip it analysed on site. The same MANUAL run as a portal Run now
    (requestedById empty: no person asked), but the PATROL_FRAME command goes straight back to the
    gateway (DELIVERED, never re-sent on a heartbeat). The gateway then uploads the blurred frame with
    that commandId (/evidence) and posts the result (/commands/{id}/result) exactly as for Run now.

    Raises ValueError(explanation) when patrol cannot run for the camera, TooManyReads past the hourly cap."""
    from sqlalchemy import func  # noqa: PLC0415

    from app.services.vision import settings as vsettings  # noqa: PLC0415

    now = as_utc(now) or datetime.now(timezone.utc)
    eff = await vsettings.for_plant(db, camera.plantId)
    why = disabled_reason(eff, vsettings.is_airgapped())
    if not eff.enabled:
        why = why or "SafeOps Vision is not enabled for this plant."
    if not camera.active:
        why = why or "This camera is disabled."
    if why:
        raise ValueError(why)
    recent = await db.scalar(
        select(func.count()).select_from(VisionPatrolRun)
        .join(VisionCamera, VisionCamera.id == VisionPatrolRun.cameraId)
        .where(VisionCamera.gatewayId == camera.gatewayId)
        .where(VisionPatrolRun.trigger == "MANUAL")
        .where(VisionPatrolRun.requestedById.is_(None))
        .where(VisionPatrolRun.requestedAt >= now - timedelta(hours=1))
    )
    if int(recent or 0) >= GATEWAY_READS_PER_HOUR:
        raise TooManyReads(f"This gateway already asked for {GATEWAY_READS_PER_HOUR} frame reads in the last hour. "
                           "Try again later.")
    run, cmd = await _enqueue(db, camera, trigger="MANUAL", schedule_id=None, requested_by=None, now=now,
                              payload={"requestedBy": "gateway"})
    cmd.status, cmd.deliveredAt = "DELIVERED", now
    return run, cmd


async def run_now(db: Any, camera: VisionCamera, *, user_id: str, now: datetime | None = None) -> VisionPatrolRun:
    """Manual run. Raises ValueError(explanation) — the router's 409 — when patrol is disabled."""
    from app.services.vision import settings as vsettings  # noqa: PLC0415

    now = as_utc(now) or datetime.now(timezone.utc)
    eff = await vsettings.for_plant(db, camera.plantId)
    why = disabled_reason(eff, vsettings.is_airgapped())
    if why:
        raise ValueError(why)
    if not camera.active:
        raise ValueError("This camera is disabled.")
    return await request_frame(db, camera, trigger="MANUAL", schedule_id=None, requested_by=user_id, now=now)


async def tick(db: Any, now: datetime | None = None) -> dict[str, Any]:
    """Due schedules → PATROL_FRAME commands (or a SKIPPED run saying why)."""
    from app.services.ptw_cc import load_shifts  # noqa: PLC0415
    from app.services.vision import settings as vsettings  # noqa: PLC0415

    now = as_utc(now) or datetime.now(timezone.utc)
    shifts = await load_shifts(db)
    rows = list((await db.execute(
        select(VisionPatrolSchedule).where(VisionPatrolSchedule.enabled.is_(True))
    )).scalars().all())
    requested = skipped = rescheduled = 0
    for s in rows:
        eff = await vsettings.for_plant(db, s.plantId)
        if s.nextRunAt is None:
            s.nextRunAt = next_run_at(list(s.timesOfDay or []), list(s.shiftCodes or []), shifts, eff.timezone, now)
            rescheduled += 1
            continue
        if as_utc(s.nextRunAt) > now:  # type: ignore[operator]
            continue
        camera = await db.get(VisionCamera, s.cameraId)
        why = disabled_reason(eff, vsettings.is_airgapped())
        if not eff.enabled:
            why = why or "SafeOps Vision is not enabled for this plant."
        if camera is None or not camera.active:
            why = why or "The camera is disabled."
        if why:
            db.add(VisionPatrolRun(plantId=s.plantId, scheduleId=s.id, cameraId=s.cameraId, trigger="SCHEDULED",
                                   status="SKIPPED", error=why, requestedAt=now, completedAt=now, candidateIds=[]))
            skipped += 1
        else:
            try:
                await request_frame(db, camera, trigger="SCHEDULED", schedule_id=s.id, requested_by=None, now=now)  # type: ignore[arg-type]
                requested += 1
            except Exception as e:  # noqa: BLE001 — fleet unavailable etc.; try again next slot
                log.warning("patrol request failed for schedule %s: %s", s.id, e)
                skipped += 1
        s.lastRunAt = now
        s.nextRunAt = next_run_at(list(s.timesOfDay or []), list(s.shiftCodes or []), shifts, eff.timezone, now)
    await db.flush()
    return {"schedules": len(rows), "requested": requested, "skipped": skipped, "rescheduled": rescheduled}


async def on_frame(db: Any, command: Any, evidence: Any | None) -> None:
    """The gateway returned (or failed to return) the patrol frame. Called inside
    the edge request: record it only — the model call happens in the tick."""
    run_id = getattr(command, "patrolRunId", None) or ((command.payloadJson or {}).get("patrolRunId"))
    run = await db.get(VisionPatrolRun, run_id) if run_id else None
    if run is None:
        return
    if evidence is None or getattr(command, "status", None) == "FAILED":
        run.status, run.completedAt = "FAILED", datetime.now(timezone.utc)
        run.error = ((command.resultJson or {}).get("error") if getattr(command, "resultJson", None) else None) \
            or "The gateway returned no frame."
        return
    evidence.patrolRunId = run.id
    run.frameEvidenceId, run.status = evidence.id, "FRAME_RECEIVED"
    await db.flush()


async def process_runs(db: Any, now: datetime | None = None) -> dict[str, Any]:
    """FRAME_RECEIVED runs → enrichment → PATROL_VLM candidates."""
    from app.models.plant import Area  # noqa: PLC0415
    from app.models.vision import VisionEvidence, VisionRuleDef  # noqa: PLC0415
    from app.services import storage  # noqa: PLC0415
    from app.services.observation_snap import load_stop_rows  # noqa: PLC0415
    from app.services.vision import aggregator, enrichment  # noqa: PLC0415
    from app.services.vision import settings as vsettings  # noqa: PLC0415

    now = as_utc(now) or datetime.now(timezone.utc)
    runs = list((await db.execute(
        select(VisionPatrolRun).where(VisionPatrolRun.status == "FRAME_RECEIVED")
        .order_by(VisionPatrolRun.requestedAt).limit(MAX_RUNS_PER_TICK)
    )).scalars().all())
    done = failed = findings = 0
    rule = await db.get(VisionRuleDef, "PATROL_VLM")
    for run in runs:
        eff = await vsettings.for_plant(db, run.plantId)
        why = disabled_reason(eff, vsettings.is_airgapped())
        camera = await db.get(VisionCamera, run.cameraId)
        ev = await db.get(VisionEvidence, run.frameEvidenceId) if run.frameEvidenceId else None
        if why or camera is None or ev is None or rule is None:
            run.status, run.completedAt = ("SKIPPED" if why else "FAILED"), now
            run.error = why or "Frame, camera or PATROL_VLM rule missing."
            failed += 1
            continue
        run.status = "ENRICHING"
        await db.flush()
        area = await db.get(Area, camera.areaId)
        ctx = {"patrol": True, "area": area.name if area else None, "camera": camera.name}
        try:
            image = await asyncio.to_thread(storage.download_object, ev.storagePath)
        except Exception as e:  # noqa: BLE001
            run.status, run.completedAt, run.error = "FAILED", now, f"Frame could not be read: {str(e)[:120]}"
            failed += 1
            continue
        stop_rows = await load_stop_rows(db)
        raw, meta = await enrichment.analyze(image, stop_rows, ctx, patrol=True)
        result = enrichment.normalise(raw, stop_rows) if raw else None
        run.agentInvocationId = await enrichment.write_invocation(
            db, record_id=run.id, record_type="VisionPatrolRun", plant_id=run.plantId, creator_id=eff.service_user_id,
            context=ctx, meta=meta, suggestion=result, raw=raw,
        )
        if result is None:
            run.status, run.completedAt = "FAILED", now
            run.error = "The enrichment model was unavailable or timed out."
            failed += 1
            continue
        all_findings = ([result["primary"]] if result.get("primary") else []) + list(result.get("secondaryFindings") or [])
        ids = []
        for f in all_findings:
            state = aggregator.CandState(first=as_utc(ev.capturedAt) or now, last=as_utc(ev.capturedAt) or now,  # type: ignore[arg-type]
                                         event_count=0, track_keys=[], peak=f.get("confidence"))
            cand = await aggregator.create_candidate(
                db, camera=camera, zone=None, rule=rule, binding=None, state=state, eff=eff, now=now,
                source="PATROL", finding=f, patrol_run_id=run.id, primary_evidence_id=ev.id,
            )
            ids.append(cand.id)
        if ids:
            ev.candidateId = ids[0]
        run.enrichmentJson = {"summary": result.get("summary"), "findings": len(ids)}
        run.findingsCount, run.candidateIds = len(ids), ids
        run.status, run.completedAt = "DONE", now
        done += 1
        findings += len(ids)
    await db.flush()
    return {"runs": len(runs), "done": done, "failed": failed, "findings": findings}


__all__ = ["GATEWAY_READS_PER_HOUR", "TooManyReads", "disabled_reason", "gateway_request", "next_run_at", "on_frame",
           "parse_hhmm", "process_runs", "request_frame", "run_now", "tick"]
