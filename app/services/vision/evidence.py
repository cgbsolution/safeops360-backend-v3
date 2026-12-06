"""Vision evidence: the upload gate, storage paths, signed URLs, access log.

Upload (`accept_upload`, called by POST /api/vision/edge/evidence). The checks
run in exactly this order and NOTHING is written — no blob, no row — until all
of them pass (docs/vision/ARCHITECTURE.md §4):
  1. device token                         (the router's dependency)
  2. blurApplied is true AND blurModelVersion is non-empty   → else 422
     (checked on the raw meta before any other parsing, and before the file
     bytes are even read)
  3. kind / mime allow-list and size cap                     → 422 / 415 / 413
  4. SHA-256 of the received bytes equals meta.sha256        → else 422
  5. the event (idempotencyKey) or command (commandId) belongs to this gateway
     → else 404 (unknown and foreign look the same)
Then: an identical re-upload (same event-or-command, kind and sha256) returns
the existing row (idempotent); otherwise `storage.upload_object(...)` and the
VisionEvidence row. The database CHECK (blurApplied = true) backs step 2.

Download (`issue_url`): the signed URL lives at most 300 s, every URL issued
writes a VisionClipAccessLog row (append-only table), a deleted artifact
answers 410. `authorize` holds the permission rule for the app endpoint:
VIEW needs VISION_CLIP.VIEW at the evidence's plant; DOWNLOAD additionally
needs VISION_CLIP.DOWNLOAD and VisionSettings.clipDownloadAllowed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException, status
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models._base import gen_id
from app.models.vision import (
    ACCESS_ACTIONS,
    TENANT_DEFAULT,
    VisionClipAccessLog,
    VisionDetectionEvent,
    VisionEvidence,
    VisionGateway,
    VisionGatewayCommand,
)
from app.services import storage
from app.services.vision import access
from app.services.vision import settings as vsettings

log = logging.getLogger("safeops360.vision.evidence")

MAX_URL_TTL_SEC = 300
MB = 1024 * 1024
IMAGE_KINDS = ("KEYFRAME", "KEYFRAME_ANNOTATED", "THUMB", "SNAPSHOT")
IMAGE_MIMES = ("image/jpeg", "image/png", "image/webp")
VIDEO_MIMES = ("video/mp4", "video/webm")
LIMITS = {"image": 3 * MB, "video": 20 * MB}
EXT = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "video/mp4": "mp4", "video/webm": "webm"}
EVENT_KINDS = ("KEYFRAME", "KEYFRAME_ANNOTATED", "CLIP", "THUMB")
COMMAND_EVIDENCE_KINDS = ("SNAPSHOT", "KEYFRAME")
COMMAND_OPEN = ("PENDING", "DELIVERED", "DONE")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _safe(seg: str | None) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", seg or "none")[:64] or "none"


# ── seams (exact signatures: ARCHITECTURE.md cross-workstream table) ─────────
def storage_path(plant_id, camera_id, evidence_id, kind, ext, at) -> str:  # noqa: ANN001 — seam signature
    """`evidence/vision/{plantId}/{cameraId}/{yyyy}/{mm}/{evidenceId}-{kind}.{ext}`
    (kind lower-cased; `at` is the capture time, bucketed in UTC)."""
    at = at if isinstance(at, datetime) else _now()
    at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    at = at.astimezone(timezone.utc)
    ext = re.sub(r"[^a-z0-9]", "", (ext or "bin").lower())[:8] or "bin"
    return (f"evidence/vision/{_safe(plant_id)}/{_safe(camera_id)}/{at:%Y}/{at:%m}/"
            f"{_safe(evidence_id)}-{_safe(kind).lower()}.{ext}")


async def issue_url(db: AsyncSession, *, user_id: str, evidence: VisionEvidence, action: str = "VIEW",
                    ip: str | None = None, user_agent: str | None = None,
                    expires_in: int = 300) -> tuple[str, datetime]:
    """Sign a download URL (≤ 300 s) and write the VisionClipAccessLog row.
    410 when the artifact was deleted by retention. Callers check permissions
    first (see `authorize`)."""
    if evidence.deletedAt is not None:
        raise HTTPException(status.HTTP_410_GONE, "This evidence was deleted under the retention policy")
    act = (action or "VIEW").upper()
    if act not in ACCESS_ACTIONS:
        raise HTTPException(422, "action must be view or download")
    ttl = max(1, min(int(expires_in or MAX_URL_TTL_SEC), MAX_URL_TTL_SEC))
    download_name = None
    if act == "DOWNLOAD":
        download_name = f"{evidence.id}-{(evidence.kind or 'evidence').lower()}.{EXT.get(evidence.mimeType, 'bin')}"
    url = await asyncio.to_thread(storage.create_signed_download_url, evidence.storagePath, ttl, download_name)
    db.add(VisionClipAccessLog(
        id=gen_id(), tenantId=TENANT_DEFAULT, plantId=evidence.plantId, userId=user_id, evidenceId=evidence.id,
        action=act, ip=(ip or "")[:64] or None, userAgent=(user_agent or "")[:400] or None, at=_now(),
    ))
    await db.flush()
    return url, _now() + timedelta(seconds=ttl)


async def authorize(db: AsyncSession, user_id: str, evidence: VisionEvidence, action: str) -> None:
    """403 unless the user may VIEW (VISION_CLIP.VIEW) or DOWNLOAD
    (VISION_CLIP.DOWNLOAD + the clipDownloadAllowed setting) this artifact."""
    act = (action or "VIEW").upper()
    if act not in ACCESS_ACTIONS:
        raise HTTPException(422, "action must be view or download")
    await access.require(db, user_id, access.CLIP_VIEW, evidence.plantId)
    if act == "DOWNLOAD":
        await access.require(db, user_id, access.CLIP_DOWNLOAD, evidence.plantId)
        base = await vsettings.load(db)
        if not base.clipDownloadAllowed:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Clip download is turned off in the Vision privacy settings")


# ── upload gate ──────────────────────────────────────────────────────────────
class EvidenceRejected(Exception):
    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


def parse_meta(raw_meta: str | bytes | None) -> dict[str, Any]:
    try:
        meta = json.loads(raw_meta or "")
    except (TypeError, ValueError):
        raise EvidenceRejected(422, "meta must be a JSON object") from None
    if not isinstance(meta, dict):
        raise EvidenceRejected(422, "meta must be a JSON object")
    return meta


def check_blur(meta: dict[str, Any]) -> None:
    """Gate 2 — on the raw meta, before anything else is looked at."""
    version = meta.get("blurModelVersion")
    if meta.get("blurApplied") is not True or not isinstance(version, str) or not version.strip():
        raise EvidenceRejected(
            422, "Evidence must be face-blurred on site: blurApplied=true and blurModelVersion are required")


def media_class(kind: str, mime: str) -> str:
    """Gate 3a — the kind/mime allow-list. Returns 'image' or 'video'."""
    if kind in IMAGE_KINDS:
        if mime not in IMAGE_MIMES:
            raise EvidenceRejected(415, f"{kind} must be image/jpeg, image/png or image/webp")
        return "image"
    if kind == "CLIP":
        if mime not in VIDEO_MIMES:
            raise EvidenceRejected(415, "CLIP must be video/mp4 or video/webm")
        return "video"
    raise EvidenceRejected(422, f"Unknown evidence kind {kind!r}")


def check_size(cls: str, n: int) -> None:
    """Gate 3b — the size cap (3 MB images, 20 MB clips)."""
    if n <= 0:
        raise EvidenceRejected(422, "The evidence file is empty")
    if n > LIMITS[cls]:
        raise EvidenceRejected(413, f"The evidence file is larger than {LIMITS[cls] // MB} MB")


def check_sha(data: bytes, claimed: str) -> str:
    """Gate 4 — the hash of the bytes received equals the declared hash."""
    actual = hashlib.sha256(data).hexdigest()
    if actual != (claimed or "").lower():
        raise EvidenceRejected(422, "sha256 does not match the uploaded bytes")
    return actual


async def _find_event(db: AsyncSession, key: str) -> VisionDetectionEvent | None:
    return (await db.execute(
        select(VisionDetectionEvent).where(VisionDetectionEvent.idempotencyKey == key)
    )).scalar_one_or_none()


async def _find_existing(db: AsyncSession, *, event_id: str | None, command_id: str | None, kind: str,
                         sha: str) -> VisionEvidence | None:
    stmt = select(VisionEvidence).where(VisionEvidence.kind == kind).where(VisionEvidence.sha256 == sha)
    stmt = stmt.where(VisionEvidence.eventId == event_id) if event_id else stmt.where(VisionEvidence.commandId == command_id)
    return (await db.execute(stmt.limit(1))).scalar_one_or_none()


async def accept_upload(db: AsyncSession, gateway: VisionGateway, raw_meta: str | bytes | None, file: Any,
                        ) -> tuple[VisionEvidence, bool, VisionDetectionEvent | None, VisionGatewayCommand | None]:
    """Run the gate, then store. Returns (evidence, duplicate, event, command).
    `file` is a Starlette UploadFile (anything with async read(n) and
    content_type). Raises EvidenceRejected; flushes, does not commit."""
    from app.schemas.vision import EvidenceMeta  # noqa: PLC0415

    meta_raw = parse_meta(raw_meta)
    check_blur(meta_raw)                                      # 2 — before anything else
    try:
        meta = EvidenceMeta.model_validate(meta_raw)
    except ValidationError as e:
        first = e.errors()[0] if e.errors() else {}
        loc = ".".join(str(x) for x in first.get("loc", ()))
        raise EvidenceRejected(422, f"meta.{loc}: {first.get('msg', 'invalid')}") from None
    if bool(meta.idempotencyKey) == bool(meta.commandId):
        raise EvidenceRejected(422, "Exactly one of idempotencyKey (event evidence) or commandId is required")
    if meta.idempotencyKey and meta.kind not in EVENT_KINDS:
        raise EvidenceRejected(422, f"Event evidence kind must be one of {', '.join(EVENT_KINDS)}")
    if meta.commandId and meta.kind not in COMMAND_EVIDENCE_KINDS:
        raise EvidenceRejected(422, f"Command evidence kind must be one of {', '.join(COMMAND_EVIDENCE_KINDS)}")

    mime = (getattr(file, "content_type", None) or "").split(";")[0].strip().lower()
    cls = media_class(meta.kind, mime)                       # 3a
    data = await file.read(LIMITS[cls] + 1)
    check_size(cls, len(data))                               # 3b
    sha = check_sha(data, meta.sha256)                       # 4

    event = command = None                                   # 5 — ownership
    if meta.idempotencyKey:
        event = await _find_event(db, meta.idempotencyKey)
        if event is None or event.gatewayId != gateway.id:
            raise EvidenceRejected(404, "No event with this idempotencyKey from this gateway (send the event first)")
        camera_id, plant_id = event.cameraId, event.plantId
    else:
        command = await db.get(VisionGatewayCommand, meta.commandId)
        if command is None or command.gatewayId != gateway.id:
            raise EvidenceRejected(404, "No command with this id for this gateway")
        if command.status not in COMMAND_OPEN:
            raise EvidenceRejected(409, f"Command is {command.status}; it no longer accepts evidence")
        camera_id, plant_id = command.cameraId, gateway.plantId

    existing = await _find_existing(db, event_id=event.id if event else None,
                                    command_id=command.id if command else None, kind=meta.kind, sha=sha)
    if existing is not None:
        return existing, True, event, command

    if not storage.is_storage_configured():
        raise EvidenceRejected(503, "Evidence storage is not configured on this server")
    eid = gen_id()
    captured = meta.capturedAt if meta.capturedAt.tzinfo else meta.capturedAt.replace(tzinfo=timezone.utc)
    path = storage_path(plant_id, camera_id, eid, meta.kind, EXT[mime], captured)
    await asyncio.to_thread(storage.upload_object, path, data, mime, face_blur=meta.blurModelVersion)
    row = VisionEvidence(
        id=eid, tenantId=TENANT_DEFAULT, plantId=plant_id, cameraId=camera_id,
        eventId=event.id if event else None, candidateId=event.candidateId if event else None,
        patrolRunId=command.patrolRunId if command else None, commandId=command.id if command else None,
        kind=meta.kind, storagePath=path, mimeType=mime, sha256=sha, bytes=len(data),
        width=meta.width, height=meta.height, confidence=meta.confidence,
        blurApplied=True, blurModelVersion=meta.blurModelVersion.strip()[:80], capturedAt=captured,
    )
    db.add(row)
    try:
        await db.flush()
    except Exception:
        # the row could not be written: don't leave an orphan blob behind
        try:
            await asyncio.to_thread(storage.delete_storage_object, path)
        except Exception as e:  # noqa: BLE001
            log.warning("vision evidence: orphan blob %s not removed: %s", path, e)
        raise
    return row, False, event, command


__all__ = [
    "MAX_URL_TTL_SEC", "LIMITS", "EvidenceRejected", "storage_path", "issue_url", "authorize",
    "parse_meta", "check_blur", "media_class", "check_size", "check_sha", "accept_upload",
]
