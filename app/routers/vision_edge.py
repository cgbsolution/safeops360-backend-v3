"""Edge-facing SafeOps Vision API (device-token auth). Built by the core workstream; contract in docs/vision/ARCHITECTURE.md §4.

  POST /api/vision/edge/enrol                  enrolment code → device token (no token yet)
  POST /api/vision/edge/rotate                 new device token; the presenting token stays valid 10 min
  GET  /api/vision/edge/config?have={version}  the published gateway config (or {unchanged})
  POST /api/vision/edge/heartbeat              health in → status, commands, rotateToken out
  POST /api/vision/edge/events                 idempotent batch of detection events (≤ 500)
  POST /api/vision/edge/evidence               multipart meta + file; blur-checked before any write
  POST /api/vision/edge/commands/{id}/result   SNAPSHOT / PATROL_FRAME outcome
  POST /api/vision/edge/patrol-frames          the gateway asks for one of its frames to be read on the
                                               virtual safety walk (e.g. a recorded clip analysed on site)
  GET  /api/vision/edge/patrol-frames/{id}     that read's status and the Review Queue items it raised

Every route but /enrol depends on `device_auth.current_gateway`, which reads
the `X-Vision-Device-Token` HEADER only and looks the hash up on every request
(revocation and rotation are effective on the next call). The agent calls the
backend URL directly; the Next proxy only forwards user sessions.

Writes commit inside the handler, after the pipeline hooks
(`hooks.on_events_ingested` / `on_evidence_stored` / `on_command_result`) have
run in the same transaction: if a hook fails, nothing from the request is
kept and the agent retries.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit_context import AuditActor, set_actor
from app.core.db import get_db
from app.models._base import gen_id
from app.models.vision import (
    TENANT_DEFAULT,
    VisionCamera,
    VisionCandidate,
    VisionDetectionEvent,
    VisionEvidence,
    VisionGateway,
    VisionGatewayCommand,
    VisionPatrolRun,
    VisionRuleDef,
    VisionZone,
)
from app.schemas.vision import CommandResultIn, EdgeEventIn, EnrolIn, EventsIn, HeartbeatIn, PatrolFrameIn
from app.services import audit_log
from app.services.vision import config_publish, device_auth, fleet, hooks, patrol
from app.services.vision import evidence as evidence_svc
from app.services.vision import settings as vsettings
from app.services.vision.device_auth import current_gateway

router = APIRouter(prefix="/api/vision/edge", tags=["vision-edge"])

MAX_BATCH = 500
REASONS = ("unknown_camera", "camera_not_on_gateway", "unknown_rule", "plant_disabled", "malformed")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def _stamp_actor(request: Request, gateway: VisionGateway) -> None:
    """Attribute any audit entry written during this request to the gateway."""
    set_actor(AuditActor(actor_id=f"vision-gateway:{gateway.id}", actor_type="SYSTEM", actor_ip=_ip(request)))


# ── enrolment / rotation ─────────────────────────────────────────────────────
@router.post("/enrol")
async def enrol(body: EnrolIn, request: Request, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    try:
        gateway, raw = await device_auth.enrol(
            db, body.enrolmentCode, agent_version=body.agentVersion, hardware=body.hardware, ip=_ip(request),
        )
    except device_auth.DeviceAuthError as e:
        raise e.http() from None
    _stamp_actor(request, gateway)
    await audit_log.record_event(
        db, entity_type="VisionGateway", entity_id=gateway.id, action="ENROL", entity_code=gateway.name,
        plant_id=gateway.plantId, after={"tokenPrefix": gateway.tokenPrefix, "agentVersion": gateway.agentVersion},
    )
    await db.commit()
    return {
        "gatewayId": gateway.id, "plantId": gateway.plantId, "deviceToken": raw,
        "tokenPrefix": gateway.tokenPrefix, "heartbeatSec": fleet.HEARTBEAT_SEC,
        "configPollSec": fleet.CONFIG_POLL_SEC,
    }


@router.post("/rotate")
async def rotate(request: Request, gateway: VisionGateway = Depends(current_gateway),
                 db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    _stamp_actor(request, gateway)
    presented = request.headers.get("X-Vision-Device-Token")  # header only; current_gateway already validated it
    raw = device_auth.rotate(gateway, presented_hash=device_auth.hash_secret(presented) if presented else None)
    await audit_log.record_event(
        db, entity_type="VisionGateway", entity_id=gateway.id, action="ROTATE_TOKEN", entity_code=gateway.name,
        plant_id=gateway.plantId, after={"tokenPrefix": gateway.tokenPrefix},
    )
    await db.commit()
    return {"deviceToken": raw, "tokenPrefix": gateway.tokenPrefix}


# ── config ───────────────────────────────────────────────────────────────────
@router.get("/config")
async def get_config(have: int | None = Query(None, ge=0), gateway: VisionGateway = Depends(current_gateway),
                     db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    return await config_publish.edge_config(db, gateway, have)


# ── heartbeat ────────────────────────────────────────────────────────────────
@router.post("/heartbeat")
async def heartbeat(body: HeartbeatIn, gateway: VisionGateway = Depends(current_gateway),
                    db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    base = await vsettings.load(db)
    now = _now()
    res = await fleet.process_heartbeat(db, gateway, body.model_dump(), plant_timezone=base.timezone, now=now)
    await db.commit()
    return {
        "serverTime": now.isoformat(),
        "latestConfigVersion": res.latest_config_version,
        "rotateToken": res.rotate_token,
        "commands": res.commands,
    }


# ── events ───────────────────────────────────────────────────────────────────
def classify_events(raw_events: list[Any], *, gateway_id: str, plant_id: str, plant_enabled: bool,
                    cameras: dict[str, tuple[str, set[str]]], rule_codes: set[str],
                    now: datetime | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[int]]:
    """Pure. Per input event, in order: a result stub and, for events that pass,
    the row to insert. `cameras` maps every referenced camera id that exists to
    (its gatewayId, the ids of its zones). Returns (results, rows, row_result_index).

    Checks, first failure wins: malformed → unknown_camera → camera_not_on_gateway
    → key prefix `{gatewayId}:{cameraId}:` (malformed) → zone not on the camera
    (malformed) → unknown_rule → plant_disabled. A key repeated inside the batch
    is a `duplicate` of its first occurrence. Accepted-vs-duplicate against the
    database is decided by the INSERT … ON CONFLICT DO NOTHING that follows."""
    now = now or datetime.now(timezone.utc)
    results: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    idx: list[int] = []
    seen: set[str] = set()
    for raw in raw_events:
        key = raw.get("idempotencyKey") if isinstance(raw, dict) else None
        key = key if isinstance(key, str) else None
        try:
            ev = EdgeEventIn.model_validate(raw)
        except ValidationError as e:
            first = e.errors()[0] if e.errors() else {}
            where = ".".join(str(x) for x in first.get("loc", ())) or "event"
            results.append({"idempotencyKey": key, "status": "rejected", "reason": "malformed",
                            "detail": f"{where}: {first.get('msg', 'invalid')}"})
            continue

        def reject(reason: str, detail: str | None = None, _ev: EdgeEventIn = ev) -> None:
            r = {"idempotencyKey": _ev.idempotencyKey, "status": "rejected", "reason": reason}
            if detail:
                r["detail"] = detail
            results.append(r)

        cam = cameras.get(ev.cameraId)
        if cam is None:
            reject("unknown_camera")
            continue
        cam_gateway, zone_ids = cam
        if cam_gateway != gateway_id:
            reject("camera_not_on_gateway")
            continue
        prefix = f"{gateway_id}:{ev.cameraId}:"
        if not ev.idempotencyKey.startswith(prefix) or len(ev.idempotencyKey) == len(prefix):
            reject("malformed", f"idempotencyKey must start with {prefix}")
            continue
        if ev.zoneId is not None and ev.zoneId not in zone_ids:
            reject("malformed", "zoneId is not a zone of this camera")
            continue
        if ev.ruleCode not in rule_codes:
            reject("unknown_rule")
            continue
        if not plant_enabled:
            reject("plant_disabled")
            continue
        if ev.idempotencyKey in seen:
            results.append({"idempotencyKey": ev.idempotencyKey, "status": "duplicate"})
            continue
        seen.add(ev.idempotencyKey)
        results.append({"idempotencyKey": ev.idempotencyKey, "status": "pending"})
        idx.append(len(results) - 1)
        rows.append({
            "id": gen_id(), "tenantId": TENANT_DEFAULT, "plantId": plant_id,
            "idempotencyKey": ev.idempotencyKey, "gatewayId": gateway_id, "cameraId": ev.cameraId,
            "zoneId": ev.zoneId, "ruleCode": ev.ruleCode, "trackId": ev.trackId, "trackCount": ev.trackCount,
            "episodeUuid": ev.episodeUuid, "startedAt": ev.startedAt, "endedAt": ev.endedAt,
            "peakConfidence": ev.peakConfidence, "framesCount": ev.framesCount, "source": ev.source,
            "payloadJson": ev.payload, "receivedAt": now,
        })
    return results, rows, idx


def settle_results(results: list[dict[str, Any]], rows: list[dict[str, Any]], idx: list[int],
                   inserted: dict[str, str], existing: dict[str, str]) -> list[dict[str, Any]]:
    """Pure. `inserted` / `existing` map idempotencyKey → event id for rows the
    INSERT created and rows that were already there."""
    for row, i in zip(rows, idx, strict=True):
        k = row["idempotencyKey"]
        if k in inserted:
            results[i] = {"idempotencyKey": k, "status": "accepted", "eventId": inserted[k]}
        else:
            results[i] = {"idempotencyKey": k, "status": "duplicate", "eventId": existing.get(k)}
    for r in results:
        if r.get("status") == "duplicate" and "eventId" not in r:
            r["eventId"] = existing.get(r["idempotencyKey"]) or inserted.get(r["idempotencyKey"])
    return results


async def _lookup_context(db: AsyncSession, raw_events: list[Any]) -> tuple[dict[str, tuple[str, set[str]]], set[str]]:
    cam_ids = sorted({e.get("cameraId") for e in raw_events if isinstance(e, dict) and isinstance(e.get("cameraId"), str)})
    cameras: dict[str, tuple[str, set[str]]] = {}
    if cam_ids:
        for cid, gid in (await db.execute(
            select(VisionCamera.id, VisionCamera.gatewayId).where(VisionCamera.id.in_(cam_ids))
        )).all():
            cameras[cid] = (gid, set())
        if cameras:
            for zid, cid in (await db.execute(
                select(VisionZone.id, VisionZone.cameraId).where(VisionZone.cameraId.in_(list(cameras)))
            )).all():
                cameras[cid][1].add(zid)
    rules = set((await db.execute(select(VisionRuleDef.code))).scalars().all())
    return cameras, rules


async def _insert_events(db: AsyncSession, rows: list[dict[str, Any]]) -> dict[str, str]:
    """INSERT … ON CONFLICT ("idempotencyKey") DO NOTHING RETURNING: only the
    rows actually created come back (key → id); the rest already existed."""
    if not rows:
        return {}
    stmt = (pg_insert(VisionDetectionEvent).values(rows)
            .on_conflict_do_nothing(index_elements=["idempotencyKey"])
            .returning(VisionDetectionEvent.id, VisionDetectionEvent.idempotencyKey))
    return {k: i for i, k in (await db.execute(stmt)).all()}


async def _existing_ids(db: AsyncSession, keys: list[str], gateway_id: str) -> dict[str, str]:
    if not keys:
        return {}
    return {k: i for k, i in (await db.execute(
        select(VisionDetectionEvent.idempotencyKey, VisionDetectionEvent.id)
        .where(VisionDetectionEvent.idempotencyKey.in_(sorted(set(keys))))
        .where(VisionDetectionEvent.gatewayId == gateway_id)
    )).all()}


async def _load_events(db: AsyncSession, ids: list[str]) -> dict[str, VisionDetectionEvent]:
    if not ids:
        return {}
    return {e.id: e for e in (await db.execute(
        select(VisionDetectionEvent).where(VisionDetectionEvent.id.in_(ids))
    )).scalars().all()}


@router.post("/events")
async def post_events(body: EventsIn, request: Request, gateway: VisionGateway = Depends(current_gateway),
                      db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    _stamp_actor(request, gateway)
    if len(body.events) > MAX_BATCH:  # also enforced by the schema
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, f"At most {MAX_BATCH} events per batch")
    eff = await vsettings.for_plant(db, gateway.plantId)
    cameras, rules = await _lookup_context(db, body.events)
    results, rows, idx = classify_events(
        body.events, gateway_id=gateway.id, plant_id=gateway.plantId, plant_enabled=eff.enabled,
        cameras=cameras, rule_codes=rules,
    )
    inserted = await _insert_events(db, rows)
    dup_keys = [r["idempotencyKey"] for r in rows if r["idempotencyKey"] not in inserted]
    dup_keys += [r["idempotencyKey"] for r in results if r.get("status") == "duplicate"]
    existing = await _existing_ids(db, dup_keys, gateway.id)
    results = settle_results(results, rows, idx, inserted, existing)
    if inserted:
        loaded = await _load_events(db, list(inserted.values()))
        new_events = [loaded[inserted[r["idempotencyKey"]]] for r in rows
                      if r["idempotencyKey"] in inserted and inserted[r["idempotencyKey"]] in loaded]
        # the pipeline (aggregator) runs in THIS transaction: if it fails the
        # events are not kept and the agent's retry re-delivers them
        await hooks.on_events_ingested(db, gateway, new_events)
    await db.commit()
    return {"results": results}


# ── evidence ─────────────────────────────────────────────────────────────────
@router.post("/evidence")
async def post_evidence(request: Request, meta: str = Form(...), file: UploadFile = File(...),
                        gateway: VisionGateway = Depends(current_gateway),
                        db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    _stamp_actor(request, gateway)
    try:
        ev, duplicate, event, _command = await evidence_svc.accept_upload(db, gateway, meta, file)
    except evidence_svc.EvidenceRejected as e:
        raise HTTPException(e.status_code, e.detail) from None
    if not duplicate and event is not None:
        await hooks.on_evidence_stored(db, ev)
    await db.commit()
    return {"evidenceId": ev.id, "duplicate": duplicate}


# ── command results ──────────────────────────────────────────────────────────
@router.post("/commands/{command_id}/result")
async def command_result(command_id: str, body: CommandResultIn, request: Request,
                         gateway: VisionGateway = Depends(current_gateway),
                         db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    _stamp_actor(request, gateway)
    cmd = await db.get(VisionGatewayCommand, command_id)
    if cmd is None or cmd.gatewayId != gateway.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No command with this id for this gateway")
    if cmd.status in ("DONE", "FAILED"):
        return {"id": cmd.id, "status": cmd.status, "duplicate": True}
    if cmd.status == "EXPIRED":
        raise HTTPException(status.HTTP_409_CONFLICT, "Command expired before its result arrived")
    ev: VisionEvidence | None = None
    if body.status == "DONE":
        if not body.evidenceId:
            raise HTTPException(422, "A DONE result needs the evidenceId of the uploaded frame")
        ev = await db.get(VisionEvidence, body.evidenceId)
        if ev is None or ev.commandId != cmd.id:
            raise HTTPException(422, "evidenceId was not uploaded for this command")
    now = _now()
    cmd.status = body.status
    cmd.completedAt = now
    cmd.resultJson = {"evidenceId": ev.id if ev else None, "error": body.error}
    if cmd.kind == "SNAPSHOT" and ev is not None and cmd.cameraId:
        cam = await db.get(VisionCamera, cmd.cameraId)
        if cam is not None and cam.gatewayId == gateway.id:
            cam.snapshotStoragePath = ev.storagePath
            cam.snapshotAt = ev.capturedAt
            cam.snapshotWidth = ev.width
            cam.snapshotHeight = ev.height
    await hooks.on_command_result(db, cmd, ev)
    await db.commit()
    return {"id": cmd.id, "status": cmd.status, "duplicate": False}


# ── gateway-requested safety-walk reads ──────────────────────────────────────
@router.post("/patrol-frames")
async def patrol_frame_request(body: PatrolFrameIn, request: Request, gateway: VisionGateway = Depends(current_gateway),
                               db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """Ask for one of this gateway's frames to be read on the virtual safety walk. Answer {patrolRunId,
    commandId}; then upload the blurred frame to /evidence (meta.commandId, kind SNAPSHOT) and post
    /commands/{commandId}/result, as for a portal Run now. 409 says why patrol cannot run; 429 past the
    hourly cap."""
    _stamp_actor(request, gateway)
    cam = await db.get(VisionCamera, body.cameraId)
    if cam is None or cam.gatewayId != gateway.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No camera with this id on this gateway")
    try:
        run, cmd = await patrol.gateway_request(db, cam, now=_now())
    except patrol.TooManyReads as e:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, str(e)) from None
    except ValueError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from None
    await db.commit()
    return {"patrolRunId": run.id, "commandId": cmd.id,
            "expiresAt": cmd.expiresAt.isoformat() if cmd.expiresAt else None}


@router.get("/patrol-frames/{run_id}")
async def patrol_frame_status(run_id: str, gateway: VisionGateway = Depends(current_gateway),
                              db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """Where a read of this gateway's frame is (REQUESTED → FRAME_RECEIVED → ENRICHING → DONE, or
    FAILED / SKIPPED with the reason), with the Review Queue items it raised. Only for this gateway."""
    run = await db.get(VisionPatrolRun, run_id)
    cam = await db.get(VisionCamera, run.cameraId) if run is not None else None
    if run is None or cam is None or cam.gatewayId != gateway.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No safety-walk read with this id for this gateway")
    found: list[VisionCandidate] = []
    if run.candidateIds:
        rows = (await db.execute(
            select(VisionCandidate).where(VisionCandidate.id.in_(list(run.candidateIds)))
        )).scalars().all()
        order = {cid: i for i, cid in enumerate(run.candidateIds)}
        found = sorted(rows, key=lambda c: order.get(c.id, len(order)))
    return {
        "id": run.id, "status": run.status, "error": run.error, "findingsCount": run.findingsCount,
        "summary": (run.enrichmentJson or {}).get("summary"),
        "findings": [{"number": c.number, "severity": c.severity, "title": (c.draftObservationJson or {}).get("title")}
                     for c in found],
    }


__all__ =["router", "classify_events", "settle_results", "REASONS", "MAX_BATCH"]
