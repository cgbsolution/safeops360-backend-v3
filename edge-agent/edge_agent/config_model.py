"""Typed view of the gateway config payload (ARCHITECTURE.md section 4, `GET /edge/config`).

`parse_payload` validates everything the engine relies on and raises ConfigError on anything it
cannot run safely, so a bad publish never replaces a good cached config. Unknown rule codes are
skipped (forward compatible), not fatal.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from edge_agent.catalogue import RULES, ZONE_TYPES
from edge_agent.schedule import Schedule

log = logging.getLogger(__name__)


class ConfigError(ValueError):
    pass


@dataclass
class EvidenceSettings:
    pre_sec: float = 5.0
    post_sec: float = 5.0
    max_clip_sec: float = 20.0
    max_episode_sec: float = 60.0
    keyframe_max_edge: int = 1280


@dataclass
class UplinkSettings:
    batch_max: int = 200
    queue_max_mb: float = 2048.0


@dataclass
class PrivacySettings:
    face_blur: bool = True


@dataclass
class GatewaySettings:
    heartbeat_sec: float = 60.0
    config_poll_sec: float = 300.0
    evidence: EvidenceSettings = field(default_factory=EvidenceSettings)
    uplink: UplinkSettings = field(default_factory=UplinkSettings)
    privacy: PrivacySettings = field(default_factory=PrivacySettings)


@dataclass
class Calibration:
    p1: tuple[float, float]
    p2: tuple[float, float]
    distance_m: float


@dataclass
class ZoneConfig:
    zone_id: str
    name: str
    zone_type: str
    polygon: list[tuple[float, float]]
    full_body_blur: bool = False


@dataclass
class RuleBinding:
    binding_id: str
    rule_code: str
    zone_id: str | None
    min_confidence: float
    dwell_sec: float
    cooldown_sec: float
    min_track_frames: int
    schedule: Schedule | None
    required_classes: list[str]
    params: dict[str, Any]


@dataclass
class CameraConfig:
    camera_id: str
    name: str
    stream_ref: str
    sample_fps: float
    area_id: str | None
    calibration: Calibration | None
    full_body_blur: bool
    zones: list[ZoneConfig]
    rules: list[RuleBinding]
    native_events: dict[str, Any] | None

    def zone(self, zone_id: str | None) -> ZoneConfig | None:
        if zone_id is None:
            return None
        for z in self.zones:
            if z.zone_id == zone_id:
                return z
        return None


@dataclass
class GatewayConfig:
    schema: int
    version: int
    gateway_id: str
    plant_id: str
    timezone: str
    settings: GatewaySettings
    cameras: list[CameraConfig]
    raw: dict[str, Any] = field(repr=False, default_factory=dict)

    def camera(self, camera_id: str) -> CameraConfig | None:
        for c in self.cameras:
            if c.camera_id == camera_id:
                return c
        return None


def _num(d: dict, key: str, default: float, lo: float | None = None, hi: float | None = None) -> float:
    v = d.get(key, default)
    if v is None:
        v = default
    try:
        v = float(v)
    except (TypeError, ValueError) as e:
        raise ConfigError(f"{key}: not a number ({v!r})") from e
    if lo is not None and v < lo:
        v = lo
    if hi is not None and v > hi:
        v = hi
    return v


def _point(p: Any, what: str) -> tuple[float, float]:
    if isinstance(p, dict):
        x, y = p.get("x"), p.get("y")
    elif isinstance(p, (list, tuple)) and len(p) == 2:
        x, y = p
    else:
        raise ConfigError(f"{what}: bad point {p!r}")
    try:
        x, y = float(x), float(y)
    except (TypeError, ValueError) as e:
        raise ConfigError(f"{what}: bad point {p!r}") from e
    if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
        raise ConfigError(f"{what}: point outside [0,1]: {p!r}")
    return (x, y)


def _parse_zone(z: dict, cam_id: str) -> ZoneConfig:
    zid = str(z.get("zoneId") or "")
    if not zid:
        raise ConfigError(f"camera {cam_id}: zone without zoneId")
    zt = z.get("zoneType")
    if zt not in ZONE_TYPES:
        raise ConfigError(f"zone {zid}: unknown zoneType {zt!r}")
    poly = z.get("polygon") or []
    if not isinstance(poly, list) or len(poly) < 3:
        raise ConfigError(f"zone {zid}: polygon needs >= 3 points")
    pts = [_point(p, f"zone {zid}") for p in poly]
    if len(pts) > 3 and pts[0] == pts[-1]:
        pts = pts[:-1]  # closed rings are accepted; shapely closes them itself
    from shapely.geometry import Polygon  # local import keeps config parsing cheap to import

    if not Polygon(pts).is_valid or Polygon(pts).area <= 0:
        raise ConfigError(f"zone {zid}: polygon is self-intersecting or empty")
    return ZoneConfig(zone_id=zid, name=str(z.get("name") or zid), zone_type=zt, polygon=pts,
                      full_body_blur=bool(z.get("fullBodyBlur", False)))


def _parse_rule(r: dict, cam_id: str, zones: dict[str, ZoneConfig]) -> RuleBinding | None:
    code = r.get("ruleCode")
    rd = RULES.get(code)
    if rd is None:
        log.warning("camera %s: skipping unknown rule %r (newer server?)", cam_id, code)
        return None
    zone_id = r.get("zoneId")
    if zone_id is not None:
        zone_id = str(zone_id)
        if zone_id not in zones:
            raise ConfigError(f"binding {r.get('bindingId')}: zone {zone_id} not on camera {cam_id}")
        if rd.zone_types and zones[zone_id].zone_type not in rd.zone_types:
            raise ConfigError(f"binding {r.get('bindingId')}: {code} cannot bind zone type "
                              f"{zones[zone_id].zone_type}")
    elif rd.scope == "ZONE":
        raise ConfigError(f"binding {r.get('bindingId')}: {code} is zone-scoped but has no zoneId")
    params = dict(rd.params)
    params.update(r.get("params") or {})
    sched = r.get("activeSchedule")
    return RuleBinding(
        binding_id=str(r.get("bindingId") or f"{cam_id}:{code}:{zone_id}"),
        rule_code=code,
        zone_id=zone_id,
        min_confidence=_num(r, "minConfidence", rd.conf, 0.0, 1.0),
        dwell_sec=_num(r, "dwellSec", rd.dwell, 0.0),
        cooldown_sec=_num(r, "cooldownSec", rd.cooldown, 0.0),
        min_track_frames=int(_num(r, "minTrackFrames", rd.frames, 1)),
        schedule=Schedule.from_json(sched) if sched else None,
        required_classes=list(r.get("requiredClasses") or rd.classes),
        params=params,
    )


def _parse_camera(c: dict) -> CameraConfig:
    cam_id = str(c.get("cameraId") or "")
    if not cam_id:
        raise ConfigError("camera without cameraId")
    zones = [_parse_zone(z, cam_id) for z in (c.get("zones") or [])]
    zmap = {z.zone_id: z for z in zones}
    if len(zmap) != len(zones):
        raise ConfigError(f"camera {cam_id}: duplicate zoneId")
    rules = [b for b in (_parse_rule(r, cam_id, zmap) for r in (c.get("rules") or [])) if b]
    cal = c.get("calibration")
    calibration = None
    if cal:
        dist = float(cal.get("distanceM") or 0)
        p1, p2 = _point(cal.get("p1"), "calibration"), _point(cal.get("p2"), "calibration")
        if dist > 0 and p1 != p2:
            calibration = Calibration(p1=p1, p2=p2, distance_m=dist)
        else:
            log.warning("camera %s: ignoring degenerate calibration %r", cam_id, cal)
    stream_ref = str(c.get("streamRef") or "")
    if "://" in stream_ref and "@" in stream_ref.split("://", 1)[1].split("/", 1)[0]:
        # The server must only ever hold an opaque reference (DDL CHECK). Refuse, don't use.
        raise ConfigError(f"camera {cam_id}: streamRef carries credentials; refusing")
    return CameraConfig(
        camera_id=cam_id,
        name=str(c.get("name") or cam_id),
        stream_ref=stream_ref,
        sample_fps=_num(c, "sampleFps", 3.0, 1.0, 10.0),
        area_id=c.get("areaId"),
        calibration=calibration,
        full_body_blur=bool(c.get("fullBodyBlur", False)),
        zones=zones,
        rules=rules,
        native_events=c.get("nativeEvents") or None,
    )


def parse_payload(payload: dict) -> GatewayConfig:
    if not isinstance(payload, dict):
        raise ConfigError("payload is not an object")
    schema = int(payload.get("schema", 1))
    if schema != 1:
        raise ConfigError(f"unsupported config schema {schema}")
    tz = str(payload.get("timezone") or "Asia/Kolkata")
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ConfigError(f"unknown timezone {tz!r}") from e
    s = payload.get("settings") or {}
    ev = s.get("evidence") or {}
    up = s.get("uplink") or {}
    pr = s.get("privacy") or {}
    settings = GatewaySettings(
        heartbeat_sec=_num(s, "heartbeatSec", 60, 10, 3600),
        config_poll_sec=_num(s, "configPollSec", 300, 15, 86400),
        evidence=EvidenceSettings(
            pre_sec=_num(ev, "preSec", 5, 0, 20),
            post_sec=_num(ev, "postSec", 5, 0, 20),
            max_clip_sec=_num(ev, "maxClipSec", 20, 1, 20),
            max_episode_sec=_num(ev, "maxEpisodeSec", 60, 5, 3600),
            keyframe_max_edge=int(_num(ev, "keyframeMaxEdge", 1280, 160, 3840)),
        ),
        uplink=UplinkSettings(
            batch_max=int(_num(up, "batchMax", 200, 1, 500)),  # server max is 500 per batch
            queue_max_mb=_num(up, "queueMaxMb", 2048, 1),
        ),
        privacy=PrivacySettings(face_blur=bool(pr.get("faceBlur", True))),
    )
    if not settings.privacy.face_blur:
        log.warning("config sets privacy.faceBlur=false; the edge blurs faces regardless "
                    "(non-negotiable: no unblurred frame leaves the site)")
    cameras = [_parse_camera(c) for c in (payload.get("cameras") or [])]
    if len({c.camera_id for c in cameras}) != len(cameras):
        raise ConfigError("duplicate cameraId")
    return GatewayConfig(
        schema=schema,
        version=int(payload.get("version") or 0),
        gateway_id=str(payload.get("gatewayId") or ""),
        plant_id=str(payload.get("plantId") or ""),
        timezone=tz,
        settings=settings,
        cameras=cameras,
        raw=payload,
    )
