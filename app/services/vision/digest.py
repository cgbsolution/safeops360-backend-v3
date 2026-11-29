"""Daily Brief cards for SafeOps Vision (ARCHITECTURE §8 `vision_daily_digest`).

The Daily Brief's only pluggable surface is the Alert feed (Phase 0 D12), so
Vision contributes Alert cards through `alerts.materialise(AlertDraft)`. The job
runs every 15 min and fires once per plant per day inside the 06:00–06:29
plant-local window; the per-day dedupe key makes a second firing a no-op.

Cards (only the ones that have something to say):
  • camera observations accepted overnight (since 18:00 local yesterday), by severity;
  • the review backlog — pending count and the oldest item's age;
  • cameras offline;
  • auto-promote suspensions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select

from app.models.vision import VisionCamera, VisionCandidate, VisionPlantSettings, VisionRuleBinding
from app.services.vision.templates import SEVERITY_ORDER, as_utc, local_tz

WINDOW_START = (6, 0)
WINDOW_MINUTES = 30
AUDIENCE = ["SAFETY_OFFICER", "PLANT_HSE_HEAD", "HSE_MANAGER", "PLANT_HEAD"]


@dataclass
class PlantStats:
    plant_id: str
    plant_label: str
    accepted_by_severity: dict[str, int] = field(default_factory=dict)
    pending: int = 0
    oldest_pending_hours: float | None = None
    cameras_offline: list[str] = field(default_factory=list)
    suspended: list[str] = field(default_factory=list)


def in_window(now: datetime, tz_name: str) -> bool:
    local = as_utc(now).astimezone(local_tz(tz_name))  # type: ignore[union-attr]
    start = local.replace(hour=WINDOW_START[0], minute=WINDOW_START[1], second=0, microsecond=0)
    return start <= local < start + timedelta(minutes=WINDOW_MINUTES)


def local_day(now: datetime, tz_name: str) -> str:
    return as_utc(now).astimezone(local_tz(tz_name)).date().isoformat()  # type: ignore[union-attr]


def build_cards(s: PlantStats, day: str) -> list[Any]:
    """AlertDrafts for one plant-day. Pure."""
    from app.services.alerts import AlertDraft  # noqa: PLC0415

    cards = []
    base = f"vision:digest:{s.plant_id}:{day}"
    n_acc = sum(s.accepted_by_severity.values())
    if n_acc:
        parts = [f"{s.accepted_by_severity[k]} {k.lower()}" for k in reversed(SEVERITY_ORDER)
                 if s.accepted_by_severity.get(k)]
        serious = bool(s.accepted_by_severity.get("HIGH") or s.accepted_by_severity.get("CRITICAL"))
        cards.append(AlertDraft(
            severity="attention" if serious else "info",
            title=f"{n_acc} camera observation{'s' if n_acc != 1 else ''} accepted overnight — {s.plant_label}",
            body_text=f"Accepted from SafeOps Vision since 18:00 yesterday: {', '.join(parts)}. "
                      "They are in the observation register with their keyframes attached.",
            dedupe_key=f"{base}:accepted", site_id=s.plant_id, deep_link="/observations?source=CCTV_AI",
            body_params={"seriousPotential": serious, "clusterSize": n_acc}, audience_roles=AUDIENCE,
        ))
    if s.pending:
        old = s.oldest_pending_hours or 0
        cards.append(AlertDraft(
            severity="attention" if old >= 24 else "info",
            title=f"{s.pending} camera finding{'s' if s.pending != 1 else ''} awaiting review — {s.plant_label}",
            body_text=f"The oldest has waited {old:.0f} h. Unreviewed findings are neither observations nor "
                      "rejections yet — nothing is recorded until someone decides.",
            dedupe_key=f"{base}:pending", site_id=s.plant_id, deep_link=f"/vision/review?plantId={s.plant_id}&view=pending",
            body_params={"overdueDays": round(old / 24, 1), "clusterSize": s.pending}, audience_roles=AUDIENCE,
        ))
    if s.cameras_offline:
        names = ", ".join(s.cameras_offline[:5]) + (" …" if len(s.cameras_offline) > 5 else "")
        cards.append(AlertDraft(
            severity="attention",
            title=f"{len(s.cameras_offline)} camera{'s' if len(s.cameras_offline) != 1 else ''} offline — {s.plant_label}",
            body_text=f"No camera findings can come from: {names}. Coverage hours for these cameras stop accruing.",
            dedupe_key=f"{base}:offline", site_id=s.plant_id, deep_link=f"/vision/cameras?plantId={s.plant_id}&status=OFFLINE",
            body_params={"clusterSize": len(s.cameras_offline)}, audience_roles=AUDIENCE,
        ))
    if s.suspended:
        cards.append(AlertDraft(
            severity="attention",
            title=f"Auto-promotion suspended on {len(s.suspended)} rule binding{'s' if len(s.suspended) != 1 else ''} "
                  f"— {s.plant_label}",
            body_text=f"Spot-check precision fell below its threshold ({', '.join(sorted(set(s.suspended)))}). Those "
                      "findings now go to the review queue until an admin resumes auto-promotion.",
            dedupe_key=f"{base}:suspended", site_id=s.plant_id, deep_link=f"/vision/performance?plantId={s.plant_id}",
            body_params={"clusterSize": len(s.suspended)}, audience_roles=AUDIENCE,
        ))
    return cards


async def _stats(db: Any, plant_id: str, label: str, now: datetime, tz_name: str) -> PlantStats:
    tz = local_tz(tz_name)
    local = as_utc(now).astimezone(tz)  # type: ignore[union-attr]
    since = (local - timedelta(days=1)).replace(hour=18, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    s = PlantStats(plant_id=plant_id, plant_label=label)
    for sev, n in (await db.execute(
        select(VisionCandidate.severity, func.count()).where(
            VisionCandidate.plantId == plant_id, VisionCandidate.status.in_(("ACCEPTED", "AUTO_ACCEPTED")),
            VisionCandidate.reviewedAt >= since).group_by(VisionCandidate.severity)
    )).all():
        s.accepted_by_severity[sev] = int(n)
    pend = (await db.execute(
        select(func.count(), func.min(VisionCandidate.createdAt)).where(
            VisionCandidate.plantId == plant_id,
            VisionCandidate.status.in_(("PENDING_ENRICHMENT", "PENDING_REVIEW")))
    )).first()
    s.pending = int(pend[0] or 0) if pend else 0
    if pend and pend[1]:
        s.oldest_pending_hours = (as_utc(now) - as_utc(pend[1])).total_seconds() / 3600  # type: ignore[operator]
    s.cameras_offline = list((await db.execute(
        select(VisionCamera.name).where(VisionCamera.plantId == plant_id, VisionCamera.active.is_(True),
                                        VisionCamera.status.in_(("OFFLINE", "ERROR")))
    )).scalars().all())
    s.suspended = list((await db.execute(
        select(VisionRuleBinding.ruleCode).where(VisionRuleBinding.plantId == plant_id,
                                                 VisionRuleBinding.autoPromoteState == "SUSPENDED")
    )).scalars().all())
    return s


async def run(db: Any, now: datetime | None = None, *, force: bool = False) -> dict[str, Any]:
    from app.models.alerts import Alert  # noqa: PLC0415
    from app.models.plant import Plant  # noqa: PLC0415
    from app.services.alerts import materialise  # noqa: PLC0415
    from app.services.vision import settings as vsettings  # noqa: PLC0415

    now = as_utc(now) or datetime.now(timezone.utc)
    plants = (await db.execute(
        select(VisionPlantSettings.plantId, Plant.code, Plant.name)
        .join(Plant, Plant.id == VisionPlantSettings.plantId).where(VisionPlantSettings.enabled.is_(True))
    )).all()
    fired = skipped = cards = 0
    for plant_id, code, name in plants:
        eff = await vsettings.for_plant(db, plant_id)
        if not force and not in_window(now, eff.timezone):
            skipped += 1
            continue
        day = local_day(now, eff.timezone)
        marker = f"vision:digest:{plant_id}:{day}"
        exists = (await db.execute(
            select(Alert.id).where(Alert.dedupeKey.like(f"{marker}:%"), Alert.isDeleted.is_(False)).limit(1)
        )).first()
        if exists:
            skipped += 1
            continue
        stats = await _stats(db, plant_id, f"{code} — {name}" if code else name, now, eff.timezone)
        for card in build_cards(stats, day):
            await materialise(db, card)
            cards += 1
        fired += 1
    await db.flush()
    return {"plants": len(plants), "fired": fired, "skipped": skipped, "cards": cards}


__all__ = ["PlantStats", "build_cards", "in_window", "local_day", "run"]
