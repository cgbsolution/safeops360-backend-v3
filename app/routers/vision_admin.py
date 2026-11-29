"""App-facing SafeOps Vision fleet/config/settings/evidence API. Built by the core workstream; contract in docs/vision/ARCHITECTURE.md §5.

  GET    /api/vision/capabilities?plantId=                auth        UI gating map
  GET    /api/vision/settings                             READ
  PATCH  /api/vision/settings                             CONFIGURE (all plants); privacy fields PRIVACY_ADMIN (all plants)
  GET    /api/vision/plant-settings?plantId=              READ        every plant in scope, with its effective settings
  PUT    /api/vision/plant-settings/{plantId}             CONFIGURE @plant; retention overrides also PRIVACY_ADMIN @plant
  GET    /api/vision/gateways?plantId=                    READ
  GET    /api/vision/gateways/{id}                        READ @plant (last 100 heartbeats, cameras, versions)
  POST   /api/vision/gateways                             GATEWAY_ADMIN @plant → code (shown once) + docker command
  POST   /api/vision/gateways/{id}/enrolment-code         GATEWAY_ADMIN @plant (re-enrolment)
  POST   /api/vision/gateways/{id}/revoke                 GATEWAY_ADMIN @plant
  POST   /api/vision/gateways/{id}/rotate-token           GATEWAY_ADMIN @plant
  GET    /api/vision/cameras?plantId=&areaId=&gatewayId=  READ
  GET    /api/vision/cameras/{id}                         READ @plant (zones, bindings, status log, candidates, snapshot)
  POST   /api/vision/cameras                              CONFIGURE @plant
  PATCH  /api/vision/cameras/{id}                         CONFIGURE @plant
  DELETE /api/vision/cameras/{id}                         CONFIGURE @plant (active=false)
  POST   /api/vision/cameras/{id}/snapshot-request        CONFIGURE @plant → {commandId}
  GET    /api/vision/cameras/{id}/status-log              READ @plant (status timeline)
  GET    /api/vision/cameras/{id}/zones                   READ @plant
  POST   /api/vision/zones · PATCH/DELETE /zones/{id}     CONFIGURE @plant (polygon validation)
  GET    /api/vision/rules/catalogue?gatewayId=           READ        + available / unavailableReason per gateway
  GET    /api/vision/bindings?cameraId=&plantId=          READ
  POST   /api/vision/bindings · PATCH/DELETE /{id}        CONFIGURE @plant (audited)
  POST   /api/vision/config/preview                       CONFIGURE @plant
  POST   /api/vision/config/publish                       CONFIGURE @plant (confirm:true; audited)
  GET    /api/vision/config/versions?gatewayId=           READ @plant
  GET    /api/vision/config/versions/{id}                 READ @plant (with payload)
  GET    /api/vision/evidence/{id}/url?action=            CLIP_VIEW @plant; download: CLIP_DOWNLOAD + clipDownloadAllowed
  GET    /api/vision/access-log?evidenceId=&userId=&from=&to=   PRIVACY_ADMIN

Every mutating endpoint calls `access.require(db, user.id, PERM, plant_id)`
server-side with the plant of the row it touches (loaded first, so the plant
comes from the database, never from the request); lists are narrowed with
`access.scope(...)`. Deployment-wide settings need the permission for ALL
plants — an OWN_PLANT holder can't change what every other plant runs.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import case, func, select, update
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.core.deps import get_current_user
from app.models._base import gen_id
from app.models.equipment import Equipment
from app.models.plant import Area, Plant
from app.models.user import Role, User
from app.models.vision import (
    GATEWAY_STATUSES,
    TENANT_DEFAULT,
    VisionCamera,
    VisionCameraStatusLog,
    VisionCandidate,
    VisionClipAccessLog,
    VisionConfigVersion,
    VisionEvidence,
    VisionGateway,
    VisionGatewayCommand,
    VisionGatewayHeartbeat,
    VisionPlantSettings,
    VisionRuleBinding,
    VisionRuleDef,
    VisionRulePerformance,
    VisionSettings,
    VisionZone,
)
from app.schemas.vision import (
    PLANT_PRIVACY_FIELDS,
    PRIVACY_FIELDS,
    BindingCreate,
    BindingPatch,
    CameraCreate,
    CameraPatch,
    ConfigPreviewIn,
    ConfigPublishIn,
    GatewayCreate,
    PlantSettingsIn,
    SettingsPatch,
    ZoneCreate,
    ZonePatch,
)
from app.services import audit_log
from app.services.permissions import PermissionContext, can
from app.services.vision import access, config_publish, device_auth, fleet, geometry
from app.services.vision import evidence as evidence_svc
from app.services.vision import settings as vsettings

router = APIRouter(prefix="/api/vision", tags=["vision"])

DEFAULT_EDGE_IMAGE = "safeops/safeops-edge-agent:1.0.0-cpu"  # edge-agent/scripts/build_image.sh naming
SNAPSHOT_TTL_SEC = 600


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(d: datetime | None) -> str | None:
    if d is None:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.isoformat()


def _ts(obj: Any, attr: str) -> str | None:
    """A server-maintained timestamp, read from the LOADED state only. After an
    UPDATE flush SQLAlchemy expires `updatedAt` (its onupdate is SQL now());
    touching it would lazy-load, which raises in async code."""
    try:
        return _iso(sa_inspect(obj).dict.get(attr))
    except Exception:  # noqa: BLE001 — not a mapped instance
        return _iso(getattr(obj, attr, None))


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def _422(msg: str) -> HTTPException:
    return HTTPException(422, msg)


async def _get_or_404(db: AsyncSession, model: Any, row_id: str, what: str) -> Any:
    row = await db.get(model, row_id)
    if row is None or (getattr(row, "tenantId", None) or TENANT_DEFAULT) != TENANT_DEFAULT:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"{what} not found")
    return row


async def _require_all_plants(db: AsyncSession, user_id: str, perm: str) -> None:
    """The permission must be held for ALL plants (deployment-wide settings)."""
    await access.require(db, user_id, perm)
    sc = await access.scope(db, user_id, perm)
    if not sc.all_plants:
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            f"Deployment-wide Vision settings need {perm} for all plants")


async def _list_scope(db: AsyncSession, user_id: str, plant_id: str | None, perm: str = access.READ):
    await access.require(db, user_id, perm)
    sc = await access.scope(db, user_id, perm)
    if plant_id and not sc.allows_plant(plant_id):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Plant is outside your access scope")
    return sc


async def _audit(db: AsyncSession, **kw: Any) -> None:
    await audit_log.record_event(db, **kw)


# ── serialisers ──────────────────────────────────────────────────────────────
def settings_out(s: VisionSettings) -> dict[str, Any]:
    return {
        "enrichmentEnabled": s.enrichmentEnabled, "patrolEnabled": s.patrolEnabled,
        "retentionDaysAccepted": s.retentionDaysAccepted, "retentionDaysRejected": s.retentionDaysRejected,
        "retentionDaysRawEvents": s.retentionDaysRawEvents, "clipDownloadAllowed": s.clipDownloadAllowed,
        "personAttributionEnabled": s.personAttributionEnabled, "datasetExportEnabled": s.datasetExportEnabled,
        "spotCheckPct": s.spotCheckPct, "mergeWindowSec": s.mergeWindowSec, "escalationAckSec": s.escalationAckSec,
        "timezone": s.timezone, "privacyNoticeText": s.privacyNoticeText, "updatedById": s.updatedById,
        "updatedAt": _ts(s, "updatedAt"), "airgapped": vsettings.is_airgapped(),
    }


def plant_settings_out(plant: Plant, row: VisionPlantSettings | None, base: VisionSettings) -> dict[str, Any]:
    eff = vsettings.effective(base, row, plant.id)
    return {
        "plantId": plant.id, "plantCode": plant.code, "plantName": plant.name,
        "configured": row is not None,
        "enabled": bool(row and row.enabled),
        "overrides": {
            "enrichmentEnabled": row.enrichmentEnabled if row else None,
            "patrolEnabled": row.patrolEnabled if row else None,
            "retentionDaysAccepted": row.retentionDaysAccepted if row else None,
            "retentionDaysRejected": row.retentionDaysRejected if row else None,
        },
        "serviceUserId": row.serviceUserId if row else None,
        "escalationRoles": list(row.escalationRoles or []) if row else [],
        "effective": {
            "enabled": eff.enabled,
            "enrichmentEnabled": eff.enrichment_enabled, "patrolEnabled": eff.patrol_enabled,
            "airgapped": vsettings.is_airgapped(),
            "retentionDaysAccepted": eff.retention_days_accepted, "retentionDaysRejected": eff.retention_days_rejected,
            "escalationRoles": list(eff.escalation_roles),
        },
        "updatedAt": _ts(row, "updatedAt") if row else None,
    }


def gateway_out(g: VisionGateway, *, cameras_total: int | None = None, cameras_online: int | None = None,
                latest_version: int | None = None, plant_name: str | None = None) -> dict[str, Any]:
    exp = g.enrolmentExpiresAt
    if exp is not None and exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    return {
        "id": g.id, "plantId": g.plantId, "plantName": plant_name, "name": g.name, "status": g.status,
        "agentVersion": g.agentVersion, "configVersionApplied": g.configVersionApplied,
        "latestConfigVersion": latest_version,
        "lastHeartbeatAt": _iso(g.lastHeartbeatAt), "licenseState": g.licenseState,
        "tokenPrefix": g.tokenPrefix, "enrolled": bool(g.tokenHash),
        "enrolmentPending": bool(g.enrolmentCodeHash) and exp is not None and exp > _now(),
        "enrolmentExpiresAt": _iso(exp), "rotationRequested": g.rotationRequested,
        "enrolledAt": _iso(g.enrolledAt), "rotatedAt": _iso(g.rotatedAt), "revokedAt": _iso(g.revokedAt),
        "installedModels": g.installedModels or [],
        "degradedReasons": (g.healthJson or {}).get("degradedReasons", []),
        "camerasTotal": cameras_total, "cameraCount": cameras_total, "camerasOnline": cameras_online,
        "createdAt": _ts(g, "createdAt"),
    }


def camera_out(c: VisionCamera, *, area_name: str | None = None, gateway_name: str | None = None,
               zone_count: int | None = None, binding_count: int | None = None) -> dict[str, Any]:
    return {
        "zoneCount": zone_count, "bindingCount": binding_count,
        "id": c.id, "plantId": c.plantId, "gatewayId": c.gatewayId, "gatewayName": gateway_name,
        "areaId": c.areaId, "areaName": area_name, "name": c.name, "vendor": c.vendor, "model": c.model,
        "streamUriRef": c.streamUriRef, "sampleFps": c.sampleFps, "status": c.status,
        "lastFrameAt": _iso(c.lastFrameAt), "achievedFps": c.achievedFps,
        "snapshotAt": _iso(c.snapshotAt), "snapshotWidth": c.snapshotWidth, "snapshotHeight": c.snapshotHeight,
        "hasSnapshot": bool(c.snapshotStoragePath), "fieldOfViewNote": c.fieldOfViewNote,
        "equipmentIds": list(c.equipmentIds or []), "calibration": c.calibrationJson,
        "nativeEvents": c.nativeEventsJson, "fullBodyBlur": bool(c.fullBodyBlur), "active": c.active,
        "createdAt": _ts(c, "createdAt"), "updatedAt": _ts(c, "updatedAt"),
    }


def zone_out(z: VisionZone) -> dict[str, Any]:
    return {
        "id": z.id, "plantId": z.plantId, "cameraId": z.cameraId, "name": z.name, "zoneType": z.zoneType,
        "polygon": z.polygon, "subLocation": z.subLocation, "equipmentId": z.equipmentId,
        "fullBodyBlur": bool(z.fullBodyBlur), "active": z.active,
        "createdAt": _ts(z, "createdAt"), "updatedAt": _ts(z, "updatedAt"),
    }


def binding_out(b: VisionRuleBinding, perf: tuple[float | None, int | None] | None = None) -> dict[str, Any]:
    """`perf` = (rolling30Precision, rolling30Reviewed) from the latest
    VisionRulePerformance row for (cameraId, ruleCode); None → both null."""
    precision, reviewed = perf if perf is not None else (None, None)
    return {
        "rolling30Precision": precision, "rolling30Reviewed": reviewed,
        "id": b.id, "plantId": b.plantId, "cameraId": b.cameraId, "zoneId": b.zoneId, "ruleCode": b.ruleCode,
        "enabled": b.enabled, "minConfidence": b.minConfidence, "dwellSec": b.dwellSec,
        "cooldownSec": b.cooldownSec, "minTrackFrames": b.minTrackFrames, "mergeWindowSec": b.mergeWindowSec,
        "activeSchedule": b.activeScheduleJson, "severityOverride": b.severityOverride,
        "requiredPpe": list(b.requiredPpe or []), "params": b.paramsJson,
        "autoPromoteEnabled": b.autoPromoteEnabled, "autoPromoteThreshold": b.autoPromoteThreshold,
        "autoPromoteMinReviews": b.autoPromoteMinReviews, "autoPromoteState": b.autoPromoteState,
        "autoPromoteStateReason": b.autoPromoteStateReason,
        "autoPromoteStateChangedAt": _iso(b.autoPromoteStateChangedAt),
        "updatedById": b.updatedById, "updatedAt": _ts(b, "updatedAt"),
    }


def rule_out(r: VisionRuleDef) -> dict[str, Any]:
    return {
        "code": r.code, "name": r.name, "description": r.description, "maturity": r.maturity, "scope": r.scope,
        "zoneTypes": list(r.zoneTypes or []), "requiredModelClasses": list(r.requiredModelClasses or []),
        "contextDependencies": list(r.contextDependencies or []),
        "defaultMinConfidence": r.defaultMinConfidence, "defaultDwellSec": r.defaultDwellSec,
        "defaultCooldownSec": r.defaultCooldownSec, "defaultMinTrackFrames": r.defaultMinTrackFrames,
        "defaultParams": r.defaultParams, "stopObservationType": r.stopObservationType,
        "stopCategoryCode": r.stopCategoryCode, "stopSubCategoryCode": r.stopSubCategoryCode,
        "defaultSeverity": r.defaultSeverity, "autoPromoteEligible": r.autoPromoteEligible,
        "escalate": r.escalate, "promoteTo": r.promoteTo, "sortOrder": r.sortOrder,
    }


def version_out(v: VisionConfigVersion, *, include_payload: bool = False) -> dict[str, Any]:
    out = {
        "id": v.id, "gatewayId": v.gatewayId, "version": v.version, "hash": v.payloadHash,
        "diff": v.diffJson, "publishedAt": _iso(v.publishedAt), "publishedById": v.publishedById,
    }
    if include_payload:
        out["payload"] = v.payloadJson
    return out


def _binding_snapshot(b: VisionRuleBinding) -> dict[str, Any]:
    d = binding_out(b)
    for k in ("updatedAt", "rolling30Precision", "rolling30Reviewed"):
        d.pop(k, None)
    return d


# ── read-side lookups for the list/detail payloads ───────────────────────────
async def _plant_names(db: AsyncSession, ids: list[str]) -> dict[str, str]:
    ids = sorted({i for i in ids if i})
    if not ids:
        return {}
    return dict((await db.execute(select(Plant.id, Plant.name).where(Plant.id.in_(ids)))).all())


async def _camera_counts(db: AsyncSession, ids: list[str]) -> tuple[dict[str, int], dict[str, int]]:
    """(active zones per camera, bindings per camera)."""
    if not ids:
        return {}, {}
    zones = dict((await db.execute(
        select(VisionZone.cameraId, func.count(VisionZone.id))
        .where(VisionZone.cameraId.in_(ids)).where(VisionZone.active.is_(True)).group_by(VisionZone.cameraId)
    )).all())
    binds = dict((await db.execute(
        select(VisionRuleBinding.cameraId, func.count(VisionRuleBinding.id))
        .where(VisionRuleBinding.cameraId.in_(ids)).group_by(VisionRuleBinding.cameraId)
    )).all())
    return {k: int(v) for k, v in zones.items()}, {k: int(v) for k, v in binds.items()}


async def _latest_performance(db: AsyncSession, camera_ids: list[str]) -> dict[tuple[str, str], tuple[float | None, int]]:
    """(cameraId, ruleCode) → (rolling30Precision, rolling30Reviewed) from the
    newest VisionRulePerformance day row (the pipeline's rollup writes it)."""
    camera_ids = sorted({c for c in camera_ids if c})
    if not camera_ids:
        return {}
    rows = (await db.execute(
        select(VisionRulePerformance.cameraId, VisionRulePerformance.ruleCode,
               VisionRulePerformance.rolling30Precision, VisionRulePerformance.rolling30Reviewed)
        .where(VisionRulePerformance.cameraId.in_(camera_ids))
        .distinct(VisionRulePerformance.cameraId, VisionRulePerformance.ruleCode)
        .order_by(VisionRulePerformance.cameraId, VisionRulePerformance.ruleCode,
                  VisionRulePerformance.day.desc(), VisionRulePerformance.computedAt.desc())
    )).all()
    return {(c, r): (p, int(n) if n is not None else None) for c, r, p, n in rows}


# ── capabilities ─────────────────────────────────────────────────────────────
@router.get("/capabilities")
async def get_capabilities(plantId: str | None = Query(None), user: User = Depends(get_current_user),
                           db: AsyncSession = Depends(get_db)) -> dict[str, bool]:
    return await access.capabilities(db, user.id, plantId)


# ── settings ─────────────────────────────────────────────────────────────────
@router.get("/settings")
async def get_settings_(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    await access.require(db, user.id, access.READ)
    return settings_out(await vsettings.load(db))


@router.patch("/settings")
async def patch_settings(body: SettingsPatch, user: User = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    changes = body.model_dump(exclude_unset=True, exclude={"changeReason"})
    reason = (body.changeReason or "").strip() or None
    privacy = {k: v for k, v in changes.items() if k in PRIVACY_FIELDS}
    general = {k: v for k, v in changes.items() if k not in PRIVACY_FIELDS}
    if general or not changes:
        await _require_all_plants(db, user.id, access.CONFIGURE)
    if privacy:
        await _require_all_plants(db, user.id, access.PRIVACY_ADMIN)
    for k, v in changes.items():
        if v is None and k != "privacyNoticeText":
            raise _422(f"{k} cannot be null")
    if "timezone" in changes and not fleet.timezone_known(changes["timezone"]):
        raise _422(f"Unknown timezone {changes['timezone']!r} (use an IANA name such as Asia/Kolkata)")
    row = await db.get(VisionSettings, TENANT_DEFAULT)
    if row is None:
        row = await vsettings.load(db)
        db.add(row)
    for group, action in ((general, "UPDATE"), (privacy, "PRIVACY_UPDATE")):
        before = {k: getattr(row, k) for k in group if getattr(row, k) != group[k]}
        after = {k: group[k] for k in before}
        for k, v in group.items():
            setattr(row, k, v)
        if after:
            # the reason lands in AuditLog.reason (record_event's `reason`) and,
            # for privacy changes such as personAttributionEnabled, in `after` too
            await _audit(db, entity_type="VisionSettings", entity_id=TENANT_DEFAULT, action=action,
                         before=before, after={**after, "changeReason": reason} if action == "PRIVACY_UPDATE" else after,
                         reason=reason)
    row.updatedById = user.id
    row.updatedAt = _now()
    await db.commit()
    return settings_out(row)


@router.get("/plant-settings")
async def list_plant_settings(plantId: str | None = Query(None), enabledOnly: bool = Query(False),
                              user: User = Depends(get_current_user),
                              db: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
    sc = await _list_scope(db, user.id, plantId)
    stmt = select(Plant, VisionPlantSettings).outerjoin(VisionPlantSettings, VisionPlantSettings.plantId == Plant.id)
    if not sc.all_plants:
        stmt = stmt.where(Plant.id.in_(sc.plant_ids or ["-"]))
    if plantId:
        stmt = stmt.where(Plant.id == plantId)
    if enabledOnly:
        stmt = stmt.where(VisionPlantSettings.enabled.is_(True))
    base = await vsettings.load(db)
    rows = (await db.execute(stmt.order_by(Plant.name))).all()
    return [plant_settings_out(p, r, base) for p, r in rows]


@router.put("/plant-settings/{plant_id}")
async def put_plant_settings(plant_id: str, body: PlantSettingsIn, user: User = Depends(get_current_user),
                             db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    await access.require(db, user.id, access.CONFIGURE, plant_id)
    changes = body.model_dump(exclude_unset=True)
    privacy = {k: v for k, v in changes.items() if k in PLANT_PRIVACY_FIELDS}
    if privacy:
        await access.require(db, user.id, access.PRIVACY_ADMIN, plant_id)
    plant = await _get_or_404(db, Plant, plant_id, "Plant")
    if "enabled" in changes and changes["enabled"] is None:
        raise _422("enabled cannot be null")
    if changes.get("serviceUserId"):
        svc_user = await db.get(User, changes["serviceUserId"])
        if svc_user is None:
            raise _422("serviceUserId is not a user")
        if not (await can(db, svc_user.id, "OBSERVATION.CREATE", PermissionContext(plant_id=plant_id))).allowed:
            raise _422("The Vision service user must hold OBSERVATION.CREATE at this plant")
    if changes.get("escalationRoles"):
        codes = [c.strip().upper() for c in changes["escalationRoles"] if c and c.strip()]
        found = set((await db.execute(select(Role.code).where(Role.code.in_(codes)))).scalars().all())
        unknown = [c for c in codes if c not in found]
        if unknown:
            raise _422(f"Unknown role code(s): {', '.join(unknown)}")
        changes["escalationRoles"] = codes
    row = await vsettings.plant_row(db, plant_id)
    if row is None:
        row = VisionPlantSettings(id=gen_id(), tenantId=TENANT_DEFAULT, plantId=plant_id, enabled=False)
        db.add(row)
    general = {k: v for k, v in changes.items() if k not in PLANT_PRIVACY_FIELDS}
    for group, action in ((general, "UPDATE"), (privacy, "PRIVACY_UPDATE")):
        before = {k: getattr(row, k) for k in group if getattr(row, k) != group[k]}
        after = {k: group[k] for k in before}
        for k, v in group.items():
            setattr(row, k, v)
        if after:
            await _audit(db, entity_type="VisionPlantSettings", entity_id=row.id, action=action,
                         entity_code=plant.code, plant_id=plant_id, before=before, after=after)
    row.updatedById = user.id
    row.updatedAt = _now()
    await db.flush()
    await db.commit()
    return plant_settings_out(plant, row, await vsettings.load(db))


# ── gateways ─────────────────────────────────────────────────────────────────
def public_api_base(request: Request) -> str:
    """Where the edge agent reaches the backend. VISION_PUBLIC_API_BASE when set
    (the Edge Agent must call the backend directly, not the Next proxy);
    otherwise the origin this request arrived on."""
    env = (os.environ.get("VISION_PUBLIC_API_BASE") or "").strip().rstrip("/")
    if env:
        return env
    return str(request.base_url).rstrip("/")


def docker_command(api_base: str, code: str) -> str:
    """The two commands an installer runs on the gateway box, matching the edge
    image (edge-agent/docker/Dockerfile.*: ENTRYPOINT = the edge-agent CLI, data
    volume /data). Step 1 swaps the single-use code for the device token, which
    stays in the volume; step 2 runs the agent with the site licence mounted.
    docker-compose.edge.yml is the hardened alternative (read-only rootfs)."""
    image = (os.environ.get("VISION_EDGE_IMAGE") or "").strip() or DEFAULT_EDGE_IMAGE
    return (
        f"docker run --rm -v safeops-edge:/data {image} enrol --api {api_base} --code {code}\n"
        "docker run -d --name safeops-vision-edge --restart unless-stopped --init -v safeops-edge:/data "
        "-v /opt/safeops/licence.lic:/data/license/licence.lic:ro "
        f"-e EDGE_AGENT_LICENSE_FILE=/data/license/licence.lic {image}"
    )


async def _gateway_counts(db: AsyncSession, ids: list[str]) -> tuple[dict[str, tuple[int, int]], dict[str, int]]:
    if not ids:
        return {}, {}
    counts = {gid: (int(t or 0), int(o or 0)) for gid, t, o in (await db.execute(
        select(VisionCamera.gatewayId, func.count(VisionCamera.id),
               func.sum(case((VisionCamera.status == "ONLINE", 1), else_=0)))
        .where(VisionCamera.gatewayId.in_(ids)).where(VisionCamera.active.is_(True))
        .group_by(VisionCamera.gatewayId)
    )).all()}
    versions = {gid: int(v or 0) for gid, v in (await db.execute(
        select(VisionConfigVersion.gatewayId, func.max(VisionConfigVersion.version))
        .where(VisionConfigVersion.gatewayId.in_(ids)).group_by(VisionConfigVersion.gatewayId)
    )).all()}
    return counts, versions


@router.get("/gateways")
async def list_gateways(plantId: str | None = Query(None), status_: str | None = Query(None, alias="status"),
                        user: User = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
    sc = await _list_scope(db, user.id, plantId)
    stmt = sc.apply(select(VisionGateway), VisionGateway)
    if plantId:
        stmt = stmt.where(VisionGateway.plantId == plantId)
    if status_:
        if status_ not in GATEWAY_STATUSES:
            raise _422(f"status must be one of {', '.join(GATEWAY_STATUSES)}")
        stmt = stmt.where(VisionGateway.status == status_)
    gws = (await db.execute(stmt.order_by(VisionGateway.name))).scalars().all()
    counts, versions = await _gateway_counts(db, [g.id for g in gws])
    plants = await _plant_names(db, [g.plantId for g in gws])
    return [gateway_out(g, cameras_total=counts.get(g.id, (0, 0))[0], cameras_online=counts.get(g.id, (0, 0))[1],
                        latest_version=versions.get(g.id, 0), plant_name=plants.get(g.plantId)) for g in gws]


@router.get("/gateways/{gateway_id}")
async def get_gateway(gateway_id: str, user: User = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    gw = await _get_or_404(db, VisionGateway, gateway_id, "Gateway")
    await access.require(db, user.id, access.READ, gw.plantId)
    counts, versions = await _gateway_counts(db, [gw.id])
    plant = await db.get(Plant, gw.plantId)
    out = gateway_out(gw, cameras_total=counts.get(gw.id, (0, 0))[0], cameras_online=counts.get(gw.id, (0, 0))[1],
                      latest_version=versions.get(gw.id, 0), plant_name=plant.name if plant else None)
    hbs = (await db.execute(
        select(VisionGatewayHeartbeat).where(VisionGatewayHeartbeat.gatewayId == gw.id)
        .order_by(VisionGatewayHeartbeat.at.desc()).limit(100)
    )).scalars().all()
    cams = (await db.execute(
        select(VisionCamera).where(VisionCamera.gatewayId == gw.id).order_by(VisionCamera.name)
    )).scalars().all()
    vers = (await db.execute(
        select(VisionConfigVersion).where(VisionConfigVersion.gatewayId == gw.id)
        .order_by(VisionConfigVersion.version.desc()).limit(20)
    )).scalars().all()
    out.update({
        "hardware": gw.hardwareJson, "health": gw.healthJson,
        "heartbeats": [{"at": _iso(h.at), "status": h.status, "queueDepth": h.queueDepth,
                        "configVersion": h.configVersion, "camerasOnline": h.camerasOnline,
                        "camerasTotal": h.camerasTotal, "system": h.systemJson} for h in hbs],
        "cameras": await _cameras_out(db, [(c, None, gw.name) for c in cams]),
        "versions": [version_out(v) for v in vers],
    })
    return out


@router.post("/gateways", status_code=201)
async def create_gateway(body: GatewayCreate, request: Request, user: User = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    await access.require(db, user.id, access.GATEWAY_ADMIN, body.plantId)
    plant = await _get_or_404(db, Plant, body.plantId, "Plant")
    gw = VisionGateway(id=gen_id(), tenantId=TENANT_DEFAULT, plantId=plant.id, name=body.name,
                       status="PENDING_ENROLMENT", rotationRequested=False, createdById=user.id)
    code, expires = device_auth.issue_enrolment_code(gw)
    db.add(gw)
    await db.flush()
    await _audit(db, entity_type="VisionGateway", entity_id=gw.id, action="CREATE", entity_code=gw.name,
                 plant_id=gw.plantId, after={"name": gw.name, "enrolmentExpiresAt": _iso(expires)})
    await db.commit()
    return {"gateway": gateway_out(gw, cameras_total=0, cameras_online=0, latest_version=0, plant_name=plant.name),
            "enrolmentCode": code, "expiresAt": _iso(expires),
            "dockerCommand": docker_command(public_api_base(request), code)}


@router.post("/gateways/{gateway_id}/enrolment-code")
async def reissue_enrolment_code(gateway_id: str, request: Request, user: User = Depends(get_current_user),
                                 db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    gw = await _get_or_404(db, VisionGateway, gateway_id, "Gateway")
    await access.require(db, user.id, access.GATEWAY_ADMIN, gw.plantId)
    was = gw.status
    code, expires = device_auth.issue_enrolment_code(gw)
    await _audit(db, entity_type="VisionGateway", entity_id=gw.id, action="REISSUE_ENROLMENT_CODE",
                 entity_code=gw.name, plant_id=gw.plantId, before={"status": was},
                 after={"status": gw.status, "enrolmentExpiresAt": _iso(expires)})
    await db.commit()
    return {"gatewayId": gw.id, "gateway": gateway_out(gw), "enrolmentCode": code, "expiresAt": _iso(expires),
            "dockerCommand": docker_command(public_api_base(request), code)}


@router.post("/gateways/{gateway_id}/revoke")
async def revoke_gateway(gateway_id: str, user: User = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    gw = await _get_or_404(db, VisionGateway, gateway_id, "Gateway")
    await access.require(db, user.id, access.GATEWAY_ADMIN, gw.plantId)
    if gw.status == "REVOKED" and not gw.tokenHash and not gw.enrolmentCodeHash:
        return gateway_out(gw)
    now = _now()
    before = {"status": gw.status, "tokenPrefix": gw.tokenPrefix}
    device_auth.revoke(gw, now)
    await db.execute(
        update(VisionGatewayCommand).where(VisionGatewayCommand.gatewayId == gw.id)
        .where(VisionGatewayCommand.status.in_(("PENDING", "DELIVERED")))
        .values(status="EXPIRED", completedAt=now).execution_options(synchronize_session=False)
    )
    cams = (await db.execute(
        select(VisionCamera).where(VisionCamera.gatewayId == gw.id).where(VisionCamera.status == "ONLINE")
    )).scalars().all()
    for cam in cams:
        cam.status = "OFFLINE"
        db.add(VisionCameraStatusLog(id=gen_id(), cameraId=cam.id, status="OFFLINE", note="gateway revoked", at=now))
    await _audit(db, entity_type="VisionGateway", entity_id=gw.id, action="REVOKE", entity_code=gw.name,
                 plant_id=gw.plantId, before=before, after={"status": "REVOKED"})
    await db.commit()
    return gateway_out(gw)


@router.post("/gateways/{gateway_id}/rotate-token")
async def request_rotation(gateway_id: str, user: User = Depends(get_current_user),
                           db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    gw = await _get_or_404(db, VisionGateway, gateway_id, "Gateway")
    await access.require(db, user.id, access.GATEWAY_ADMIN, gw.plantId)
    if gw.status == "REVOKED":
        raise HTTPException(status.HTTP_409_CONFLICT, "Gateway is revoked; issue a new enrolment code instead")
    if not gw.tokenHash:
        raise HTTPException(status.HTTP_409_CONFLICT, "Gateway has not enrolled yet; there is no token to rotate")
    gw.rotationRequested = True
    await _audit(db, entity_type="VisionGateway", entity_id=gw.id, action="REQUEST_TOKEN_ROTATION",
                 entity_code=gw.name, plant_id=gw.plantId, after={"rotationRequested": True})
    await db.commit()
    return gateway_out(gw)


# ── cameras ──────────────────────────────────────────────────────────────────
async def _check_area(db: AsyncSession, area_id: str, plant_id: str) -> Area:
    area = await db.get(Area, area_id)
    if area is None or area.plantId != plant_id:
        raise _422("The area must belong to the gateway's plant")
    return area


async def _check_equipment(db: AsyncSession, ids: list[str], plant_id: str) -> list[str]:
    ids = sorted({i for i in ids if i})
    if not ids:
        return []
    found = set((await db.execute(
        select(Equipment.id).where(Equipment.id.in_(ids)).where(Equipment.plantId == plant_id)
    )).scalars().all())
    missing = [i for i in ids if i not in found]
    if missing:
        raise _422(f"Equipment not found at this plant: {', '.join(missing)}")
    return ids


def _calibration(c: Any) -> dict[str, Any] | None:
    if c is None:
        return None
    try:
        return geometry.validate_calibration(c.model_dump() if hasattr(c, "model_dump") else c)
    except geometry.CalibrationError as e:
        raise _422(str(e)) from None


@router.get("/cameras")
async def list_cameras(plantId: str | None = Query(None), areaId: str | None = Query(None),
                       gatewayId: str | None = Query(None), includeInactive: bool = Query(False),
                       user: User = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
    sc = await _list_scope(db, user.id, plantId)
    stmt = sc.apply(
        select(VisionCamera, Area.name, VisionGateway.name)
        .outerjoin(Area, Area.id == VisionCamera.areaId)
        .outerjoin(VisionGateway, VisionGateway.id == VisionCamera.gatewayId),
        VisionCamera,
    )
    if plantId:
        stmt = stmt.where(VisionCamera.plantId == plantId)
    if areaId:
        stmt = stmt.where(VisionCamera.areaId == areaId)
    if gatewayId:
        stmt = stmt.where(VisionCamera.gatewayId == gatewayId)
    if not includeInactive:
        stmt = stmt.where(VisionCamera.active.is_(True))
    rows = (await db.execute(stmt.order_by(VisionCamera.name))).all()
    return await _cameras_out(db, [(c, an, gn) for c, an, gn in rows])


async def _cameras_out(db: AsyncSession, rows: list[tuple[VisionCamera, str | None, str | None]]) -> list[dict[str, Any]]:
    """camera_out for a list, with active-zone and binding counts (two grouped queries)."""
    zones, binds = await _camera_counts(db, [c.id for c, _a, _g in rows])
    return [camera_out(c, area_name=an, gateway_name=gn, zone_count=zones.get(c.id, 0),
                       binding_count=binds.get(c.id, 0)) for c, an, gn in rows]


async def _snapshot(db: AsyncSession, request: Request, user: User, cam: VisionCamera) -> dict[str, Any] | None:
    """The blurred reference frame, signed and logged (VIEW) — only for users
    who may view Vision imagery at this plant."""
    if not cam.snapshotStoragePath:
        return None
    out: dict[str, Any] = {"at": _iso(cam.snapshotAt), "width": cam.snapshotWidth, "height": cam.snapshotHeight,
                           "evidenceId": None, "url": None, "expiresAt": None}
    ev = (await db.execute(
        select(VisionEvidence).where(VisionEvidence.storagePath == cam.snapshotStoragePath).limit(1)
    )).scalar_one_or_none()
    if ev is None:
        return out
    out["evidenceId"] = ev.id
    if ev.deletedAt is not None or not await access.allowed(db, user.id, access.CLIP_VIEW, cam.plantId):
        return out
    try:
        url, exp = await evidence_svc.issue_url(db, user_id=user.id, evidence=ev, action="VIEW", ip=_ip(request),
                                                user_agent=request.headers.get("user-agent"))
        out["url"], out["expiresAt"] = url, _iso(exp)
    except RuntimeError:
        pass  # storage not configured / signing failed: the detail still renders
    return out


@router.get("/cameras/{camera_id}")
async def get_camera(camera_id: str, request: Request, user: User = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    cam = await _get_or_404(db, VisionCamera, camera_id, "Camera")
    await access.require(db, user.id, access.READ, cam.plantId)
    area = await db.get(Area, cam.areaId)
    gw = await db.get(VisionGateway, cam.gatewayId)
    zones = (await db.execute(select(VisionZone).where(VisionZone.cameraId == cam.id)
                              .order_by(VisionZone.name))).scalars().all()
    bindings = (await db.execute(select(VisionRuleBinding).where(VisionRuleBinding.cameraId == cam.id)
                                 .order_by(VisionRuleBinding.ruleCode))).scalars().all()
    log = (await db.execute(select(VisionCameraStatusLog).where(VisionCameraStatusLog.cameraId == cam.id)
                            .order_by(VisionCameraStatusLog.at.desc()).limit(50))).scalars().all()
    cands = (await db.execute(select(VisionCandidate).where(VisionCandidate.cameraId == cam.id)
                              .order_by(VisionCandidate.firstSeenAt.desc()).limit(10))).scalars().all()
    perf = await _latest_performance(db, [cam.id])
    out = camera_out(cam, area_name=area.name if area else None, gateway_name=gw.name if gw else None,
                     zone_count=sum(1 for z in zones if z.active), binding_count=len(bindings))
    out.update({
        "gatewayStatus": gw.status if gw else None,
        "zones": [zone_out(z) for z in zones],
        "bindings": [binding_out(b, perf.get((b.cameraId, b.ruleCode))) for b in bindings],
        "statusLog": [{"status": s.status, "achievedFps": s.achievedFps, "note": s.note, "at": _iso(s.at)} for s in log],
        "recentCandidates": [{"id": c.id, "number": c.number, "ruleCode": c.ruleCode, "status": c.status,
                              "severity": c.severity, "firstSeenAt": _iso(c.firstSeenAt),
                              "eventCount": c.eventCount} for c in cands],
        "snapshot": await _snapshot(db, request, user, cam),
    })
    await db.commit()  # the snapshot VIEW access-log row
    return out


@router.post("/cameras", status_code=201)
async def create_camera(body: CameraCreate, user: User = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    gw = await _get_or_404(db, VisionGateway, body.gatewayId, "Gateway")
    await access.require(db, user.id, access.CONFIGURE, gw.plantId)
    if gw.status == "REVOKED":
        raise HTTPException(status.HTTP_409_CONFLICT, "Gateway is revoked; cameras cannot be added to it")
    area = await _check_area(db, body.areaId, gw.plantId)
    equipment = await _check_equipment(db, body.equipmentIds, gw.plantId)
    cam = VisionCamera(
        id=gen_id(), tenantId=TENANT_DEFAULT, plantId=gw.plantId, gatewayId=gw.id, areaId=area.id,
        name=body.name.strip(), vendor=body.vendor, model=body.model, streamUriRef=body.streamUriRef,
        sampleFps=body.sampleFps, status="PENDING", fieldOfViewNote=body.fieldOfViewNote,
        equipmentIds=equipment, calibrationJson=_calibration(body.calibration),
        nativeEventsJson=body.nativeEvents, fullBodyBlur=body.fullBodyBlur, active=True, createdById=user.id,
    )
    db.add(cam)
    await db.flush()
    await db.commit()
    return camera_out(cam, area_name=area.name, gateway_name=gw.name)


@router.patch("/cameras/{camera_id}")
async def patch_camera(camera_id: str, body: CameraPatch, user: User = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    cam = await _get_or_404(db, VisionCamera, camera_id, "Camera")
    await access.require(db, user.id, access.CONFIGURE, cam.plantId)
    ch = body.model_dump(exclude_unset=True)
    for k in ("gatewayId", "areaId", "name", "streamUriRef", "sampleFps", "equipmentIds", "active"):
        if k in ch and ch[k] is None:
            raise _422(f"{k} cannot be null")
    if "gatewayId" in ch and ch["gatewayId"] != cam.gatewayId:
        gw = await db.get(VisionGateway, ch["gatewayId"])
        if gw is None or gw.plantId != cam.plantId:
            raise _422("A camera can only move to another gateway of the same plant")
        if gw.status == "REVOKED":
            raise HTTPException(status.HTTP_409_CONFLICT, "Target gateway is revoked")
        cam.gatewayId = gw.id
    if "areaId" in ch:
        cam.areaId = (await _check_area(db, ch["areaId"], cam.plantId)).id
    if "equipmentIds" in ch:
        cam.equipmentIds = await _check_equipment(db, ch["equipmentIds"], cam.plantId)
    if "calibration" in ch:
        cam.calibrationJson = _calibration(body.calibration)
    if ch.get("fullBodyBlur") is not None:
        cam.fullBodyBlur = bool(ch["fullBodyBlur"])
    for k in ("name", "vendor", "model", "streamUriRef", "sampleFps", "fieldOfViewNote"):
        if k in ch:
            setattr(cam, k, ch[k].strip() if isinstance(ch[k], str) and k == "name" else ch[k])
    if "nativeEvents" in ch:
        cam.nativeEventsJson = ch["nativeEvents"]
    if "active" in ch and ch["active"] != cam.active:
        cam.active = ch["active"]
        new_status = "PENDING" if cam.active else "DISABLED"
        db.add(VisionCameraStatusLog(id=gen_id(), cameraId=cam.id, status=new_status,
                                     note="re-activated" if cam.active else "deactivated", at=_now()))
        cam.status = new_status
    cam.updatedAt = _now()
    await db.flush()
    await db.commit()
    return camera_out(cam)


@router.delete("/cameras/{camera_id}")
async def delete_camera(camera_id: str, user: User = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    cam = await _get_or_404(db, VisionCamera, camera_id, "Camera")
    await access.require(db, user.id, access.CONFIGURE, cam.plantId)
    if cam.active:
        cam.active = False
        cam.status = "DISABLED"
        db.add(VisionCameraStatusLog(id=gen_id(), cameraId=cam.id, status="DISABLED", note="deactivated", at=_now()))
        cam.updatedAt = _now()
    await db.commit()
    return camera_out(cam)


@router.post("/cameras/{camera_id}/snapshot-request", status_code=202)
async def snapshot_request(camera_id: str, user: User = Depends(get_current_user),
                           db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    cam = await _get_or_404(db, VisionCamera, camera_id, "Camera")
    await access.require(db, user.id, access.CONFIGURE, cam.plantId)
    if not cam.active:
        raise HTTPException(status.HTTP_409_CONFLICT, "Camera is inactive")
    gw = await db.get(VisionGateway, cam.gatewayId)
    if gw is None or gw.status == "REVOKED":
        raise HTTPException(status.HTTP_409_CONFLICT, "The camera's gateway is revoked")
    cmd = await fleet.enqueue_command(db, gateway_id=gw.id, camera_id=cam.id, kind="SNAPSHOT",
                                      payload={"maxEdge": 1280}, requested_by=user.id, ttl_sec=SNAPSHOT_TTL_SEC)
    await db.commit()
    return {"commandId": cmd.id, "expiresAt": _iso(cmd.expiresAt), "gatewayStatus": gw.status}


@router.get("/cameras/{camera_id}/status-log")
async def camera_status_log(camera_id: str, limit: int = Query(200, ge=1, le=1000),
                            user: User = Depends(get_current_user),
                            db: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
    cam = await _get_or_404(db, VisionCamera, camera_id, "Camera")
    await access.require(db, user.id, access.READ, cam.plantId)
    rows = (await db.execute(select(VisionCameraStatusLog).where(VisionCameraStatusLog.cameraId == cam.id)
                             .order_by(VisionCameraStatusLog.at.desc()).limit(limit))).scalars().all()
    return [{"status": s.status, "achievedFps": s.achievedFps, "note": s.note, "at": _iso(s.at)} for s in rows]


# ── zones ────────────────────────────────────────────────────────────────────
def _polygon(raw: Any) -> list[list[float]]:
    try:
        return geometry.validate_polygon(raw)
    except geometry.PolygonError as e:
        raise _422(str(e)) from None


async def _check_zone_equipment(db: AsyncSession, zone_type: str, equipment_id: str | None, plant_id: str,
                                active: bool = True) -> str | None:
    if zone_type == "MACHINE_GUARD" and not equipment_id and active:
        raise _422("A MACHINE_GUARD zone must be linked to the guarded equipment (equipmentId)")
    if equipment_id:
        await _check_equipment(db, [equipment_id], plant_id)
    return equipment_id or None


@router.get("/cameras/{camera_id}/zones")
async def list_zones(camera_id: str, includeInactive: bool = Query(False), user: User = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
    cam = await _get_or_404(db, VisionCamera, camera_id, "Camera")
    await access.require(db, user.id, access.READ, cam.plantId)
    stmt = select(VisionZone).where(VisionZone.cameraId == cam.id)
    if not includeInactive:
        stmt = stmt.where(VisionZone.active.is_(True))
    return [zone_out(z) for z in (await db.execute(stmt.order_by(VisionZone.name))).scalars().all()]


@router.post("/zones", status_code=201)
async def create_zone(body: ZoneCreate, user: User = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    cam = await _get_or_404(db, VisionCamera, body.cameraId, "Camera")
    await access.require(db, user.id, access.CONFIGURE, cam.plantId)
    polygon = _polygon(body.polygon)
    equipment = await _check_zone_equipment(db, body.zoneType, body.equipmentId, cam.plantId)
    z = VisionZone(id=gen_id(), tenantId=TENANT_DEFAULT, plantId=cam.plantId, cameraId=cam.id,
                   name=body.name.strip(), zoneType=body.zoneType, polygon=polygon,
                   subLocation=(body.subLocation or "").strip() or None, equipmentId=equipment,
                   fullBodyBlur=body.fullBodyBlur, active=True, createdById=user.id)
    db.add(z)
    await db.flush()
    await db.commit()
    return zone_out(z)


@router.patch("/zones/{zone_id}")
async def patch_zone(zone_id: str, body: ZonePatch, user: User = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    z = await _get_or_404(db, VisionZone, zone_id, "Zone")
    await access.require(db, user.id, access.CONFIGURE, z.plantId)
    ch = body.model_dump(exclude_unset=True)
    for k in ("name", "zoneType", "polygon", "active"):
        if k in ch and ch[k] is None:
            raise _422(f"{k} cannot be null")
    new_type = ch.get("zoneType", z.zoneType)
    if new_type != z.zoneType:
        bound = (await db.execute(
            select(VisionRuleBinding.ruleCode, VisionRuleDef.zoneTypes)
            .join(VisionRuleDef, VisionRuleDef.code == VisionRuleBinding.ruleCode)
            .where(VisionRuleBinding.zoneId == z.id)
        )).all()
        clash = sorted({code for code, types in bound if types and new_type not in types})
        if clash:
            raise HTTPException(status.HTTP_409_CONFLICT,
                                f"Rules bound to this zone don't apply to {new_type}: {', '.join(clash)}. "
                                "Remove those bindings first.")
    if "polygon" in ch:
        z.polygon = _polygon(ch["polygon"])
    active = ch.get("active", z.active)
    equipment = ch["equipmentId"] if "equipmentId" in ch else z.equipmentId
    z.equipmentId = await _check_zone_equipment(db, new_type, equipment, z.plantId, active=active)
    z.zoneType = new_type
    z.active = active
    if "name" in ch:
        z.name = ch["name"].strip()
    if "subLocation" in ch:
        z.subLocation = (ch["subLocation"] or "").strip() or None
    if ch.get("fullBodyBlur") is not None:
        z.fullBodyBlur = bool(ch["fullBodyBlur"])
    z.updatedAt = _now()
    await db.flush()
    await db.commit()
    return zone_out(z)


@router.delete("/zones/{zone_id}")
async def delete_zone(zone_id: str, user: User = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    z = await _get_or_404(db, VisionZone, zone_id, "Zone")
    await access.require(db, user.id, access.CONFIGURE, z.plantId)
    z.active = False  # bindings on an inactive zone drop out of the next published config
    z.updatedAt = _now()
    await db.commit()
    return zone_out(z)


# ── rules catalogue ──────────────────────────────────────────────────────────
@router.get("/rules/catalogue")
async def rules_catalogue(gatewayId: str | None = Query(None), user: User = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
    models: list | None = None
    has_gateway = False
    if gatewayId:
        gw = await _get_or_404(db, VisionGateway, gatewayId, "Gateway")
        await access.require(db, user.id, access.READ, gw.plantId)
        models, has_gateway = gw.installedModels, True
    else:
        await access.require(db, user.id, access.READ)
    rules = (await db.execute(select(VisionRuleDef).order_by(VisionRuleDef.sortOrder, VisionRuleDef.code))).scalars().all()
    out = []
    for r in rules:
        d = rule_out(r)
        if has_gateway:
            ok, reason, missing = fleet.rule_availability(scope=r.scope, required_classes=list(r.requiredModelClasses or []),
                                                          installed_models=models)
            d.update({"available": ok, "unavailableReason": reason, "missingClasses": missing})
        else:
            d.update({"available": None, "unavailableReason": None, "missingClasses": []})
        out.append(d)
    return out


# ── bindings ─────────────────────────────────────────────────────────────────
@router.get("/bindings")
async def list_bindings(cameraId: str | None = Query(None), plantId: str | None = Query(None),
                        user: User = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
    if cameraId:
        cam = await _get_or_404(db, VisionCamera, cameraId, "Camera")
        await access.require(db, user.id, access.READ, cam.plantId)
        stmt = select(VisionRuleBinding).where(VisionRuleBinding.cameraId == cam.id)
    else:
        sc = await _list_scope(db, user.id, plantId)
        stmt = sc.apply(select(VisionRuleBinding), VisionRuleBinding)
        if plantId:
            stmt = stmt.where(VisionRuleBinding.plantId == plantId)
    rows = (await db.execute(stmt.order_by(VisionRuleBinding.cameraId, VisionRuleBinding.ruleCode))).scalars().all()
    perf = await _latest_performance(db, [b.cameraId for b in rows])
    return [binding_out(b, perf.get((b.cameraId, b.ruleCode))) for b in rows]


def _apply_binding_fields(b: VisionRuleBinding, ch: dict[str, Any]) -> None:
    direct = ("minConfidence", "dwellSec", "cooldownSec", "minTrackFrames", "mergeWindowSec", "severityOverride")
    for k in direct:
        if k in ch:
            setattr(b, k, ch[k])
    if "enabled" in ch:
        if ch["enabled"] is None:
            raise _422("enabled cannot be null")
        b.enabled = ch["enabled"]
    if "activeSchedule" in ch:
        b.activeScheduleJson = ch["activeSchedule"]  # None = always active
    if "requiredPpe" in ch:
        b.requiredPpe = ch["requiredPpe"]
    if "params" in ch:
        b.paramsJson = ch["params"]


@router.post("/bindings", status_code=201)
async def create_binding(body: BindingCreate, user: User = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    cam = await _get_or_404(db, VisionCamera, body.cameraId, "Camera")
    await access.require(db, user.id, access.CONFIGURE, cam.plantId)
    rule = await db.get(VisionRuleDef, body.ruleCode)
    if rule is None:
        raise _422(f"Unknown rule {body.ruleCode!r}")
    if rule.scope == "SERVER":
        raise _422(f"{rule.code} runs on the server (virtual safety walk); it is not bound to a camera")
    zone = None
    if body.zoneId:
        zone = await db.get(VisionZone, body.zoneId)
        if zone is None or zone.cameraId != cam.id or not zone.active:
            raise _422("zoneId must be an active zone of this camera")
        if rule.zoneTypes and zone.zoneType not in rule.zoneTypes:
            raise _422(f"{rule.code} applies to {', '.join(rule.zoneTypes)} zones, not {zone.zoneType}")
    elif rule.scope == "ZONE":
        raise _422(f"{rule.code} is a zone rule: choose a zone ({', '.join(rule.zoneTypes or [])})")
    dup = (await db.execute(
        select(VisionRuleBinding.id).where(VisionRuleBinding.cameraId == cam.id)
        .where(VisionRuleBinding.ruleCode == rule.code)
        .where(VisionRuleBinding.zoneId == body.zoneId if body.zoneId else VisionRuleBinding.zoneId.is_(None))
    )).scalar_one_or_none()
    if dup:
        raise HTTPException(status.HTTP_409_CONFLICT, "This rule is already bound to this camera/zone")
    b = VisionRuleBinding(id=gen_id(), tenantId=TENANT_DEFAULT, plantId=cam.plantId, cameraId=cam.id,
                          zoneId=zone.id if zone else None, ruleCode=rule.code, enabled=True,
                          autoPromoteEnabled=False, autoPromoteThreshold=0.90, autoPromoteMinReviews=50,
                          autoPromoteState="OFF", updatedById=user.id)
    ch = body.model_dump(exclude_unset=True, exclude={"cameraId", "zoneId", "ruleCode"})
    if "activeSchedule" in ch and body.activeSchedule is not None:
        ch["activeSchedule"] = body.activeSchedule.model_dump()
    _apply_binding_fields(b, ch)
    db.add(b)
    await db.flush()
    gw = await db.get(VisionGateway, cam.gatewayId)
    ok, reason, missing = fleet.rule_availability(scope=rule.scope, required_classes=list(rule.requiredModelClasses or []),
                                                  installed_models=gw.installedModels if gw else None)
    await _audit(db, entity_type="VisionRuleBinding", entity_id=b.id, action="CREATE",
                 entity_code=f"{rule.code}@{cam.name}", plant_id=cam.plantId, after=_binding_snapshot(b))
    await db.commit()
    out = binding_out(b)
    out.update({"available": ok, "unavailableReason": reason, "missingClasses": missing})
    return out


@router.patch("/bindings/{binding_id}")
async def patch_binding(binding_id: str, body: BindingPatch, user: User = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    b = await _get_or_404(db, VisionRuleBinding, binding_id, "Binding")
    await access.require(db, user.id, access.CONFIGURE, b.plantId)
    before = _binding_snapshot(b)
    ch = body.model_dump(exclude_unset=True)
    if "activeSchedule" in ch and body.activeSchedule is not None:
        ch["activeSchedule"] = body.activeSchedule.model_dump()
    _apply_binding_fields(b, ch)
    b.updatedById = user.id
    b.updatedAt = _now()
    after = _binding_snapshot(b)
    changed = {k for k in after if after[k] != before.get(k) and k not in ("updatedById",)}
    if changed:
        await _audit(db, entity_type="VisionRuleBinding", entity_id=b.id, action="UPDATE",
                     entity_code=b.ruleCode, plant_id=b.plantId,
                     before={k: before.get(k) for k in changed}, after={k: after[k] for k in changed})
    await db.flush()
    await db.commit()
    return binding_out(b)


@router.delete("/bindings/{binding_id}", status_code=204)
async def delete_binding(binding_id: str, user: User = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)) -> Response:
    b = await _get_or_404(db, VisionRuleBinding, binding_id, "Binding")
    await access.require(db, user.id, access.CONFIGURE, b.plantId)
    await _audit(db, entity_type="VisionRuleBinding", entity_id=b.id, action="DELETE", entity_code=b.ruleCode,
                 plant_id=b.plantId, before=_binding_snapshot(b))
    await db.delete(b)
    await db.commit()
    return Response(status_code=204)


# ── config ───────────────────────────────────────────────────────────────────
@router.post("/config/preview")
async def config_preview(body: ConfigPreviewIn, user: User = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    gw = await _get_or_404(db, VisionGateway, body.gatewayId, "Gateway")
    await access.require(db, user.id, access.CONFIGURE, gw.plantId)
    return await config_publish.preview(db, gw)


@router.post("/config/publish")
async def config_publish_(body: ConfigPublishIn, user: User = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    gw = await _get_or_404(db, VisionGateway, body.gatewayId, "Gateway")
    await access.require(db, user.id, access.CONFIGURE, gw.plantId)
    if body.confirm is not True:
        raise _422("Publishing changes what runs on the gateway: send confirm=true after reviewing the preview")
    if gw.status == "REVOKED":
        raise HTTPException(status.HTTP_409_CONFLICT, "Gateway is revoked")
    row, created, d = await config_publish.publish(db, gw, user_id=user.id)
    await db.commit()
    return {"created": created, "version": version_out(row), "diff": d}


@router.get("/config/versions")
async def config_versions(gatewayId: str = Query(...), limit: int = Query(50, ge=1, le=500),
                          user: User = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
    gw = await _get_or_404(db, VisionGateway, gatewayId, "Gateway")
    await access.require(db, user.id, access.READ, gw.plantId)
    rows = (await db.execute(select(VisionConfigVersion).where(VisionConfigVersion.gatewayId == gw.id)
                             .order_by(VisionConfigVersion.version.desc()).limit(limit))).scalars().all()
    return [version_out(v) for v in rows]


@router.get("/config/versions/{version_id}")
async def config_version(version_id: str, user: User = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    v = await _get_or_404(db, VisionConfigVersion, version_id, "Config version")
    gw = await _get_or_404(db, VisionGateway, v.gatewayId, "Gateway")
    await access.require(db, user.id, access.READ, gw.plantId)
    return version_out(v, include_payload=True)


# ── evidence + access log ────────────────────────────────────────────────────
@router.get("/evidence/{evidence_id}/url")
async def evidence_url(evidence_id: str, request: Request, action: str = Query("view"),
                       user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    ev = await _get_or_404(db, VisionEvidence, evidence_id, "Evidence")
    await evidence_svc.authorize(db, user.id, ev, action)
    try:
        url, exp = await evidence_svc.issue_url(db, user_id=user.id, evidence=ev, action=action.upper(),
                                                ip=_ip(request), user_agent=request.headers.get("user-agent"))
    except RuntimeError as e:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"Evidence storage unavailable: {e}") from None
    await db.commit()
    return {"url": url, "expiresAt": _iso(exp), "action": action.upper()}


@router.get("/access-log")
async def access_log(evidenceId: str | None = Query(None), userId: str | None = Query(None),
                     from_: datetime | None = Query(None, alias="from"), to: datetime | None = Query(None),
                     limit: int = Query(200, ge=1, le=1000), user: User = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    sc = await _list_scope(db, user.id, None, access.PRIVACY_ADMIN)
    stmt = sc.apply(select(VisionClipAccessLog, User.name, VisionEvidence.kind, VisionEvidence.cameraId,
                           VisionEvidence.candidateId, VisionCandidate.number)
                    .outerjoin(User, User.id == VisionClipAccessLog.userId)
                    .outerjoin(VisionEvidence, VisionEvidence.id == VisionClipAccessLog.evidenceId)
                    .outerjoin(VisionCandidate, VisionCandidate.id == VisionEvidence.candidateId),
                    VisionClipAccessLog)
    if evidenceId:
        stmt = stmt.where(VisionClipAccessLog.evidenceId == evidenceId)
    if userId:
        stmt = stmt.where(VisionClipAccessLog.userId == userId)
    if from_:
        stmt = stmt.where(VisionClipAccessLog.at >= (from_ if from_.tzinfo else from_.replace(tzinfo=timezone.utc)))
    if to:
        stmt = stmt.where(VisionClipAccessLog.at < (to if to.tzinfo else to.replace(tzinfo=timezone.utc)))
    rows = (await db.execute(stmt.order_by(VisionClipAccessLog.at.desc()).limit(limit))).all()
    return {"items": [{
        "id": r.id, "at": _iso(r.at), "userId": r.userId, "userName": name, "evidenceId": r.evidenceId,
        "evidenceKind": kind, "cameraId": cam_id, "candidateId": cand_id, "candidateNumber": cand_no,
        "plantId": r.plantId, "action": r.action, "ip": r.ip, "userAgent": r.userAgent,
    } for r, name, kind, cam_id, cand_id, cand_no in rows]}


__all__ = ["router", "docker_command", "public_api_base"]
