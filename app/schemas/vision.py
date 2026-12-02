"""Request bodies for the SafeOps Vision core endpoints (edge + admin).

Contract: docs/vision/ARCHITECTURE.md §4 (edge) and §5 (app). Edge bodies are
lenient on unknown keys (an older server must not reject a newer agent's extra
telemetry); admin bodies forbid them (a typo in a field name must not be
silently ignored).
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.vision import EVENT_SOURCES, EVIDENCE_KINDS, SEVERITIES, ZONE_TYPES

_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_PPE_CODE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
# A URL that carries credentials (scheme://user[:pass]@host…) — mirrors the DB CHECK.
_CRED_URL = re.compile(r"^[a-z][a-z0-9+.-]*://[^/]*@", re.I)
_ANY_URL = re.compile(r"^[a-z][a-z0-9+.-]*://", re.I)
_STREAM_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}$")
MAX_JSON_BYTES = 8 * 1024


def _utc(v: datetime | None) -> datetime | None:
    if v is None:
        return None
    return v if v.tzinfo else v.replace(tzinfo=timezone.utc)


def _json_small(v: dict | None, what: str) -> dict | None:
    if v is None:
        return None
    import json  # noqa: PLC0415

    if len(json.dumps(v, default=str)) > MAX_JSON_BYTES:
        raise ValueError(f"{what} is larger than {MAX_JSON_BYTES // 1024} KB")
    return v


class _Edge(BaseModel):
    model_config = ConfigDict(extra="ignore")


class _Admin(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ── edge ─────────────────────────────────────────────────────────────────────
class EnrolIn(_Edge):
    enrolmentCode: str = Field(min_length=1, max_length=64)
    agentVersion: str | None = Field(None, max_length=40)
    hardware: dict[str, Any] | None = None

    @field_validator("hardware")
    @classmethod
    def small_hardware(cls, v):
        return _json_small(v, "hardware")


class QueueDepth(_Edge):
    events: int = Field(0, ge=0)
    evidence: int = Field(0, ge=0)
    bytes: int = Field(0, ge=0)


class ModelInfo(_Edge):
    modelId: str = Field(min_length=1, max_length=80)
    version: str | None = Field(None, max_length=40)
    sha256: str | None = Field(None, max_length=64)
    role: str = Field("base", max_length=20)
    classes: list[str] = Field(default_factory=list, max_length=200)


class CameraHealth(_Edge):
    cameraId: str = Field(min_length=1, max_length=64)
    online: bool = False
    fps: float | None = Field(None, ge=0, le=120)
    lastFrameAt: datetime | None = None
    decodeErrors: int | None = Field(None, ge=0)
    framesProcessed: int | None = Field(None, ge=0)

    @field_validator("lastFrameAt")
    @classmethod
    def utc_last_frame(cls, v):
        return _utc(v)


class HeartbeatIn(_Edge):
    agentVersion: str | None = Field(None, max_length=40)
    configVersion: int | None = Field(None, ge=0)
    uptimeSec: int | None = Field(None, ge=0)
    licenseState: str | None = Field(None, max_length=40)
    queueDepth: QueueDepth = Field(default_factory=QueueDepth)
    models: list[ModelInfo] = Field(default_factory=list, max_length=20)
    capabilities: dict[str, Any] = Field(default_factory=dict)
    cameras: list[CameraHealth] = Field(default_factory=list, max_length=256)
    system: dict[str, Any] = Field(default_factory=dict)

    @field_validator("system", "capabilities")
    @classmethod
    def small_blobs(cls, v):
        return _json_small(v, "system/capabilities") or {}


class EdgeEventIn(_Edge):
    """One detection event (validated per item: a malformed item is reported
    as `rejected: malformed`, it never fails the whole batch)."""
    idempotencyKey: str = Field(min_length=5, max_length=200)
    cameraId: str = Field(min_length=1, max_length=64)
    zoneId: str | None = Field(None, max_length=64)
    ruleCode: str = Field(min_length=1, max_length=64)
    trackId: str | None = Field(None, max_length=64)
    trackCount: int = Field(1, ge=1, le=1000)
    episodeUuid: str = Field(min_length=1, max_length=100)
    startedAt: datetime
    endedAt: datetime | None = None
    peakConfidence: float | None = Field(None, ge=0, le=1)
    framesCount: int | None = Field(None, ge=0)
    source: Literal[EVENT_SOURCES] = "EDGE_DETECTOR"  # type: ignore[valid-type]
    payload: dict[str, Any] | None = None

    @field_validator("trackId", mode="before")
    @classmethod
    def track_as_text(cls, v):
        return None if v is None else str(v)

    @field_validator("startedAt", "endedAt")
    @classmethod
    def utc_times(cls, v):
        return _utc(v)

    @field_validator("payload")
    @classmethod
    def small_payload(cls, v):
        return _json_small(v, "payload")

    @model_validator(mode="after")
    def ended_after_started(self):
        if self.endedAt is not None and self.endedAt < self.startedAt:
            raise ValueError("endedAt is before startedAt")
        return self


class EventsIn(_Edge):
    # items stay raw: each is validated on its own so one bad item is reported
    # as `rejected: malformed` instead of failing the batch
    events: list[Any] = Field(max_length=500)


class EvidenceMeta(_Edge):
    idempotencyKey: str | None = Field(None, max_length=200)
    commandId: str | None = Field(None, max_length=64)
    kind: Literal[EVIDENCE_KINDS]  # type: ignore[valid-type]
    sha256: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    capturedAt: datetime
    blurApplied: Literal[True]
    blurModelVersion: str = Field(min_length=1, max_length=80)
    confidence: float | None = Field(None, ge=0, le=1)
    width: int | None = Field(None, ge=1, le=16384)
    height: int | None = Field(None, ge=1, le=16384)

    @field_validator("sha256")
    @classmethod
    def lower_hex(cls, v: str) -> str:
        return v.lower()


class CommandResultIn(_Edge):
    status: Literal["DONE", "FAILED"]
    evidenceId: str | None = Field(None, max_length=64)
    error: str | None = Field(None, max_length=1000)


class PatrolFrameIn(_Edge):
    """A gateway asks for one of its own frames to be read on the virtual safety walk."""
    cameraId: str = Field(..., min_length=1, max_length=64)


# ── admin: settings ──────────────────────────────────────────────────────────
PRIVACY_FIELDS = (
    "retentionDaysAccepted", "retentionDaysRejected", "retentionDaysRawEvents",
    "clipDownloadAllowed", "personAttributionEnabled", "datasetExportEnabled", "privacyNoticeText",
)


class SettingsPatch(_Admin):
    enrichmentEnabled: bool | None = None
    patrolEnabled: bool | None = None
    retentionDaysAccepted: int | None = Field(None, ge=1, le=3650)
    retentionDaysRejected: int | None = Field(None, ge=1, le=3650)
    retentionDaysRawEvents: int | None = Field(None, ge=1, le=3650)
    clipDownloadAllowed: bool | None = None
    personAttributionEnabled: bool | None = None
    datasetExportEnabled: bool | None = None
    spotCheckPct: int | None = Field(None, ge=0, le=100)
    mergeWindowSec: int | None = Field(None, ge=30, le=86400)
    escalationAckSec: int | None = Field(None, ge=30, le=3600)
    timezone: str | None = Field(None, min_length=1, max_length=64)
    privacyNoticeText: str | None = Field(None, max_length=20000)
    # why the change was made; written to the audit entry (not a setting)
    changeReason: str | None = Field(None, max_length=500)


class PlantSettingsIn(_Admin):
    """PUT /plant-settings/{plantId}. Fields left out are left unchanged; an
    explicit null clears an override (back to the deployment default)."""
    enabled: bool | None = None
    enrichmentEnabled: bool | None = None
    patrolEnabled: bool | None = None
    retentionDaysAccepted: int | None = Field(None, ge=1, le=3650)
    retentionDaysRejected: int | None = Field(None, ge=1, le=3650)
    serviceUserId: str | None = Field(None, max_length=64)
    escalationRoles: list[str] | None = Field(None, max_length=6)


PLANT_PRIVACY_FIELDS = ("retentionDaysAccepted", "retentionDaysRejected")


# ── admin: fleet ─────────────────────────────────────────────────────────────
class GatewayCreate(_Admin):
    plantId: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=80)

    @field_validator("name")
    @classmethod
    def strip_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("name is required")
        return v


def check_stream_ref(v: str) -> str:
    """Opaque reference only: credentials stay on the gateway."""
    v = (v or "").strip()
    if not v:
        raise ValueError("streamUriRef is required")
    if _CRED_URL.match(v) or "@" in v:
        raise ValueError("streamUriRef must be an opaque reference; never put a URL with credentials here")
    if _ANY_URL.match(v):
        raise ValueError("streamUriRef must be an opaque reference (e.g. 'bay4-north'); the stream URL "
                         "and its credentials are entered on the gateway, not here")
    if not _STREAM_REF.match(v):
        raise ValueError("streamUriRef may contain letters, digits and . _ : / - (max 120 characters)")
    return v


class Point(_Admin):
    x: float = Field(ge=0, le=1)
    y: float = Field(ge=0, le=1)


class CalibrationIn(_Admin):
    p1: Point
    p2: Point
    distanceM: float = Field(gt=0, le=1000)


class CameraCreate(_Admin):
    gatewayId: str = Field(min_length=1, max_length=64)
    areaId: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=80)
    vendor: str | None = Field(None, max_length=60)
    model: str | None = Field(None, max_length=60)
    streamUriRef: str = Field(min_length=1, max_length=120)
    sampleFps: float = Field(3.0, ge=1, le=10)
    fieldOfViewNote: str | None = Field(None, max_length=1000)
    equipmentIds: list[str] = Field(default_factory=list, max_length=50)
    calibration: CalibrationIn | None = None
    nativeEvents: dict[str, Any] | None = None
    fullBodyBlur: bool = False

    @field_validator("streamUriRef")
    @classmethod
    def opaque_stream_ref(cls, v):
        return check_stream_ref(v)

    @field_validator("nativeEvents")
    @classmethod
    def small_native_events(cls, v):
        return _json_small(v, "nativeEvents")


class CameraPatch(_Admin):
    gatewayId: str | None = Field(None, min_length=1, max_length=64)
    areaId: str | None = Field(None, min_length=1, max_length=64)
    name: str | None = Field(None, min_length=1, max_length=80)
    vendor: str | None = Field(None, max_length=60)
    model: str | None = Field(None, max_length=60)
    streamUriRef: str | None = Field(None, min_length=1, max_length=120)
    sampleFps: float | None = Field(None, ge=1, le=10)
    fieldOfViewNote: str | None = Field(None, max_length=1000)
    equipmentIds: list[str] | None = Field(None, max_length=50)
    calibration: CalibrationIn | None = None
    nativeEvents: dict[str, Any] | None = None
    fullBodyBlur: bool | None = None
    active: bool | None = None

    @field_validator("streamUriRef")
    @classmethod
    def opaque_stream_ref(cls, v):
        return None if v is None else check_stream_ref(v)

    @field_validator("nativeEvents")
    @classmethod
    def small_native_events(cls, v):
        return _json_small(v, "nativeEvents")


# ── admin: zones ─────────────────────────────────────────────────────────────
class ZoneCreate(_Admin):
    cameraId: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=80)
    zoneType: Literal[ZONE_TYPES]  # type: ignore[valid-type]
    polygon: list[Any] = Field(min_length=3, max_length=101)
    subLocation: str | None = Field(None, max_length=120)
    equipmentId: str | None = Field(None, max_length=64)
    fullBodyBlur: bool = False


class ZonePatch(_Admin):
    name: str | None = Field(None, min_length=1, max_length=80)
    zoneType: Literal[ZONE_TYPES] | None = None  # type: ignore[valid-type]
    polygon: list[Any] | None = Field(None, min_length=3, max_length=101)
    subLocation: str | None = Field(None, max_length=120)
    equipmentId: str | None = Field(None, max_length=64)
    fullBodyBlur: bool | None = None
    active: bool | None = None


# ── admin: bindings ──────────────────────────────────────────────────────────
class TimeWindow(_Admin):
    start: str
    end: str

    @field_validator("start", "end")
    @classmethod
    def hhmm(cls, v: str) -> str:
        if not _HHMM.match(v or ""):
            raise ValueError("times are 24-hour HH:MM")
        return v

    @model_validator(mode="after")
    def start_differs_from_end(self):
        if self.start == self.end:
            raise ValueError("a window's start and end must differ (end before start = overnight)")
        return self


class ActiveSchedule(_Admin):
    days: list[int] = Field(default_factory=lambda: [1, 2, 3, 4, 5, 6, 7], min_length=1, max_length=7)
    windows: list[TimeWindow] = Field(default_factory=list, max_length=12)
    shiftCodes: list[str] | None = Field(None, max_length=10)

    @field_validator("days")
    @classmethod
    def iso_days(cls, v: list[int]) -> list[int]:
        if any(d < 1 or d > 7 for d in v):
            raise ValueError("days are ISO weekdays 1 (Mon) to 7 (Sun)")
        return sorted(set(v))


class _BindingFields(_Admin):
    enabled: bool | None = None
    minConfidence: float | None = Field(None, ge=0, le=1)
    dwellSec: float | None = Field(None, ge=0, le=86400)
    cooldownSec: float | None = Field(None, ge=0, le=86400)
    minTrackFrames: int | None = Field(None, ge=1, le=10000)
    mergeWindowSec: int | None = Field(None, ge=30, le=86400)
    activeSchedule: ActiveSchedule | None = None
    severityOverride: Literal[SEVERITIES] | None = None  # type: ignore[valid-type]
    requiredPpe: list[str] | None = Field(None, max_length=10)
    params: dict[str, Any] | None = None

    @field_validator("requiredPpe")
    @classmethod
    def ppe_codes(cls, v):
        if v is None:
            return None
        bad = [c for c in v if not _PPE_CODE.match(c or "")]
        if bad:
            raise ValueError(f"requiredPpe holds PTW wizard codes (e.g. helmet, high_vis, harness); bad: {bad}")
        return sorted(set(v))

    @field_validator("params")
    @classmethod
    def small_params(cls, v):
        return _json_small(v, "params")


class BindingCreate(_BindingFields):
    cameraId: str = Field(min_length=1, max_length=64)
    zoneId: str | None = Field(None, max_length=64)
    ruleCode: str = Field(min_length=1, max_length=64)


class BindingPatch(_BindingFields):
    """cameraId / zoneId / ruleCode are the binding's identity: change them by
    deleting and re-creating. Auto-promote fields belong to
    POST /bindings/{id}/auto-promote (VISION_PERFORMANCE.ADMIN)."""


# ── admin: config ────────────────────────────────────────────────────────────
class ConfigPreviewIn(_Admin):
    gatewayId: str = Field(min_length=1, max_length=64)


class ConfigPublishIn(_Admin):
    gatewayId: str = Field(min_length=1, max_length=64)
    confirm: bool = False


__all__ = [
    "EnrolIn", "HeartbeatIn", "EdgeEventIn", "EventsIn", "EvidenceMeta", "CommandResultIn",
    "SettingsPatch", "PlantSettingsIn", "PRIVACY_FIELDS", "PLANT_PRIVACY_FIELDS",
    "GatewayCreate", "CameraCreate", "CameraPatch", "CalibrationIn", "check_stream_ref",
    "ZoneCreate", "ZonePatch", "ActiveSchedule", "BindingCreate", "BindingPatch",
    "ConfigPreviewIn", "ConfigPublishIn",
]
