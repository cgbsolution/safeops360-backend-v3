"""COCO JSON export of reviewed keyframes (BRIEF §15: "build an export").

Opt-in only: the router requires VISION_PRIVACY.ADMIN and
`VisionSettings.datasetExportEnabled`. Images are the BLURRED keyframes of
accepted and rejected candidates; each carries a short-lived signed URL issued
through `evidence.issue_url` (core), which writes a VisionClipAccessLog row per
URL — so every exported image is in the access log. No person identity, track
id or reviewer is exported: labels are the rule, the decision and the reject
reason only.

Annotation boxes come from the event payload `bbox` ([x1, y1, x2, y2] normalised)
of the event the keyframe belongs to, scaled to the image size; COCO bbox is
[x, y, width, height] in pixels.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select

from app.models.vision import VisionCandidate, VisionDetectionEvent, VisionEvidence, VisionRuleDef
from app.services.vision.templates import as_utc

MAX_IMAGES = 500
URL_TTL_SEC = 300


def coco_bbox(bbox: Any, width: int | None, height: int | None) -> list[float] | None:
    """[x1,y1,x2,y2] normalised → COCO [x, y, w, h] pixels. Pure."""
    if not (isinstance(bbox, (list, tuple)) and len(bbox) == 4 and width and height):
        return None
    try:
        x1, y1, x2, y2 = (float(v) for v in bbox)
    except (TypeError, ValueError):
        return None
    x1, x2 = sorted((max(0.0, min(1.0, x1)), max(0.0, min(1.0, x2))))
    y1, y2 = sorted((max(0.0, min(1.0, y1)), max(0.0, min(1.0, y2))))
    w, h = (x2 - x1) * width, (y2 - y1) * height
    if w <= 0 or h <= 0:
        return None
    return [round(x1 * width, 1), round(y1 * height, 1), round(w, 1), round(h, 1)]


def build_coco(items: list[dict[str, Any]], *, rule_codes: list[str], generated_at: datetime) -> dict[str, Any]:
    """items: [{evidenceId, url, expiresAt, width, height, capturedAt, ruleCode, decision, rejectReason,
    candidateNumber, bbox}] → a COCO dataset dict. Pure."""
    cats = {code: i + 1 for i, code in enumerate(sorted(set(rule_codes)))}
    images, anns = [], []
    for n, it in enumerate(items, start=1):
        images.append({
            "id": n, "file_name": f"{it['candidateNumber']}-{it['evidenceId']}.jpg",
            "width": it.get("width"), "height": it.get("height"), "coco_url": it["url"],
            "url_expires_at": it["expiresAt"], "date_captured": it.get("capturedAt"),
            "vision": {"candidate": it["candidateNumber"], "ruleCode": it["ruleCode"], "label": it["decision"],
                       "rejectReason": it.get("rejectReason")},
        })
        box = coco_bbox(it.get("bbox"), it.get("width"), it.get("height"))
        if box and it["decision"] == "ACCEPTED" and it["ruleCode"] in cats:
            anns.append({"id": len(anns) + 1, "image_id": n, "category_id": cats[it["ruleCode"]], "bbox": box,
                         "area": round(box[2] * box[3], 1), "iscrowd": 0})
    return {
        "info": {"description": "SafeOps Vision reviewed keyframes (faces blurred on site)", "version": "1",
                 "date_created": generated_at.isoformat(),
                 "note": "Image URLs expire after 5 minutes; every URL issued is in the Vision access log."},
        "licenses": [], "images": images, "annotations": anns,
        "categories": [{"id": i, "name": code, "supercategory": "vision_rule"} for code, i in cats.items()],
    }


async def export(db: Any, *, scope: Any, user_id: str, plant_id: str | None, date_from: datetime | None,
                 date_to: datetime | None, ip: str | None = None, user_agent: str | None = None,
                 now: datetime | None = None) -> dict[str, Any]:
    from app.services.vision import evidence as evidence_svc  # noqa: PLC0415 — core's module

    now = as_utc(now) or datetime.now(timezone.utc)
    start, end = as_utc(date_from) or now - timedelta(days=30), as_utc(date_to) or now
    q = scope.apply(
        select(VisionCandidate, VisionEvidence)
        .join(VisionEvidence, VisionEvidence.id == VisionCandidate.primaryEvidenceId), VisionCandidate,
    ).where(VisionCandidate.status.in_(("ACCEPTED", "AUTO_ACCEPTED", "REJECTED")),
            VisionCandidate.firstSeenAt >= start, VisionCandidate.firstSeenAt <= end,
            VisionEvidence.deletedAt.is_(None))
    if plant_id:
        q = q.where(VisionCandidate.plantId == plant_id)
    rows = (await db.execute(q.order_by(VisionCandidate.firstSeenAt).limit(MAX_IMAGES))).all()
    items = []
    for cand, ev in rows:
        bbox = None
        if ev.eventId:
            event = await db.get(VisionDetectionEvent, ev.eventId)
            bbox = ((event.payloadJson or {}).get("bbox")) if event else None
        url, expires = await evidence_svc.issue_url(db, user_id=user_id, evidence=ev, action="DOWNLOAD", ip=ip,
                                                    user_agent=user_agent, expires_in=URL_TTL_SEC)
        items.append({
            "evidenceId": ev.id, "url": url, "expiresAt": as_utc(expires).isoformat(),  # type: ignore[union-attr]
            "width": ev.width, "height": ev.height,
            "capturedAt": as_utc(ev.capturedAt).isoformat() if ev.capturedAt else None,  # type: ignore[union-attr]
            "ruleCode": cand.ruleCode, "decision": "REJECTED" if cand.status == "REJECTED" else "ACCEPTED",
            "rejectReason": cand.suppressionReason if cand.suppressedByContext else None,
            "candidateNumber": cand.number, "bbox": bbox,
        })
    reasons = await _reject_reasons(db, [c.id for c, _ in rows if c.status == "REJECTED"])
    for it, (cand, _ev) in zip(items, rows, strict=True):
        if cand.status == "REJECTED" and not it["rejectReason"]:
            it["rejectReason"] = reasons.get(cand.id)
    rule_codes = [r.code for r in (await db.execute(select(VisionRuleDef))).scalars()]
    out = build_coco(items, rule_codes=rule_codes, generated_at=now)
    out["truncated"] = len(rows) >= MAX_IMAGES
    return out


async def _reject_reasons(db: Any, ids: list[str]) -> dict[str, str]:
    from app.models.vision import VisionReview  # noqa: PLC0415

    if not ids:
        return {}
    out: dict[str, str] = {}
    for cid, reason in (await db.execute(
        select(VisionReview.candidateId, VisionReview.rejectReason)
        .where(VisionReview.candidateId.in_(ids), VisionReview.rejectReason.is_not(None))
        .order_by(VisionReview.decidedAt)
    )).all():
        out[cid] = reason
    return out


__all__ = ["MAX_IMAGES", "build_coco", "coco_bbox", "export"]
