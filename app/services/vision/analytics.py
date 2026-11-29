"""Vision overview tiles, shift × hour heatmap and camera coverage.

Overview (ARCHITECTURE §5; top-level keys are the frontend's VisionOverview) —
every number is a plain COUNT over the scoped tables, so a direct SQL count
reproduces it exactly:
  gateways         VisionGateway by status;
  cameras          active VisionCamera, ONLINE vs total;
  fps              mean achievedFps over ONLINE cameras vs mean sampleFps over active ones;
  pendingReview    status ∈ {PENDING_ENRICHMENT, PENDING_REVIEW}, aged by createdAt
                   (time in the queue): <1 h, 1–4 h, 4–24 h, >24 h;
  acceptedToday    status ∈ {ACCEPTED, AUTO_ACCEPTED} with reviewedAt ≥ plant-local midnight,
                   by rule and by area;
  activeEscalations escalationState ∈ {NOTIFIED, ESCALATED};
  autoPromote      enabled VisionRuleBinding by autoPromoteState.
Each tile carries the `href` of the list it summarises.

Heatmap: candidates (excluding MERGED and context-suppressed) by plant-local
shift × hour. Shift windows come from the SHIFT masters (A 06-14, B 14-22,
C 22-06, G 09-17); on overlap the most recently started shift wins, the same rule
as the PTW Control Center (services/ptw_ops/shifts.py).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode

from sqlalchemy import func, select

from app.models.vision import (
    VisionCamera,
    VisionCameraCoverage,
    VisionCandidate,
    VisionGateway,
    VisionRuleBinding,
    VisionRuleDef,
)
from app.services.vision.templates import as_utc, local_tz

PENDING = ("PENDING_ENRICHMENT", "PENDING_REVIEW")
ACCEPTED = ("ACCEPTED", "AUTO_ACCEPTED")
AGE_BUCKETS: tuple[tuple[str, str, int, int | None], ...] = (
    ("lt1h", "<1 h", 0, 1), ("1to4h", "1–4 h", 1, 4), ("4to24h", "4–24 h", 4, 24), ("gt24h", ">24 h", 24, None),
)


# ── pure helpers ─────────────────────────────────────────────────────────────
def href(path: str, **params: Any) -> str:
    q = {k: v for k, v in params.items() if v not in (None, "", [])}
    return f"{path}?{urlencode(q)}" if q else path


def age_bucket(created_at: datetime, now: datetime) -> str:
    hours = (as_utc(now) - as_utc(created_at)).total_seconds() / 3600  # type: ignore[operator]
    for key, _label, lo, hi in AGE_BUCKETS:
        if hours >= lo and (hi is None or hours < hi):
            return key
    return "lt1h"  # a clock-skewed future createdAt is brand new


def age_bounds(bucket: str, now: datetime) -> tuple[datetime | None, datetime | None]:
    """createdAt bounds (exclusive-low, inclusive-high in age) for a bucket:
    (created_after, created_at_or_before)."""
    for key, _label, lo, hi in AGE_BUCKETS:
        if key == bucket:
            now = as_utc(now)  # type: ignore[assignment]
            after = now - timedelta(hours=hi) if hi is not None else None
            before = now - timedelta(hours=lo)
            return after, before
    raise ValueError(f"age must be one of {', '.join(b[0] for b in AGE_BUCKETS)}")


def shift_for_hour(hour: int, shifts: list[dict[str, Any]]) -> str | None:
    """Shift containing local `hour`; on overlap the most recently started wins."""
    best: tuple[int, str] | None = None
    for s in shifts:
        sh, eh = int(s["startHour"]) % 24, int(s["endHour"]) % 24
        length = (eh - sh) % 24 or 24
        since = (hour - sh) % 24
        if since < length and (best is None or since < best[0]):
            best = (since, s["code"])
    return best[1] if best else None


def heatmap_cells(times: list[tuple[datetime, bool]], shifts: list[dict[str, Any]], tz_name: str) -> dict[str, Any]:
    """`times` = [(firstSeenAt, accepted?)] → shift × hour counts. Pure."""
    tz = local_tz(tz_name)
    counts: Counter = Counter()
    accepted: Counter = Counter()
    for t, acc in times:
        h = as_utc(t).astimezone(tz).hour  # type: ignore[union-attr]
        key = (shift_for_hour(h, shifts) or "—", h)
        counts[key] += 1
        if acc:
            accepted[key] += 1
    codes = [s["code"] for s in sorted(shifts, key=lambda s: int(s["startHour"]))]
    if any(k[0] == "—" for k in counts):
        codes.append("—")
    cells = [{"shift": c, "hour": h, "count": counts[(c, h)], "accepted": accepted[(c, h)]}
             for c in codes for h in range(24) if counts[(c, h)]]
    return {
        "shifts": [{"code": s["code"], "label": s.get("label") or s["code"], "startHour": int(s["startHour"]),
                    "endHour": int(s["endHour"])} for s in sorted(shifts, key=lambda s: int(s["startHour"]))],
        "hours": list(range(24)), "cells": cells, "total": sum(counts.values()),
        "byShift": {c: sum(v for (cc, _h), v in counts.items() if cc == c) for c in codes},
    }


def plant_midnight(now: datetime, tz_name: str) -> datetime:
    tz = local_tz(tz_name)
    local = as_utc(now).astimezone(tz)  # type: ignore[union-attr]
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


# ── DB ───────────────────────────────────────────────────────────────────────
async def overview(db: Any, *, scope: Any, plant_id: str | None, now: datetime | None = None,
                   tz_name: str = "Asia/Kolkata") -> dict[str, Any]:
    from app.models.plant import Area  # noqa: PLC0415

    now = as_utc(now) or datetime.now(timezone.utc)

    def scoped(stmt: Any, model: Any) -> Any:
        stmt = scope.apply(stmt, model)
        return stmt.where(model.plantId == plant_id) if plant_id else stmt

    gw = dict((await db.execute(
        scoped(select(VisionGateway.status, func.count()).group_by(VisionGateway.status), VisionGateway)
    )).all())
    cam_rows = (await db.execute(scoped(
        select(VisionCamera.status, VisionCamera.achievedFps, VisionCamera.sampleFps)
        .where(VisionCamera.active.is_(True)), VisionCamera))).all()
    online = [r for r in cam_rows if r[0] == "ONLINE"]
    achieved = [float(r[1]) for r in online if r[1] is not None]
    target = [float(r[2]) for r in cam_rows if r[2] is not None]
    below = sum(1 for r in online if r[1] is not None and r[2] is not None and float(r[1]) < 0.9 * float(r[2]))

    pend = (await db.execute(scoped(
        select(VisionCandidate.createdAt).where(VisionCandidate.status.in_(PENDING)), VisionCandidate))).scalars().all()
    ages = Counter(age_bucket(c, now) for c in pend)

    midnight = plant_midnight(now, tz_name)
    acc_rows = (await db.execute(scoped(
        select(VisionCandidate.ruleCode, VisionCandidate.areaId)
        .where(VisionCandidate.status.in_(ACCEPTED), VisionCandidate.reviewedAt >= midnight), VisionCandidate))).all()
    by_rule = Counter(r[0] for r in acc_rows)
    by_area = Counter(r[1] for r in acc_rows)
    rule_names = {r.code: r.name for r in (await db.execute(select(VisionRuleDef))).scalars()}
    area_ids = [a for a in by_area if a]
    areas = {a.id: a.name for a in (await db.execute(select(Area).where(Area.id.in_(area_ids)))).scalars()} if area_ids else {}

    esc = (await db.execute(scoped(
        select(VisionCandidate.id, VisionCandidate.number, VisionCandidate.ruleCode, VisionCandidate.severity,
               VisionCandidate.escalationState, VisionCandidate.escalationLevel, VisionCandidate.escalationNotifiedAt,
               VisionCandidate.areaId, VisionCandidate.cameraId)
        .where(VisionCandidate.escalationState.in_(("NOTIFIED", "ESCALATED")))
        .order_by(VisionCandidate.escalationNotifiedAt.desc()), VisionCandidate))).all()
    esc_areas = sorted({r[7] for r in esc[:10] if r[7]} - set(areas))
    if esc_areas:
        areas.update({a.id: a.name for a in (await db.execute(select(Area).where(Area.id.in_(esc_areas)))).scalars()})
    esc_cams = sorted({r[8] for r in esc[:10]})
    cam_names = {c.id: c.name for c in (await db.execute(select(VisionCamera).where(VisionCamera.id.in_(esc_cams))))
                 .scalars()} if esc_cams else {}
    ap = dict((await db.execute(scoped(
        select(VisionRuleBinding.autoPromoteState, func.count()).where(VisionRuleBinding.enabled.is_(True))
        .group_by(VisionRuleBinding.autoPromoteState), VisionRuleBinding))).all())

    p = {"plantId": plant_id}
    today = midnight.isoformat()
    acc_status = "ACCEPTED,AUTO_ACCEPTED"
    return {
        "plantId": plant_id, "generatedAt": now.isoformat(), "todayFrom": today,
        "gateways": {
            "byStatus": {s: int(gw.get(s, 0)) for s in ("ONLINE", "DEGRADED", "OFFLINE", "PENDING_ENROLMENT", "REVOKED")},
            "total": int(sum(gw.values())), "href": href("/vision/gateways", **p),
        },
        "cameras": {"online": len(online), "total": len(cam_rows), "href": href("/vision/cameras", **p, status="ONLINE")},
        "fps": {"achieved": round(sum(achieved) / len(achieved), 2) if achieved else None,
                "target": round(sum(target) / len(target), 2) if target else None,
                "camerasBelowTarget": below, "href": href("/vision/cameras", **p)},
        "pendingReview": {
            "total": len(pend), "href": href("/vision/review", **p, view="pending"),
            "buckets": [{"key": key, "label": label, "count": int(ages.get(key, 0)),
                         "href": href("/vision/review", **p, view="pending", age=key)}
                        for key, label, _lo, _hi in AGE_BUCKETS],
        },
        "acceptedToday": {
            "total": len(acc_rows), "href": href("/vision/review", **p, status=acc_status, reviewedFrom=today),
            "byRule": [{"key": k, "label": rule_names.get(k, k), "count": v,
                        "href": href("/vision/review", **p, status=acc_status, ruleCode=k, reviewedFrom=today)}
                       for k, v in by_rule.most_common()],
            "byArea": [{"key": k, "label": areas.get(k or "", "Unassigned area"), "count": v,
                        "href": href("/vision/review", **p, status=acc_status, areaId=k, reviewedFrom=today)}
                       for k, v in by_area.most_common()],
        },
        "escalations": {
            "active": len(esc), "href": href("/vision/review", **p, flag="ESCALATION_ACTIVE"),
            "items": [{"candidateId": r[0], "number": r[1], "ruleCode": r[2], "ruleName": rule_names.get(r[2], r[2]),
                       "areaName": areas.get(r[7] or ""), "cameraName": cam_names.get(r[8]), "severity": r[3],
                       "escalationState": r[4], "escalationLevel": r[5],
                       "notifiedAt": as_utc(r[6]).isoformat() if r[6] else None,  # type: ignore[union-attr]
                       "href": f"/vision/review?candidate={r[0]}"} for r in esc[:10]],
        },
        "autoPromote": {
            "byState": {s: int(ap.get(s, 0)) for s in ("OFF", "ELIGIBLE", "ON", "SUSPENDED")},
            "href": href("/vision/performance", **p),
        },
    }


async def heatmap(db: Any, *, scope: Any, plant_id: str | None, date_from: datetime | None, date_to: datetime | None,
                  tz_name: str, now: datetime | None = None) -> dict[str, Any]:
    from app.services.ptw_cc import load_shifts  # noqa: PLC0415

    now = as_utc(now) or datetime.now(timezone.utc)
    start, end = as_utc(date_from) or now - timedelta(days=30), as_utc(date_to) or now
    q = scope.apply(select(VisionCandidate.firstSeenAt, VisionCandidate.status), VisionCandidate).where(
        VisionCandidate.firstSeenAt >= start, VisionCandidate.firstSeenAt <= end,
        VisionCandidate.status != "MERGED", VisionCandidate.suppressedByContext.is_(False),
    )
    if plant_id:
        q = q.where(VisionCandidate.plantId == plant_id)
    rows = (await db.execute(q.limit(100_000))).all()
    out = heatmap_cells([(r[0], r[1] in ACCEPTED) for r in rows], await load_shifts(db), tz_name)
    out.update({"from": start.isoformat(), "to": end.isoformat(), "timezone": tz_name})
    return out


async def coverage(db: Any, *, scope: Any, plant_id: str | None, date_from: datetime | None,
                   date_to: datetime | None, now: datetime | None = None) -> dict[str, Any]:
    from app.models.plant import Area  # noqa: PLC0415

    now = as_utc(now) or datetime.now(timezone.utc)
    start, end = (as_utc(date_from) or now - timedelta(days=30)).date(), (as_utc(date_to) or now).date()
    q = scope.apply(
        select(VisionCameraCoverage.cameraId, VisionCameraCoverage.areaId, VisionCameraCoverage.day,
               VisionCameraCoverage.onlineSeconds), VisionCameraCoverage,
    ).where(VisionCameraCoverage.day >= start, VisionCameraCoverage.day <= end)
    if plant_id:
        q = q.where(VisionCameraCoverage.plantId == plant_id)
    rows = (await db.execute(q)).all()
    per_cam: dict[str, float] = defaultdict(float)
    per_area: dict[str, float] = defaultdict(float)
    per_day: dict[str, float] = defaultdict(float)
    for cam, area, day, secs in rows:
        h = int(secs or 0) / 3600
        per_cam[cam] += h
        per_area[area] += h
        per_day[day.isoformat()] += h
    cams = {c.id: c.name for c in (await db.execute(select(VisionCamera).where(VisionCamera.id.in_(list(per_cam)))))
            .scalars()} if per_cam else {}
    areas = {a.id: a.name for a in (await db.execute(select(Area).where(Area.id.in_(list(per_area))))).scalars()} \
        if per_area else {}
    cam_area: dict[str, str] = {}
    for cam, area, _day, _secs in rows:
        cam_area[cam] = area
    return {
        "from": start.isoformat(), "to": end.isoformat(),
        "totalHours": round(sum(per_cam.values()), 2),
        "items": [{"cameraId": k, "cameraName": cams.get(k), "areaId": cam_area.get(k),
                   "areaName": areas.get(cam_area.get(k, "")), "hours": round(v, 2),
                   "onlineSeconds": int(round(v * 3600))}
                  for k, v in sorted(per_cam.items(), key=lambda kv: -kv[1])],
        "byCamera": [{"cameraId": k, "cameraName": cams.get(k), "hours": round(v, 2)}
                     for k, v in sorted(per_cam.items(), key=lambda kv: -kv[1])],
        "byArea": [{"areaId": k, "areaName": areas.get(k), "hours": round(v, 2)}
                   for k, v in sorted(per_area.items(), key=lambda kv: -kv[1])],
        "byDay": [{"day": k, "hours": round(v, 2)} for k, v in sorted(per_day.items())],
    }


__all__ = ["AGE_BUCKETS", "age_bounds", "age_bucket", "coverage", "heatmap", "heatmap_cells", "href", "overview",
           "plant_midnight", "shift_for_hour"]
