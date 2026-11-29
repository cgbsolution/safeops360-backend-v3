"""SafeOps Vision tables (docs/vision/ARCHITECTURE.md §3).

Created by safeops_360/prisma/apply-vision-ddl.ts (additive, idempotent). House
style, as models/ptw_ops.py:
  • PascalCase table names, camelCase columns (the Prisma convention);
  • statuses / kinds are TEXT guarded by CHECK constraints in the DDL — no new
    native enums;
  • every table carries tenantId (default 'default'), which QueryScope.apply()
    filters unconditionally — there is no tenant entity; Plant is the real
    scoping unit, so every operational row also carries plantId.

Privacy invariants enforced in the DATABASE as well as in code:
  • VisionEvidence.blurApplied has CHECK (blurApplied = true) — an unblurred
    artifact cannot be recorded at all;
  • VisionClipAccessLog and VisionReview are append-only (a trigger rejects
    UPDATE / DELETE).

Columns added to EXISTING tables by the same DDL (Observation.sourceChannel,
Observation.visionCandidateId, ScorecardPeriod.cameraPpeCompliancePct,
ScorecardPeriod.visionReviewMedianHours) are mapped on their own models.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import JSON, BigInteger, Boolean, Date, DateTime, Float, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models._base import Base, IdMixin

TENANT_DEFAULT = "default"
_J = JSON().with_variant(JSONB(), "postgresql")
_TXT_ARR = ARRAY(String)

# ── vocabularies (mirrored by CHECK constraints in apply-vision-ddl.ts) ──────
GATEWAY_STATUSES = ("PENDING_ENROLMENT", "ONLINE", "DEGRADED", "OFFLINE", "REVOKED")
CAMERA_STATUSES = ("PENDING", "ONLINE", "OFFLINE", "ERROR", "DISABLED")
ZONE_TYPES = (
    "RESTRICTED", "PPE_REQUIRED", "VEHICLE_LANE", "PEDESTRIAN_LANE",
    "EXIT_KEEP_CLEAR", "HOT_WORK_AREA", "HEIGHT_WORK_AREA", "MACHINE_GUARD",
)
RULE_MATURITIES = ("PRODUCTION", "PILOT", "LIMITED")
RULE_SCOPES = ("ZONE", "CAMERA", "SERVER")
AUTO_PROMOTE_STATES = ("OFF", "ELIGIBLE", "ON", "SUSPENDED")
EVENT_SOURCES = ("EDGE_DETECTOR", "NVR_NATIVE", "PATROL")
EVIDENCE_KINDS = ("KEYFRAME", "KEYFRAME_ANNOTATED", "CLIP", "THUMB", "SNAPSHOT")
CANDIDATE_STATUSES = (
    "PENDING_ENRICHMENT", "PENDING_REVIEW", "ACCEPTED", "AUTO_ACCEPTED", "REJECTED", "MERGED", "EXPIRED",
)
CANDIDATE_TERMINAL = ("ACCEPTED", "AUTO_ACCEPTED", "REJECTED", "MERGED", "EXPIRED")
CANDIDATE_REVIEWABLE = ("PENDING_ENRICHMENT", "PENDING_REVIEW")
ENRICHMENT_STATUSES = ("NOT_REQUESTED", "PENDING", "DONE", "FAILED", "DISABLED")
SEVERITIES = ("LOW", "MEDIUM", "HIGH", "CRITICAL")
ESCALATION_STATES = ("NONE", "NOTIFIED", "ACKNOWLEDGED", "ESCALATED")
REVIEW_DECISIONS = (
    "ACCEPT", "ACCEPT_EDITED", "REJECT", "MERGE",
    "SPOT_CHECK_CONFIRM", "SPOT_CHECK_OVERTURN", "SYSTEM_SUPPRESS", "SYSTEM_EXPIRE",
)
REJECT_REASONS = (
    "FALSE_DETECTION", "WRONG_CLASS", "AUTHORISED_ACTIVITY", "OUTSIDE_ZONE",
    "DUPLICATE", "POOR_IMAGE", "NOT_A_SAFETY_ISSUE", "OTHER",
)
COMMAND_KINDS = ("SNAPSHOT", "PATROL_FRAME")
COMMAND_STATUSES = ("PENDING", "DELIVERED", "DONE", "FAILED", "EXPIRED")
PATROL_RUN_STATUSES = ("REQUESTED", "FRAME_RECEIVED", "ENRICHING", "DONE", "FAILED", "SKIPPED")
ACCESS_ACTIONS = ("VIEW", "DOWNLOAD")
OBSERVATION_SOURCE_CCTV = "CCTV_AI"


def _now():
    return mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


def _upd():
    return mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


def _tenant():
    return mapped_column(String, nullable=False, default=TENANT_DEFAULT, server_default=TENANT_DEFAULT)


# ── settings ─────────────────────────────────────────────────────────────────
class VisionSettings(Base):
    """Deployment-wide settings; one row, id = tenantId = 'default'."""
    __tablename__ = "VisionSettings"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=TENANT_DEFAULT)
    tenantId: Mapped[str] = _tenant()
    enrichmentEnabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    patrolEnabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    retentionDaysAccepted: Mapped[int] = mapped_column(Integer, nullable=False, default=365)
    retentionDaysRejected: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    retentionDaysRawEvents: Mapped[int] = mapped_column(Integer, nullable=False, default=180)
    clipDownloadAllowed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    personAttributionEnabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    datasetExportEnabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    spotCheckPct: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    mergeWindowSec: Mapped[int] = mapped_column(Integer, nullable=False, default=600)
    escalationAckSec: Mapped[int] = mapped_column(Integer, nullable=False, default=180)
    timezone: Mapped[str] = mapped_column(String, nullable=False, default="Asia/Kolkata")
    privacyNoticeText: Mapped[str | None] = mapped_column(Text)
    updatedById: Mapped[str | None] = mapped_column(String)
    createdAt: Mapped[datetime] = _now()
    updatedAt: Mapped[datetime] = _upd()


class VisionPlantSettings(Base, IdMixin):
    """Per-plant switch + overrides. A plant with no row (or enabled=false) has
    Vision OFF — the module is opt-in per plant (FactoryModuleEntitlement is
    opt-out, so it cannot express 'off by default')."""
    __tablename__ = "VisionPlantSettings"
    tenantId: Mapped[str] = _tenant()
    plantId: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    enrichmentEnabled: Mapped[bool | None] = mapped_column(Boolean)  # NULL = inherit VisionSettings
    patrolEnabled: Mapped[bool | None] = mapped_column(Boolean)
    retentionDaysAccepted: Mapped[int | None] = mapped_column(Integer)
    retentionDaysRejected: Mapped[int | None] = mapped_column(Integer)
    serviceUserId: Mapped[str | None] = mapped_column(String)  # actor for AUTO_ACCEPTED observations
    escalationRoles: Mapped[list[str] | None] = mapped_column(_TXT_ARR)  # level 0..n role codes
    updatedById: Mapped[str | None] = mapped_column(String)
    createdAt: Mapped[datetime] = _now()
    updatedAt: Mapped[datetime] = _upd()


# ── fleet ────────────────────────────────────────────────────────────────────
class VisionGateway(Base, IdMixin):
    __tablename__ = "VisionGateway"
    tenantId: Mapped[str] = _tenant()
    plantId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="PENDING_ENROLMENT")
    agentVersion: Mapped[str | None] = mapped_column(String)
    configVersionApplied: Mapped[int | None] = mapped_column(Integer)
    lastHeartbeatAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    hardwareJson: Mapped[dict | None] = mapped_column(_J)
    healthJson: Mapped[dict | None] = mapped_column(_J)          # last heartbeat payload (trimmed)
    installedModels: Mapped[list | None] = mapped_column(_J)     # [{modelId, version, sha256, classes[]}]
    licenseState: Mapped[str | None] = mapped_column(String)
    tokenHash: Mapped[str | None] = mapped_column(String, unique=True)
    tokenPrefix: Mapped[str | None] = mapped_column(String)      # first 8 chars, for logs only
    previousTokenHash: Mapped[str | None] = mapped_column(String)  # rotation overlap (device_auth.ROTATION_OVERLAP_SEC)
    previousTokenExpiresAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    enrolmentCodeHash: Mapped[str | None] = mapped_column(String, unique=True)
    enrolmentExpiresAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rotationRequested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    enrolledAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rotatedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revokedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    createdById: Mapped[str | None] = mapped_column(String)
    createdAt: Mapped[datetime] = _now()
    updatedAt: Mapped[datetime] = _upd()


class VisionGatewayHeartbeat(Base, IdMixin):
    """Heartbeat timeline (trimmed payload), kept 14 days by the retention job."""
    __tablename__ = "VisionGatewayHeartbeat"
    tenantId: Mapped[str] = _tenant()
    gatewayId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    at: Mapped[datetime] = _now()
    status: Mapped[str] = mapped_column(String, nullable=False)
    queueDepth: Mapped[int | None] = mapped_column(Integer)
    configVersion: Mapped[int | None] = mapped_column(Integer)
    camerasOnline: Mapped[int | None] = mapped_column(Integer)
    camerasTotal: Mapped[int | None] = mapped_column(Integer)
    systemJson: Mapped[dict | None] = mapped_column(_J)


class VisionGatewayCommand(Base, IdMixin):
    """Server → edge requests. The agent has no inbound port: commands ride back
    on the heartbeat response and results come back on /edge/commands/{id}/result."""
    __tablename__ = "VisionGatewayCommand"
    tenantId: Mapped[str] = _tenant()
    gatewayId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    cameraId: Mapped[str | None] = mapped_column(String)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="PENDING")
    payloadJson: Mapped[dict | None] = mapped_column(_J)
    resultJson: Mapped[dict | None] = mapped_column(_J)
    patrolRunId: Mapped[str | None] = mapped_column(String)
    requestedById: Mapped[str | None] = mapped_column(String)
    createdAt: Mapped[datetime] = _now()
    deliveredAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expiresAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class VisionCamera(Base, IdMixin):
    __tablename__ = "VisionCamera"
    tenantId: Mapped[str] = _tenant()
    plantId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    gatewayId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    areaId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    vendor: Mapped[str | None] = mapped_column(String)
    model: Mapped[str | None] = mapped_column(String)
    streamUriRef: Mapped[str] = mapped_column(String, nullable=False)  # opaque; credentials live on the gateway only
    sampleFps: Mapped[float] = mapped_column(Float, nullable=False, default=3.0)
    status: Mapped[str] = mapped_column(String, nullable=False, default="PENDING")
    lastFrameAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    achievedFps: Mapped[float | None] = mapped_column(Float)
    snapshotStoragePath: Mapped[str | None] = mapped_column(String)   # blurred reference frame
    snapshotAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    snapshotWidth: Mapped[int | None] = mapped_column(Integer)
    snapshotHeight: Mapped[int | None] = mapped_column(Integer)
    fieldOfViewNote: Mapped[str | None] = mapped_column(Text)
    equipmentIds: Mapped[list[str]] = mapped_column(_TXT_ARR, nullable=False, default=list)
    calibrationJson: Mapped[dict | None] = mapped_column(_J)  # {p1:{x,y}, p2:{x,y}, distanceM}
    nativeEventsJson: Mapped[dict | None] = mapped_column(_J)  # {vendor, eventTypes[], mapping{}}
    fullBodyBlur: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    createdById: Mapped[str | None] = mapped_column(String)
    createdAt: Mapped[datetime] = _now()
    updatedAt: Mapped[datetime] = _upd()


class VisionCameraStatusLog(Base, IdMixin):
    __tablename__ = "VisionCameraStatusLog"
    tenantId: Mapped[str] = _tenant()
    cameraId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    status: Mapped[str] = mapped_column(String, nullable=False)
    achievedFps: Mapped[float | None] = mapped_column(Float)
    note: Mapped[str | None] = mapped_column(String)
    at: Mapped[datetime] = _now()


class VisionCameraCoverage(Base, IdMixin):
    """Online seconds per camera per (plant-local) day, accumulated from
    heartbeats. Denominator for the camera-observed PPE compliance rate."""
    __tablename__ = "VisionCameraCoverage"
    tenantId: Mapped[str] = _tenant()
    plantId: Mapped[str] = mapped_column(String, nullable=False)
    cameraId: Mapped[str] = mapped_column(String, nullable=False)
    areaId: Mapped[str] = mapped_column(String, nullable=False)
    day: Mapped[date] = mapped_column(Date, nullable=False)
    onlineSeconds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    framesProcessed: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updatedAt: Mapped[datetime] = _upd()


class VisionZone(Base, IdMixin):
    __tablename__ = "VisionZone"
    tenantId: Mapped[str] = _tenant()
    plantId: Mapped[str] = mapped_column(String, nullable=False)
    cameraId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    zoneType: Mapped[str] = mapped_column(String, nullable=False)
    polygon: Mapped[list] = mapped_column(_J, nullable=False)  # [[x, y], ...] normalised 0..1
    subLocation: Mapped[str | None] = mapped_column(String)   # free text (no sub-area table exists)
    equipmentId: Mapped[str | None] = mapped_column(String)   # required for MACHINE_GUARD (CHECK)
    fullBodyBlur: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    createdById: Mapped[str | None] = mapped_column(String)
    createdAt: Mapped[datetime] = _now()
    updatedAt: Mapped[datetime] = _upd()


# ── rules ────────────────────────────────────────────────────────────────────
class VisionRuleDef(Base):
    """Global rule catalogue (seeded by the DDL). code is the permanent identity."""
    __tablename__ = "VisionRuleDef"
    code: Mapped[str] = mapped_column(String, primary_key=True)
    tenantId: Mapped[str] = _tenant()
    name: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    maturity: Mapped[str] = mapped_column(String, nullable=False)
    scope: Mapped[str] = mapped_column(String, nullable=False, default="ZONE")
    zoneTypes: Mapped[list[str]] = mapped_column(_TXT_ARR, nullable=False, default=list)
    requiredModelClasses: Mapped[list[str]] = mapped_column(_TXT_ARR, nullable=False, default=list)
    contextDependencies: Mapped[list[str]] = mapped_column(_TXT_ARR, nullable=False, default=list)
    defaultMinConfidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.5)
    defaultDwellSec: Mapped[float] = mapped_column(Float, nullable=False, default=5)
    defaultCooldownSec: Mapped[float] = mapped_column(Float, nullable=False, default=120)
    defaultMinTrackFrames: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    defaultParams: Mapped[dict | None] = mapped_column(_J)
    stopObservationType: Mapped[str | None] = mapped_column(String)   # UNSAFE_ACT | UNSAFE_CONDITION
    stopCategoryCode: Mapped[str | None] = mapped_column(String)
    stopSubCategoryCode: Mapped[str | None] = mapped_column(String)
    defaultSeverity: Mapped[str] = mapped_column(String, nullable=False, default="MEDIUM")
    autoPromoteEligible: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    escalate: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    promoteTo: Mapped[str] = mapped_column(String, nullable=False, default="OBSERVATION")  # OBSERVATION | NEAR_MISS
    sortOrder: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    createdAt: Mapped[datetime] = _now()
    updatedAt: Mapped[datetime] = _upd()


class VisionRuleBinding(Base, IdMixin):
    __tablename__ = "VisionRuleBinding"
    tenantId: Mapped[str] = _tenant()
    plantId: Mapped[str] = mapped_column(String, nullable=False)
    cameraId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    zoneId: Mapped[str | None] = mapped_column(String, index=True)  # NULL = camera-wide rule
    ruleCode: Mapped[str] = mapped_column(String, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    minConfidence: Mapped[float | None] = mapped_column(Float)
    dwellSec: Mapped[float | None] = mapped_column(Float)
    cooldownSec: Mapped[float | None] = mapped_column(Float)
    minTrackFrames: Mapped[int | None] = mapped_column(Integer)
    mergeWindowSec: Mapped[int | None] = mapped_column(Integer)
    activeScheduleJson: Mapped[dict | None] = mapped_column(_J)  # {days:[1..7], windows:[{start,end}], shiftCodes:[]}
    severityOverride: Mapped[str | None] = mapped_column(String)
    requiredPpe: Mapped[list[str] | None] = mapped_column(_TXT_ARR)  # PTW wizard codes: helmet, high_vis, harness
    paramsJson: Mapped[dict | None] = mapped_column(_J)
    autoPromoteEnabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    autoPromoteThreshold: Mapped[float] = mapped_column(Float, nullable=False, default=0.90)
    autoPromoteMinReviews: Mapped[int] = mapped_column(Integer, nullable=False, default=50)
    autoPromoteState: Mapped[str] = mapped_column(String, nullable=False, default="OFF")
    autoPromoteStateReason: Mapped[str | None] = mapped_column(Text)
    autoPromoteStateChangedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updatedById: Mapped[str | None] = mapped_column(String)
    createdAt: Mapped[datetime] = _now()
    updatedAt: Mapped[datetime] = _upd()


class VisionConfigVersion(Base, IdMixin):
    __tablename__ = "VisionConfigVersion"
    tenantId: Mapped[str] = _tenant()
    gatewayId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    payloadJson: Mapped[dict] = mapped_column(_J, nullable=False)
    payloadHash: Mapped[str] = mapped_column(String, nullable=False)
    diffJson: Mapped[dict | None] = mapped_column(_J)
    publishedAt: Mapped[datetime] = _now()
    publishedById: Mapped[str | None] = mapped_column(String)


# ── detections → candidates ──────────────────────────────────────────────────
class VisionDetectionEvent(Base, IdMixin):
    __tablename__ = "VisionDetectionEvent"
    tenantId: Mapped[str] = _tenant()
    plantId: Mapped[str] = mapped_column(String, nullable=False)
    idempotencyKey: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    gatewayId: Mapped[str] = mapped_column(String, nullable=False)
    cameraId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    zoneId: Mapped[str | None] = mapped_column(String)
    ruleCode: Mapped[str] = mapped_column(String, nullable=False)
    trackId: Mapped[str | None] = mapped_column(String)
    trackCount: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    episodeUuid: Mapped[str] = mapped_column(String, nullable=False)
    startedAt: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    endedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    peakConfidence: Mapped[float | None] = mapped_column(Float)
    framesCount: Mapped[int | None] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String, nullable=False, default="EDGE_DETECTOR")
    payloadJson: Mapped[dict | None] = mapped_column(_J)
    candidateId: Mapped[str | None] = mapped_column(String, index=True)  # denormalised; VisionCandidateEvent is the link of record
    receivedAt: Mapped[datetime] = _now()


class VisionCandidate(Base, IdMixin):
    __tablename__ = "VisionCandidate"
    tenantId: Mapped[str] = _tenant()
    plantId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    number: Mapped[str] = mapped_column(String, nullable=False, unique=True)  # VC-{year}-{plantCode}-NNNN
    cameraId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    areaId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    zoneId: Mapped[str | None] = mapped_column(String)
    ruleCode: Mapped[str] = mapped_column(String, nullable=False, index=True)
    source: Mapped[str] = mapped_column(String, nullable=False, default="EDGE_DETECTOR")
    status: Mapped[str] = mapped_column(String, nullable=False, default="PENDING_ENRICHMENT", index=True)
    isOpen: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)  # still accepting events
    firstSeenAt: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    lastSeenAt: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    closedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    eventCount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    distinctTrackCount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    trackKeys: Mapped[list[str]] = mapped_column(_TXT_ARR, nullable=False, default=list)
    peakConfidence: Mapped[float | None] = mapped_column(Float)
    severity: Mapped[str] = mapped_column(String, nullable=False, default="MEDIUM")
    contextJson: Mapped[dict | None] = mapped_column(_J)
    contextFlags: Mapped[list[str]] = mapped_column(_TXT_ARR, nullable=False, default=list)
    suppressedByContext: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    suppressionReason: Mapped[str | None] = mapped_column(String)
    enrichmentStatus: Mapped[str] = mapped_column(String, nullable=False, default="NOT_REQUESTED")
    enrichmentJson: Mapped[dict | None] = mapped_column(_J)
    agentInvocationId: Mapped[str | None] = mapped_column(String)
    draftObservationJson: Mapped[dict | None] = mapped_column(_J)
    observationId: Mapped[str | None] = mapped_column(String, index=True)
    nearMissId: Mapped[str | None] = mapped_column(String)
    splitObservationIds: Mapped[list[str]] = mapped_column(_TXT_ARR, nullable=False, default=list)
    mergedIntoId: Mapped[str | None] = mapped_column(String)
    primaryEvidenceId: Mapped[str | None] = mapped_column(String)
    patrolRunId: Mapped[str | None] = mapped_column(String)
    spotCheck: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    spotCheckResult: Mapped[str | None] = mapped_column(String)  # CONFIRMED | OVERTURNED
    escalationState: Mapped[str] = mapped_column(String, nullable=False, default="NONE")
    escalationLevel: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    escalationNotifiedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    escalationAckAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    escalationAckById: Mapped[str | None] = mapped_column(String)
    alertId: Mapped[str | None] = mapped_column(String)
    reviewedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reviewedById: Mapped[str | None] = mapped_column(String)
    createdAt: Mapped[datetime] = _now()
    updatedAt: Mapped[datetime] = _upd()


class VisionCandidateEvent(Base):
    __tablename__ = "VisionCandidateEvent"
    candidateId: Mapped[str] = mapped_column(String, primary_key=True)
    eventId: Mapped[str] = mapped_column(String, primary_key=True)
    tenantId: Mapped[str] = _tenant()
    attachedAt: Mapped[datetime] = _now()


class VisionEvidence(Base, IdMixin):
    __tablename__ = "VisionEvidence"
    tenantId: Mapped[str] = _tenant()
    plantId: Mapped[str] = mapped_column(String, nullable=False)
    cameraId: Mapped[str | None] = mapped_column(String)
    eventId: Mapped[str | None] = mapped_column(String, index=True)
    candidateId: Mapped[str | None] = mapped_column(String, index=True)
    patrolRunId: Mapped[str | None] = mapped_column(String)
    commandId: Mapped[str | None] = mapped_column(String)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    storagePath: Mapped[str] = mapped_column(String, nullable=False)
    mimeType: Mapped[str] = mapped_column(String, nullable=False)
    sha256: Mapped[str] = mapped_column(String, nullable=False)
    bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    confidence: Mapped[float | None] = mapped_column(Float)
    blurApplied: Mapped[bool] = mapped_column(Boolean, nullable=False)  # CHECK (blurApplied = true)
    blurModelVersion: Mapped[str] = mapped_column(String, nullable=False)
    capturedAt: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    retentionUntil: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deletedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    createdAt: Mapped[datetime] = _now()


class VisionReview(Base, IdMixin):
    """Append-only (DB trigger)."""
    __tablename__ = "VisionReview"
    tenantId: Mapped[str] = _tenant()
    plantId: Mapped[str] = mapped_column(String, nullable=False)
    candidateId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    reviewerId: Mapped[str | None] = mapped_column(String)  # NULL for system decisions
    isSystem: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    decision: Mapped[str] = mapped_column(String, nullable=False)
    rejectReason: Mapped[str | None] = mapped_column(String)
    note: Mapped[str | None] = mapped_column(Text)
    editedFieldsJson: Mapped[dict | None] = mapped_column(_J)
    mergedIntoId: Mapped[str | None] = mapped_column(String)
    observationId: Mapped[str | None] = mapped_column(String)
    timeToDecisionMs: Mapped[int | None] = mapped_column(Integer)
    decidedAt: Mapped[datetime] = _now()


class VisionRulePerformance(Base, IdMixin):
    __tablename__ = "VisionRulePerformance"
    tenantId: Mapped[str] = _tenant()
    plantId: Mapped[str] = mapped_column(String, nullable=False)
    cameraId: Mapped[str] = mapped_column(String, nullable=False)
    ruleCode: Mapped[str] = mapped_column(String, nullable=False)
    bindingId: Mapped[str | None] = mapped_column(String)
    day: Mapped[date] = mapped_column(Date, nullable=False)
    candidates: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reviewed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    accepted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    autoAccepted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rejected: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rejectedByReason: Mapped[dict | None] = mapped_column(_J)
    suppressed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    spotChecked: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    spotOverturned: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    precision: Mapped[float | None] = mapped_column(Float)
    medianReviewMs: Mapped[int | None] = mapped_column(Integer)
    rolling30Reviewed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rolling30Precision: Mapped[float | None] = mapped_column(Float)
    rolling30SpotPrecision: Mapped[float | None] = mapped_column(Float)
    autoPromoteState: Mapped[str] = mapped_column(String, nullable=False, default="OFF")
    computedAt: Mapped[datetime] = _now()


# ── patrol (virtual safety walk) ─────────────────────────────────────────────
class VisionPatrolSchedule(Base, IdMixin):
    __tablename__ = "VisionPatrolSchedule"
    tenantId: Mapped[str] = _tenant()
    plantId: Mapped[str] = mapped_column(String, nullable=False)
    cameraId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    timesOfDay: Mapped[list[str]] = mapped_column(_TXT_ARR, nullable=False, default=list)  # "HH:MM" plant-local
    shiftCodes: Mapped[list[str] | None] = mapped_column(_TXT_ARR)  # MasterItem SHIFT codes: run at shift start + 1 h
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    lastRunAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    nextRunAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    createdById: Mapped[str | None] = mapped_column(String)
    createdAt: Mapped[datetime] = _now()
    updatedAt: Mapped[datetime] = _upd()


class VisionPatrolRun(Base, IdMixin):
    __tablename__ = "VisionPatrolRun"
    tenantId: Mapped[str] = _tenant()
    plantId: Mapped[str] = mapped_column(String, nullable=False)
    scheduleId: Mapped[str | None] = mapped_column(String)
    cameraId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    trigger: Mapped[str] = mapped_column(String, nullable=False, default="SCHEDULED")  # SCHEDULED | MANUAL
    status: Mapped[str] = mapped_column(String, nullable=False, default="REQUESTED")
    commandId: Mapped[str | None] = mapped_column(String)
    frameEvidenceId: Mapped[str | None] = mapped_column(String)
    enrichmentJson: Mapped[dict | None] = mapped_column(_J)
    agentInvocationId: Mapped[str | None] = mapped_column(String)
    findingsCount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    candidateIds: Mapped[list[str]] = mapped_column(_TXT_ARR, nullable=False, default=list)
    error: Mapped[str | None] = mapped_column(Text)
    requestedById: Mapped[str | None] = mapped_column(String)
    requestedAt: Mapped[datetime] = _now()
    completedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ── privacy ──────────────────────────────────────────────────────────────────
class VisionClipAccessLog(Base, IdMixin):
    """Append-only (DB trigger). One row per signed-URL issue."""
    __tablename__ = "VisionClipAccessLog"
    tenantId: Mapped[str] = _tenant()
    plantId: Mapped[str | None] = mapped_column(String)
    userId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    evidenceId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    action: Mapped[str] = mapped_column(String, nullable=False)
    ip: Mapped[str | None] = mapped_column(String)
    userAgent: Mapped[str | None] = mapped_column(String)
    at: Mapped[datetime] = _now()
