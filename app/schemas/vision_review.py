"""Request bodies for the SafeOps Vision review / performance / patrol API
(routers/vision_review.py; contract docs/vision/ARCHITECTURE.md §5).

Responses are plain dicts built by the router's serialisers — they never carry
a model name, token count, cost or latency (house rule for AI features)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

RejectReason = Literal[
    "FALSE_DETECTION", "WRONG_CLASS", "AUTHORISED_ACTIVITY", "OUTSIDE_ZONE",
    "DUPLICATE", "POOR_IMAGE", "NOT_A_SAFETY_ISSUE", "OTHER",
]


class WorkerRef(BaseModel):
    """A named worker (accepted only when personAttributionEnabled is on)."""

    partyType: Literal["USER", "CONTRACTOR_WORKER"]
    userId: str | None = None
    contractorWorkerId: str | None = None


class ReviewEdits(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=4000)
    observationType: Literal["UNSAFE_ACT", "UNSAFE_CONDITION", "SAFE_ACT", "SAFE_CONDITION"] | None = None
    categoryCode: str | None = None
    subCategoryCode: str | None = None
    severity: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"] | None = None
    areaId: str | None = None
    immediateAction: str | None = Field(default=None, max_length=1000)
    severityOverrideReason: str | None = Field(default=None, max_length=1000)
    workersInvolved: list[WorkerRef] = []


class ReviewIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    decision: Literal["ACCEPT", "ACCEPT_EDITED", "REJECT", "SPOT_CHECK_CONFIRM", "SPOT_CHECK_OVERTURN"]
    rejectReason: RejectReason | None = None
    note: str | None = Field(default=None, max_length=2000)
    edits: ReviewEdits | None = None
    splitFindings: list[int] = []
    timeToDecisionMs: int | None = Field(default=None, ge=0)


class BulkReviewIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    candidateIds: list[str] = Field(min_length=1, max_length=200)
    rejectReason: RejectReason
    note: str | None = Field(default=None, max_length=2000)


class MergeIn(BaseModel):
    intoId: str


class AutoPromoteIn(BaseModel):
    action: Literal["ENABLE", "DISABLE", "SUSPEND", "RESUME"]
    reason: str = Field(min_length=5, max_length=1000)


class PatrolScheduleIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    cameraId: str
    name: str = Field(min_length=1, max_length=120)
    timesOfDay: list[str] = []
    shiftCodes: list[str] | None = None
    enabled: bool = True


class PatrolSchedulePatch(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = Field(default=None, min_length=1, max_length=120)
    timesOfDay: list[str] | None = None
    shiftCodes: list[str] | None = None
    enabled: bool | None = None


__all__ = [
    "AutoPromoteIn", "BulkReviewIn", "MergeIn", "PatrolScheduleIn", "PatrolSchedulePatch", "RejectReason",
    "ReviewEdits", "ReviewIn", "WorkerRef",
]
