"""Gateway config: build the edge payload, hash it, diff it, version it.

The payload is exactly the shape in docs/vision/ARCHITECTURE.md §4
(`GET /api/vision/edge/config`). Determinism rules:
  • cameras sorted by id; zones by id; rules by (zoneId or "", ruleCode, bindingId);
  • JSON canonicalised with sorted keys and no whitespace (`canonical_json`);
  • the HASH covers the payload WITHOUT its `version` field, so publishing an
    unchanged configuration is a no-op (no new version) — a version number is
    only consumed when what the agent would run actually changes.

What reaches the agent:
  • active cameras only (an inactive camera is not streamed at all, so its
    zones and rules are omitted with it);
  • active zones of those cameras;
  • enabled bindings whose rule is edge-evaluated (scope ZONE or CAMERA — a
    SERVER rule such as PATROL_VLM never runs on the gateway) and whose zone,
    when set, is active;
  • per-binding thresholds fall back to the rule's defaults; params are the
    rule's defaultParams overlaid with the binding's paramsJson.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models._base import gen_id
from app.models.vision import (
    TENANT_DEFAULT,
    VisionCamera,
    VisionConfigVersion,
    VisionGateway,
    VisionRuleBinding,
    VisionRuleDef,
    VisionZone,
)
from app.services.vision import fleet
from app.services.vision import settings as vsettings

SCHEMA = 1
EDGE_SCOPES = ("ZONE", "CAMERA")
EVIDENCE_SETTINGS = {"preSec": 5, "postSec": 5, "maxClipSec": 20, "maxEpisodeSec": 60, "keyframeMaxEdge": 1280}
UPLINK_SETTINGS = {"batchMax": 200, "queueMaxMb": 2048}
PRIVACY_SETTINGS = {"faceBlur": True}  # face blur is never optional


# ── canonical form + hash ────────────────────────────────────────────────────
def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False, default=str)


def payload_hash(payload: dict[str, Any]) -> str:
    """SHA-256 over the canonical payload minus `version`."""
    body = {k: v for k, v in payload.items() if k != "version"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


# ── pure builder ─────────────────────────────────────────────────────────────
def _num(v: Any) -> Any:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else v


def _rule_entry(b: VisionRuleBinding, rule: VisionRuleDef) -> dict[str, Any]:
    params = dict(rule.defaultParams or {})
    params.update(b.paramsJson or {})
    return {
        "bindingId": b.id,
        "ruleCode": b.ruleCode,
        "zoneId": b.zoneId,
        "minConfidence": _num(b.minConfidence if b.minConfidence is not None else rule.defaultMinConfidence),
        "dwellSec": _num(b.dwellSec if b.dwellSec is not None else rule.defaultDwellSec),
        "cooldownSec": _num(b.cooldownSec if b.cooldownSec is not None else rule.defaultCooldownSec),
        "minTrackFrames": int(b.minTrackFrames if b.minTrackFrames is not None else rule.defaultMinTrackFrames),
        "activeSchedule": b.activeScheduleJson or None,
        "requiredClasses": list(rule.requiredModelClasses or []),
        "params": params,
    }


def build_payload(*, gateway: VisionGateway, version: int, timezone_name: str,
                  cameras: list[VisionCamera], zones: list[VisionZone],
                  bindings: list[VisionRuleBinding], rules: dict[str, VisionRuleDef]) -> dict[str, Any]:
    """Pure: rows → the §4 payload. Inputs may include inactive rows; the
    filters described in the module docstring are applied here."""
    live_cams = sorted((c for c in cameras if c.active and c.gatewayId == gateway.id), key=lambda c: c.id)
    cam_ids = {c.id for c in live_cams}
    live_zones = [z for z in zones if z.active and z.cameraId in cam_ids]
    zone_ids = {z.id for z in live_zones}
    by_cam_z: dict[str, list[VisionZone]] = {}
    for z in live_zones:
        by_cam_z.setdefault(z.cameraId, []).append(z)
    by_cam_b: dict[str, list[VisionRuleBinding]] = {}
    for b in bindings:
        rule = rules.get(b.ruleCode)
        if not b.enabled or b.cameraId not in cam_ids or rule is None or rule.scope not in EDGE_SCOPES:
            continue
        if b.zoneId is not None and b.zoneId not in zone_ids:
            continue
        by_cam_b.setdefault(b.cameraId, []).append(b)

    out_cams = []
    for c in live_cams:
        zs = sorted(by_cam_z.get(c.id, []), key=lambda z: z.id)
        bs = sorted(by_cam_b.get(c.id, []), key=lambda b: (b.zoneId or "", b.ruleCode, b.id))
        out_cams.append({
            "cameraId": c.id,
            "name": c.name,
            "streamRef": c.streamUriRef,
            "sampleFps": _num(c.sampleFps),
            "areaId": c.areaId,
            "calibration": c.calibrationJson or None,
            "fullBodyBlur": bool(getattr(c, "fullBodyBlur", False)),
            "zones": [{
                "zoneId": z.id, "name": z.name, "zoneType": z.zoneType,
                "polygon": [[_num(p[0]), _num(p[1])] for p in (z.polygon or [])],
                "fullBodyBlur": bool(getattr(z, "fullBodyBlur", False)),
            } for z in zs],
            "rules": [_rule_entry(b, rules[b.ruleCode]) for b in bs],
            "nativeEvents": c.nativeEventsJson or None,
        })
    return {
        "schema": SCHEMA,
        "gatewayId": gateway.id,
        "plantId": gateway.plantId,
        "version": int(version),
        "timezone": timezone_name,
        "settings": {
            "heartbeatSec": fleet.HEARTBEAT_SEC,
            "configPollSec": fleet.CONFIG_POLL_SEC,
            "evidence": dict(EVIDENCE_SETTINGS),
            "uplink": dict(UPLINK_SETTINGS),
            "privacy": dict(PRIVACY_SETTINGS),
        },
        "cameras": out_cams,
    }


# ── pure diff ────────────────────────────────────────────────────────────────
def _index(payload: dict[str, Any] | None) -> tuple[dict, dict, dict]:
    cams: dict[str, dict] = {}
    zones: dict[str, dict] = {}
    rules: dict[str, dict] = {}
    for c in (payload or {}).get("cameras") or []:
        cams[c["cameraId"]] = {k: v for k, v in c.items() if k not in ("zones", "rules")}
        for z in c.get("zones") or []:
            zones[z["zoneId"]] = {**z, "cameraId": c["cameraId"]}
        for r in c.get("rules") or []:
            rules[r["bindingId"]] = {**r, "cameraId": c["cameraId"]}
    return cams, zones, rules


def _label(kind: str, item: dict[str, Any]) -> str:
    if kind == "cameras":
        return item.get("name") or item.get("cameraId")
    if kind == "zones":
        return item.get("name") or item.get("zoneId")
    return item.get("ruleCode") or item.get("bindingId")


def _section(kind: str, old: dict[str, dict], new: dict[str, dict]) -> dict[str, list[dict[str, Any]]]:
    added = [{"id": k, "label": _label(kind, new[k]), "cameraId": new[k].get("cameraId")} for k in sorted(new.keys() - old.keys())]
    removed = [{"id": k, "label": _label(kind, old[k]), "cameraId": old[k].get("cameraId")} for k in sorted(old.keys() - new.keys())]
    changed = []
    for k in sorted(old.keys() & new.keys()):
        a, b = old[k], new[k]
        fields = sorted(f for f in (a.keys() | b.keys()) if canonical_json(a.get(f)) != canonical_json(b.get(f)))
        if fields:
            changed.append({"id": k, "label": _label(kind, b), "cameraId": b.get("cameraId"), "fields": fields})
    return {"added": added, "removed": removed, "changed": changed}


def diff(old: dict[str, Any] | None, new: dict[str, Any]) -> dict[str, Any]:
    """added / removed / changed per camera, zone and rule (rules are keyed by
    bindingId), plus top-level settings/timezone changes. `old=None` (first
    publish) reports everything as added."""
    oc, oz, orl = _index(old)
    nc, nz, nrl = _index(new)
    out = {
        "cameras": _section("cameras", oc, nc),
        "zones": _section("zones", oz, nz),
        "rules": _section("rules", orl, nrl),
        "settingsChanged": bool(old) and canonical_json(old.get("settings")) != canonical_json(new.get("settings")),
        "timezoneChanged": bool(old) and old.get("timezone") != new.get("timezone"),
    }
    out["hasChanges"] = (
        old is None
        or out["settingsChanged"] or out["timezoneChanged"]
        or any(out[s][k] for s in ("cameras", "zones", "rules") for k in ("added", "removed", "changed"))
    )
    return out


def diff_counts(d: dict[str, Any]) -> dict[str, int]:
    return {f"{s}.{k}": len(d[s][k]) for s in ("cameras", "zones", "rules") for k in ("added", "removed", "changed")}


# ── DB side ──────────────────────────────────────────────────────────────────
async def latest_version(db: AsyncSession, gateway_id: str) -> VisionConfigVersion | None:
    return (await db.execute(
        select(VisionConfigVersion).where(VisionConfigVersion.gatewayId == gateway_id)
        .order_by(VisionConfigVersion.version.desc()).limit(1)
    )).scalar_one_or_none()


async def load_inputs(db: AsyncSession, gateway: VisionGateway) -> dict[str, Any]:
    cams = list((await db.execute(
        select(VisionCamera).where(VisionCamera.gatewayId == gateway.id).where(VisionCamera.tenantId == TENANT_DEFAULT)
    )).scalars().all())
    cam_ids = [c.id for c in cams]
    zones = list((await db.execute(select(VisionZone).where(VisionZone.cameraId.in_(cam_ids))))
                 .scalars().all()) if cam_ids else []
    bindings = list((await db.execute(select(VisionRuleBinding).where(VisionRuleBinding.cameraId.in_(cam_ids))))
                    .scalars().all()) if cam_ids else []
    rules = {r.code: r for r in (await db.execute(select(VisionRuleDef))).scalars().all()}
    base = await vsettings.load(db)
    return {"cameras": cams, "zones": zones, "bindings": bindings, "rules": rules, "timezone_name": base.timezone}


async def preview(db: AsyncSession, gateway: VisionGateway) -> dict[str, Any]:
    """What a publish would do now, without writing anything."""
    latest = await latest_version(db, gateway.id)
    inputs = await load_inputs(db, gateway)
    next_v = (latest.version + 1) if latest else 1
    payload = build_payload(gateway=gateway, version=next_v, **inputs)
    h = payload_hash(payload)
    unchanged = latest is not None and latest.payloadHash == h
    if unchanged:
        payload["version"] = latest.version
    d = diff(latest.payloadJson if latest else None, payload)
    return {
        "gatewayId": gateway.id,
        "latestVersion": latest.version if latest else 0,
        "nextVersion": latest.version if unchanged else next_v,
        "unchanged": unchanged,
        "hash": h,
        "diff": d,
        "payload": payload,
    }


async def publish(db: AsyncSession, gateway: VisionGateway, *, user_id: str | None) -> tuple[VisionConfigVersion, bool, dict[str, Any]]:
    """Publish the current configuration. Returns (version row, created, diff).
    A new VisionConfigVersion is written only when the hash differs from the
    latest; every publish that creates a version is audited. The gateway row is
    locked first so two concurrent publishes serialise (UNIQUE(gatewayId,
    version) is the backstop). Flushes, does not commit."""
    from app.services.audit_log import record_event  # noqa: PLC0415

    await db.execute(select(VisionGateway.id).where(VisionGateway.id == gateway.id).with_for_update())
    latest = await latest_version(db, gateway.id)
    inputs = await load_inputs(db, gateway)
    next_v = (latest.version + 1) if latest else 1
    payload = build_payload(gateway=gateway, version=next_v, **inputs)
    h = payload_hash(payload)
    if latest is not None and latest.payloadHash == h:
        return latest, False, diff(latest.payloadJson, {**payload, "version": latest.version})
    d = diff(latest.payloadJson if latest else None, payload)
    row = VisionConfigVersion(
        id=gen_id(), tenantId=TENANT_DEFAULT, gatewayId=gateway.id, version=next_v,
        payloadJson=payload, payloadHash=h, diffJson=d, publishedById=user_id,
        publishedAt=datetime.now(timezone.utc),
    )
    db.add(row)
    await db.flush()
    await record_event(
        db, entity_type="VisionConfigVersion", entity_id=row.id, action="PUBLISH",
        entity_code=f"{gateway.name} v{next_v}", plant_id=gateway.plantId,
        before={"version": latest.version, "hash": latest.payloadHash} if latest else None,
        after={"gatewayId": gateway.id, "version": next_v, "hash": h, "changes": diff_counts(d)},
    )
    return row, True, d


async def edge_config(db: AsyncSession, gateway: VisionGateway, have: int | None) -> dict[str, Any]:
    """The `GET /edge/config?have=` answer. Before anything is published the
    agent gets version 0: the settings block and no cameras (so it streams
    nothing until an admin publishes)."""
    latest = await latest_version(db, gateway.id)
    if latest is None:
        if have == 0:
            return {"unchanged": True, "version": 0}
        base = await vsettings.load(db)
        payload = build_payload(gateway=gateway, version=0, timezone_name=base.timezone,
                                cameras=[], zones=[], bindings=[], rules={})
        return {"version": 0, "publishedAt": None, "payload": payload}
    if have is not None and have == latest.version:
        return {"unchanged": True, "version": latest.version}
    published = latest.publishedAt
    return {
        "version": latest.version,
        "publishedAt": published.isoformat() if isinstance(published, datetime) else None,
        "payload": latest.payloadJson,
    }


__all__ = [
    "SCHEMA", "canonical_json", "payload_hash", "build_payload", "diff", "diff_counts",
    "latest_version", "load_inputs", "preview", "publish", "edge_config",
]
