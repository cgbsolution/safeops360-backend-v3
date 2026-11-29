"""Gateway fleet: heartbeat processing, OFFLINE marking, server→edge commands.

Contract: docs/vision/ARCHITECTURE.md §4 (heartbeat) and the seams table
(`mark_offline`, `expire_commands`, `enqueue_command` are called by the
pipeline's jobs.py / patrol.py).

Status rules (pure, `gateway_status`):
  ONLINE    every reported camera online, queue ≤ 1000 events, licence ACTIVE
  DEGRADED  any reported camera offline, OR queue > 1000 events, OR licence not ACTIVE
  OFFLINE   set by `mark_offline` after 3 missed heartbeats (3 × HEARTBEAT_SEC)
  REVOKED   set only by an admin (device_auth.revoke); never changed here

Coverage (pure, `coverage_seconds` + `split_by_local_day`): each online camera
is credited `min(since_last_heartbeat, 2 × HEARTBEAT_SEC)` seconds, split
across plant-local days when the interval crosses midnight, accumulated in
VisionCameraCoverage (capped at 86 400 s per day by the CHECK). The cap means
a gateway that was silent for an hour is credited at most 2 minutes, never the
silent hour.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models._base import gen_id
from app.models.vision import (
    COMMAND_KINDS,
    TENANT_DEFAULT,
    VisionCamera,
    VisionCameraCoverage,
    VisionCameraStatusLog,
    VisionConfigVersion,
    VisionGateway,
    VisionGatewayCommand,
    VisionGatewayHeartbeat,
)

HEARTBEAT_SEC = 60
CONFIG_POLL_SEC = 300
MISSED_HEARTBEATS_OFFLINE = 3
QUEUE_DEGRADED_EVENTS = 1000
COMMANDS_PER_HEARTBEAT = 20
DAY_SECONDS = 86_400
# Fixed offsets for common plant zones, used when the OS has no tz database
# (Windows dev boxes without the tzdata package). Production Linux has one.
_FALLBACK_OFFSETS_MIN = {"Asia/Kolkata": 330, "Asia/Calcutta": 330, "UTC": 0, "Etc/UTC": 0, "GMT": 0}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(d: datetime | None) -> datetime | None:
    if d is None:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def tz_for(name: str | None) -> tzinfo:
    """The plant timezone; falls back to a fixed offset, then UTC."""
    name = name or "Asia/Kolkata"
    try:
        from zoneinfo import ZoneInfo  # noqa: PLC0415

        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 — ZoneInfoNotFoundError / missing tzdata
        mins = _FALLBACK_OFFSETS_MIN.get(name)
        return timezone(timedelta(minutes=mins)) if mins is not None else timezone.utc


def timezone_known(name: str) -> bool:
    try:
        from zoneinfo import ZoneInfo  # noqa: PLC0415

        ZoneInfo(name)
        return True
    except Exception:  # noqa: BLE001
        return name in _FALLBACK_OFFSETS_MIN


# ── pure rules ───────────────────────────────────────────────────────────────
def degraded_reasons(*, cameras: list[dict[str, Any]], queue_events: int | None,
                     license_state: str | None) -> list[str]:
    """Why a gateway is DEGRADED (empty → ONLINE). `cameras` are the reported
    cameras that belong to this gateway: [{cameraId, online}]."""
    reasons: list[str] = []
    offline = [c["cameraId"] for c in cameras if not c.get("online")]
    if offline:
        reasons.append(f"{len(offline)} camera(s) offline")
    if (queue_events or 0) > QUEUE_DEGRADED_EVENTS:
        reasons.append(f"uplink queue backlog: {queue_events} events")
    if (license_state or "").upper() != "ACTIVE":
        reasons.append(f"licence state {license_state or 'unknown'}")
    return reasons


def gateway_status(*, cameras: list[dict[str, Any]], queue_events: int | None, license_state: str | None) -> str:
    return "DEGRADED" if degraded_reasons(cameras=cameras, queue_events=queue_events,
                                          license_state=license_state) else "ONLINE"


def coverage_seconds(last_heartbeat_at: datetime | None, now: datetime, heartbeat_sec: int = HEARTBEAT_SEC) -> int:
    """`min(since_last_heartbeat, 2 × heartbeatSec)`; 0 without a previous contact
    or when the clock went backwards."""
    last = _aware(last_heartbeat_at)
    if last is None:
        return 0
    since = (now - last).total_seconds()
    if since <= 0:
        return 0
    return int(min(since, 2 * heartbeat_sec))


def split_by_local_day(end: datetime, seconds: int, tz: tzinfo) -> list[tuple[date, int]]:
    """Split the interval [end − seconds, end] into plant-local days."""
    if seconds <= 0:
        return []
    start = end - timedelta(seconds=seconds)
    out: list[tuple[date, int]] = []
    cur = start
    remaining = seconds
    while remaining > 0:
        local = cur.astimezone(tz)
        next_midnight_local = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        to_midnight = int((next_midnight_local - local).total_seconds())
        take = min(remaining, max(to_midnight, 1))
        out.append((local.date(), take))
        remaining -= take
        cur = cur + timedelta(seconds=take)
    # merge same-day pieces (defensive: DST jumps)
    merged: dict[date, int] = {}
    for d, s in out:
        merged[d] = merged.get(d, 0) + s
    return sorted(merged.items())


def camera_status_for(online: bool | None, active: bool) -> str:
    if not active:
        return "DISABLED"
    return "ONLINE" if online else "OFFLINE"


def frames_delta(current: int | None, previous: int | None) -> int:
    """Frames processed since the previous heartbeat (the counter resets when
    the agent restarts: a smaller value is the new run's total)."""
    cur = int(current or 0)
    prev = int(previous or 0)
    if cur < 0:
        return 0
    return cur - prev if cur >= prev else cur


def trim_models(models: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    out = []
    for m in models or []:
        if not isinstance(m, dict) or not m.get("modelId"):
            continue
        out.append({
            "modelId": str(m.get("modelId"))[:80],
            "version": str(m.get("version") or "")[:40] or None,
            "sha256": str(m.get("sha256") or "")[:64] or None,
            "role": str(m.get("role") or "base")[:20].lower(),
            "classes": sorted({str(c)[:40] for c in (m.get("classes") or []) if c})[:200],
        })
    return out


# ── rule availability from the installed models ──────────────────────────────
# Classes only a PPE-role model can provide (the brief's PPE model slot). A base
# person/vehicle detector that happened to list one of these would not count.
PPE_CLASSES = frozenset({"helmet", "no_helmet", "vest", "no_vest", "harness", "phone", "fire", "smoke"})
GENERIC_OBJECT = "object"  # any base model provides a generic object class


def provided_classes(installed_models: list[dict[str, Any]] | None) -> set[str]:
    out: set[str] = set()
    for m in installed_models or []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "base").lower()
        classes = {str(c) for c in (m.get("classes") or [])}
        if role == "ppe":
            out |= classes
        else:
            out |= {c for c in classes if c not in PPE_CLASSES}
            if role == "base":
                out.add(GENERIC_OBJECT)
    return out


def rule_availability(*, scope: str, required_classes: list[str] | None,
                      installed_models: list[dict[str, Any]] | None) -> tuple[bool, str | None, list[str]]:
    """(available, unavailableReason, missingClasses) for one rule on one gateway."""
    if scope == "SERVER":
        return False, "Runs on the server from the virtual safety walk, not from a camera binding", []
    required = [c for c in (required_classes or []) if c]
    if not required:
        return True, None, []
    if installed_models is None:
        return False, "This gateway has not reported its installed models yet", list(required)
    have = provided_classes(installed_models)
    missing = [c for c in required if c not in have]
    if not missing:
        return True, None, []
    ppe = [c for c in missing if c in PPE_CLASSES]
    if ppe:
        return False, (f"Needs a PPE model on this gateway (missing classes: {', '.join(missing)}); "
                       "until one is installed this rule never fires"), missing
    return False, f"Missing model classes on this gateway: {', '.join(missing)}", missing


# ── heartbeat ────────────────────────────────────────────────────────────────
@dataclass
class HeartbeatResult:
    status: str
    commands: list[dict[str, Any]] = field(default_factory=list)
    latest_config_version: int = 0
    rotate_token: bool = False


async def latest_config_version(db: AsyncSession, gateway_id: str) -> int:
    v = await db.scalar(select(func.max(VisionConfigVersion.version)).where(VisionConfigVersion.gatewayId == gateway_id))
    return int(v or 0)


async def _add_coverage(db: AsyncSession, cam: VisionCamera, day: date, seconds: int, frames: int) -> None:
    stmt = pg_insert(VisionCameraCoverage).values(
        id=gen_id(), tenantId=TENANT_DEFAULT, plantId=cam.plantId, cameraId=cam.id, areaId=cam.areaId,
        day=day, onlineSeconds=min(seconds, DAY_SECONDS), framesProcessed=max(frames, 0),
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["cameraId", "day"],
        set_={
            "onlineSeconds": func.least(DAY_SECONDS, VisionCameraCoverage.onlineSeconds + stmt.excluded.onlineSeconds),
            "framesProcessed": VisionCameraCoverage.framesProcessed + stmt.excluded.framesProcessed,
            "updatedAt": func.now(),
        },
    )
    await db.execute(stmt)


async def deliver_commands(db: AsyncSession, gateway_id: str, now: datetime) -> list[dict[str, Any]]:
    """PENDING, unexpired commands → DELIVERED, returned to the agent (at most once)."""
    rows = (await db.execute(
        select(VisionGatewayCommand)
        .where(VisionGatewayCommand.gatewayId == gateway_id)
        .where(VisionGatewayCommand.status == "PENDING")
        .where((VisionGatewayCommand.expiresAt.is_(None)) | (VisionGatewayCommand.expiresAt > now))
        .order_by(VisionGatewayCommand.createdAt)
        .limit(COMMANDS_PER_HEARTBEAT)
        .with_for_update(skip_locked=True)
    )).scalars().all()
    out = []
    for c in rows:
        c.status = "DELIVERED"
        c.deliveredAt = now
        out.append({"id": c.id, "kind": c.kind, "cameraId": c.cameraId, "payload": c.payloadJson or {}})
    return out


async def process_heartbeat(db: AsyncSession, gateway: VisionGateway, hb: dict[str, Any],
                            *, plant_timezone: str | None = None, now: datetime | None = None) -> HeartbeatResult:
    """Apply one heartbeat (already schema-validated, as a dict) to the gateway,
    its cameras, coverage and the timeline; deliver pending commands. Does not
    commit."""
    now = now or _now()
    tz = tz_for(plant_timezone)
    cams = {c.id: c for c in (await db.execute(
        select(VisionCamera).where(VisionCamera.gatewayId == gateway.id)
    )).scalars().all()}

    reported = [c for c in (hb.get("cameras") or []) if isinstance(c, dict) and c.get("cameraId")]
    mine = [c for c in reported if c["cameraId"] in cams]
    unknown = sorted({c["cameraId"] for c in reported if c["cameraId"] not in cams})[:20]
    active_reported = [c for c in mine if cams[c["cameraId"]].active]
    queue = (hb.get("queueDepth") or {})
    queue_events = int(queue.get("events") or 0)
    lic = hb.get("licenseState")
    reasons = degraded_reasons(cameras=active_reported, queue_events=queue_events, license_state=lic)
    status = "DEGRADED" if reasons else "ONLINE"

    # previous per-camera frame counters (from the last heartbeat we kept)
    prev_frames = {c.get("cameraId"): c.get("framesProcessed")
                   for c in ((gateway.healthJson or {}).get("cameras") or []) if isinstance(c, dict)}
    credit = coverage_seconds(gateway.lastHeartbeatAt, now, HEARTBEAT_SEC)

    for c in mine:
        cam = cams[c["cameraId"]]
        online = bool(c.get("online"))
        new_status = camera_status_for(online, cam.active)
        fps = c.get("fps")
        cam.achievedFps = float(fps) if isinstance(fps, (int, float)) and not isinstance(fps, bool) else None
        lfa = c.get("lastFrameAt")
        if isinstance(lfa, datetime):
            cam.lastFrameAt = _aware(lfa)
        if new_status != cam.status:
            db.add(VisionCameraStatusLog(cameraId=cam.id, status=new_status, achievedFps=cam.achievedFps,
                                         note=f"heartbeat (was {cam.status})", at=now))
            cam.status = new_status
        if online and cam.active and credit > 0:
            frames = frames_delta(c.get("framesProcessed"), prev_frames.get(cam.id))
            pieces = split_by_local_day(now, credit, tz)
            for i, (day, secs) in enumerate(pieces):
                # frames go to the last (current) day piece
                await _add_coverage(db, cam, day, secs, frames if i == len(pieces) - 1 else 0)

    models = trim_models(hb.get("models"))
    online_n = sum(1 for c in active_reported if c.get("online"))
    gateway.status = status
    gateway.agentVersion = (hb.get("agentVersion") or gateway.agentVersion)
    gateway.configVersionApplied = hb.get("configVersion")
    gateway.lastHeartbeatAt = now
    gateway.licenseState = lic
    gateway.installedModels = models
    gateway.healthJson = {
        "receivedAt": now.isoformat(),
        "uptimeSec": hb.get("uptimeSec"),
        "queueDepth": {"events": queue_events, "evidence": int(queue.get("evidence") or 0),
                       "bytes": int(queue.get("bytes") or 0)},
        "capabilities": hb.get("capabilities") or {},
        "cameras": [{
            "cameraId": c["cameraId"], "online": bool(c.get("online")), "fps": c.get("fps"),
            "lastFrameAt": c["lastFrameAt"].isoformat() if isinstance(c.get("lastFrameAt"), datetime) else c.get("lastFrameAt"),
            "decodeErrors": c.get("decodeErrors"), "framesProcessed": c.get("framesProcessed"),
        } for c in mine],
        "unknownCameraIds": unknown,
        "system": hb.get("system") or {},
        "degradedReasons": reasons,
    }
    db.add(VisionGatewayHeartbeat(
        gatewayId=gateway.id, at=now, status=status, queueDepth=queue_events,
        configVersion=hb.get("configVersion"), camerasOnline=online_n,
        camerasTotal=sum(1 for c in cams.values() if c.active), systemJson=hb.get("system") or None,
    ))
    commands = await deliver_commands(db, gateway.id, now)
    return HeartbeatResult(
        status=status, commands=commands,
        latest_config_version=await latest_config_version(db, gateway.id),
        rotate_token=bool(gateway.rotationRequested),
    )


# ── jobs (called by the pipeline's jobs.py) ──────────────────────────────────
async def mark_offline(db: AsyncSession, now: datetime) -> int:
    """ONLINE/DEGRADED gateways silent for 3 heartbeats → OFFLINE, and their
    online cameras → OFFLINE (with a status-log row). Returns gateways changed.
    Does not commit."""
    now = _aware(now) or _now()
    cutoff = now - timedelta(seconds=MISSED_HEARTBEATS_OFFLINE * HEARTBEAT_SEC)
    gws = (await db.execute(
        select(VisionGateway)
        .where(VisionGateway.status.in_(("ONLINE", "DEGRADED")))
        .where((VisionGateway.lastHeartbeatAt.is_(None)) | (VisionGateway.lastHeartbeatAt < cutoff))
        .with_for_update(skip_locked=True)
    )).scalars().all()
    for gw in gws:
        gw.status = "OFFLINE"
        cams = (await db.execute(
            select(VisionCamera).where(VisionCamera.gatewayId == gw.id).where(VisionCamera.status == "ONLINE")
        )).scalars().all()
        for cam in cams:
            cam.status = "OFFLINE"
            db.add(VisionCameraStatusLog(cameraId=cam.id, status="OFFLINE", achievedFps=None,
                                         note="gateway missed 3 heartbeats", at=now))
    return len(gws)


async def expire_commands(db: AsyncSession, now: datetime) -> int:
    """PENDING/DELIVERED commands past expiresAt → EXPIRED. Returns the count.
    Does not commit."""
    now = _aware(now) or _now()
    res = await db.execute(
        update(VisionGatewayCommand)
        .where(VisionGatewayCommand.status.in_(("PENDING", "DELIVERED")))
        .where(VisionGatewayCommand.expiresAt.is_not(None))
        .where(VisionGatewayCommand.expiresAt < now)
        .values(status="EXPIRED", completedAt=now)
        .execution_options(synchronize_session=False)
    )
    return int(res.rowcount or 0)


async def enqueue_command(db: AsyncSession, *, gateway_id: str, camera_id: str | None, kind: str,
                          payload: dict[str, Any] | None, requested_by: str | None,
                          patrol_run_id: str | None = None, ttl_sec: int = 600) -> VisionGatewayCommand:
    """Queue a server→edge request; it rides back on the gateway's next
    heartbeat response. Flushes (so `.id` is set), does not commit."""
    if kind not in COMMAND_KINDS:
        raise ValueError(f"unknown command kind {kind!r}; expected one of {COMMAND_KINDS}")
    ttl = max(30, min(int(ttl_sec or 600), 86_400))
    now = _now()
    cmd = VisionGatewayCommand(
        id=gen_id(), tenantId=TENANT_DEFAULT, gatewayId=gateway_id, cameraId=camera_id, kind=kind,
        status="PENDING", payloadJson=payload or {}, patrolRunId=patrol_run_id, requestedById=requested_by,
        createdAt=now, expiresAt=now + timedelta(seconds=ttl),
    )
    db.add(cmd)
    await db.flush()
    return cmd


__all__ = [
    "HEARTBEAT_SEC", "CONFIG_POLL_SEC", "QUEUE_DEGRADED_EVENTS", "HeartbeatResult",
    "tz_for", "timezone_known", "degraded_reasons", "gateway_status", "coverage_seconds",
    "split_by_local_day", "camera_status_for", "frames_delta", "trim_models",
    "PPE_CLASSES", "provided_classes", "rule_availability",
    "latest_config_version", "deliver_commands", "process_heartbeat",
    "mark_offline", "expire_commands", "enqueue_command",
]
