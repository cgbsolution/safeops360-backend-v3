"""Real-time escalation for safety-critical camera findings (ARCHITECTURE §7).

PERSON_DOWN and SMOKE_FIRE always escalate; VEHICLE_PERSON_PROXIMITY only at
HIGH (or above). On candidate creation — inline in the ingest transaction, so it
is not delayed by the review queue — level 0 is notified:

  level 0  the area's owner (Area.ownerUserId), else the active holders of the
           plant's first escalation role AT THAT PLANT;
  level n  the active holders of escalationRoles[n] at that plant.

"At that plant" means a PLANT-scoped UserRole whose scopeValue is the plant, or
an unscoped/department role held by a user whose primary plant it is. It never
falls back to holders elsewhere — services/erm_notifications._users_with_role
does, which is wrong for a plant-local camera alert (Phase 0 §12).

Channels: in-app Notification (+ email through create_notification when SMTP is
configured) and one critical Alert (dedupe `vision:esc:{candidateId}`) on the
Daily Brief feed. Nothing else — no SMS, no push, no third-party messaging.
The 60 s tick escalates one level when the ack window passes unacknowledged;
acknowledging the candidate or its Alert stops the ladder.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select

from app.models.vision import CANDIDATE_TERMINAL, VisionCandidate
from app.services.plant_clock import PLANT_TZ_LABEL, plant_time
from app.services.vision.templates import as_utc

log = logging.getLogger("safeops360.vision.escalation")

SUPPLEMENT_NOTICE = (
    "SafeOps Vision supplements and does not replace fire detection systems, emergency alarms "
    "or the site's emergency response."
)
ACTIVE_STATES = ("NOTIFIED", "ESCALATED")
NOTIFICATION_TYPE = "VISION_ESCALATION"


# ── pure rules ───────────────────────────────────────────────────────────────
def should_escalate(rule_code: str, rule_escalates: bool, severity: str | None) -> bool:
    if not rule_escalates:
        return False
    if rule_code == "VEHICLE_PERSON_PROXIMITY":
        return severity in ("HIGH", "CRITICAL")
    return True


def ack_window_passed(notified_at: datetime | None, ack_sec: int, now: datetime) -> bool:
    if notified_at is None:
        return True
    return as_utc(now) - as_utc(notified_at) >= timedelta(seconds=int(ack_sec))  # type: ignore[operator]


@dataclass(frozen=True)
class RoleHolding:
    user_id: str
    scope_type: str | None
    scope_value: str | None
    user_plant_id: str | None
    valid_from: datetime | None = None
    valid_to: datetime | None = None


def holders_at_plant(rows: list[RoleHolding], plant_id: str, now: datetime) -> list[str]:
    """User ids holding the role AT this plant (never across plants). Pure."""
    now = as_utc(now)  # type: ignore[assignment]
    out: list[str] = []
    for r in rows:
        if r.valid_from is not None and as_utc(r.valid_from) > now:  # type: ignore[operator]
            continue
        if r.valid_to is not None and as_utc(r.valid_to) <= now:  # type: ignore[operator]
            continue
        if (r.scope_type or "").upper() == "PLANT":
            here = r.scope_value == plant_id
        else:
            here = r.user_plant_id == plant_id
        if here and r.user_id not in out:
            out.append(r.user_id)
    return out


def level_plan(area_owner_id: str | None, roles: tuple[str, ...] | list[str],
               holders: dict[str, list[str]], start_level: int) -> tuple[int | None, list[str]]:
    """(level used, recipients) from `start_level`, walking up while a level has
    nobody. Level 0 is the area owner when one is set. Pure."""
    roles = list(roles)
    for level in range(max(0, start_level), len(roles)):
        if level == 0 and area_owner_id:
            return 0, [area_owner_id]
        who = holders.get(roles[level]) or []
        if who:
            return level, list(who)
    return None, []


# ── DB ───────────────────────────────────────────────────────────────────────
async def role_holdings(db: Any, role_code: str) -> list[RoleHolding]:
    from app.models.user import Role, User, UserRole  # noqa: PLC0415

    rows = (await db.execute(
        select(UserRole.userId, UserRole.scopeType, UserRole.scopeValue, User.plantId,
               UserRole.validFrom, UserRole.validTo)
        .join(Role, Role.id == UserRole.roleId).join(User, User.id == UserRole.userId)
        .where(Role.code == role_code, Role.isActive.is_(True))
    )).all()
    return [RoleHolding(r[0], r[1], r[2], r[3], r[4], r[5]) for r in rows]


async def recipients(db: Any, *, plant_id: str, area_id: str | None, roles: tuple[str, ...] | list[str],
                     start_level: int, now: datetime) -> tuple[int | None, list[str]]:
    from app.models.plant import Area  # noqa: PLC0415

    owner = None
    if start_level == 0 and area_id:
        area = await db.get(Area, area_id)
        owner = area.ownerUserId if area else None
    holders = {}
    for role in list(roles)[max(0, start_level):]:
        holders[role] = holders_at_plant(await role_holdings(db, role), plant_id, now)
    return level_plan(owner, roles, holders, start_level)


def _log(cand: VisionCandidate, entry: dict[str, Any], *, exhausted: bool | None = None) -> None:
    ctx = dict(cand.contextJson or {})
    esc = dict(ctx.get("escalation") or {})
    esc["log"] = [*(esc.get("log") or []), entry]
    if exhausted is not None:
        esc["exhausted"] = exhausted
    ctx["escalation"] = esc
    cand.contextJson = ctx  # reassign: in-place JSON edits are not change-tracked


def _deep_link(cand: VisionCandidate) -> str:
    return f"/vision/review?candidate={cand.id}"


async def _send(db: Any, cand: VisionCandidate, *, level: int, user_ids: list[str], rule_name: str,
                area_name: str | None, camera_name: str | None, roles: list[str], now: datetime,
                send_mail: bool) -> None:
    from app.services.alerts import AlertDraft, ImpactedEntity, materialise  # noqa: PLC0415
    from app.services.erm_notifications import create_notification  # noqa: PLC0415

    where = area_name or "the plant"
    title = f"Camera alert: {rule_name} — {where}"
    if level > 0:
        title = f"Escalated (level {level}): {rule_name} — {where}"
    body = (
        f"{cand.number}: {rule_name} seen by camera {camera_name or ''} in {where} at "
        f"{plant_time(cand.firstSeenAt):%H:%M} {PLANT_TZ_LABEL}. Open the finding to see the keyframe and acknowledge it. "  # type: ignore[union-attr]
        f"{SUPPLEMENT_NOTICE}"
    )
    for uid in user_ids:
        await create_notification(
            db, user_id=uid, type=NOTIFICATION_TYPE, title=title, body=body, severity="CRITICAL",
            entity_type="VisionCandidate", entity_id=cand.id, link_url=_deep_link(cand), send_mail=send_mail,
        )
    alert = await materialise(db, AlertDraft(
        severity="critical", title=title, body_text=body, dedupe_key=f"vision:esc:{cand.id}",
        site_id=cand.plantId,
        body_params={"escalated": level > 0, "level": level, "seriousPotential": True},
        impacted=[ImpactedEntity(type="VisionCandidate", id=cand.id, ref=cand.number, label=rule_name,
                                 href=_deep_link(cand))],
        deep_link=_deep_link(cand), audience_roles=roles[: level + 1],
    ))
    await db.flush()
    cand.alertId = alert.id
    _log(cand, {"level": level, "at": as_utc(now).isoformat(), "recipients": len(user_ids)})  # type: ignore[union-attr]


async def notify_initial(db: Any, cand: VisionCandidate, *, rule: Any, camera: Any, area_name: str | None,
                         eff: Any, now: datetime, send_mail: bool = True) -> int:
    """Level-0 notification + the critical Alert. Returns recipients notified."""
    roles = list(eff.escalation_roles)
    level, who = await recipients(db, plant_id=cand.plantId, area_id=cand.areaId, roles=roles, start_level=0, now=now)
    await _send(db, cand, level=level or 0, user_ids=who, rule_name=rule.name, area_name=area_name,
                camera_name=getattr(camera, "name", None), roles=roles, now=now, send_mail=send_mail)
    cand.escalationState = "NOTIFIED"
    cand.escalationLevel = level or 0
    cand.escalationNotifiedAt = as_utc(now)
    if level is None:
        _log(cand, {"note": "nobody holds an escalation role at this plant"}, exhausted=True)
    return len(who)


async def acknowledge(db: Any, cand: VisionCandidate, *, user_id: str, now: datetime | None = None) -> str:
    """Stop the ladder; mirror the ack onto the Alert. Idempotent."""
    from app.models.alerts import Alert  # noqa: PLC0415

    now = as_utc(now) or datetime.now(timezone.utc)
    if cand.escalationState == "ACKNOWLEDGED":
        return cand.escalationState
    cand.escalationState = "ACKNOWLEDGED"
    cand.escalationAckAt = now
    cand.escalationAckById = user_id
    if cand.alertId:
        alert = await db.get(Alert, cand.alertId)
        if alert is not None and alert.status in ("new", "muted"):
            alert.status, alert.ackBy, alert.ackAt = "acknowledged", user_id, now
    _log(cand, {"ack": user_id, "at": now.isoformat()})
    return cand.escalationState


async def tick(db: Any, now: datetime | None = None, *, limit: int = 200) -> dict[str, Any]:
    """Escalate unacknowledged findings one level per expired ack window."""
    from app.models.alerts import Alert  # noqa: PLC0415
    from app.models.plant import Area  # noqa: PLC0415
    from app.models.vision import VisionCamera, VisionRuleDef  # noqa: PLC0415
    from app.services.vision import settings as vsettings  # noqa: PLC0415

    now = as_utc(now) or datetime.now(timezone.utc)
    rows = list((await db.execute(
        select(VisionCandidate).where(VisionCandidate.escalationState.in_(ACTIVE_STATES))
        .order_by(VisionCandidate.escalationNotifiedAt).limit(limit)
    )).scalars().all())
    acked = escalated = exhausted = 0
    for c in rows:
        alert = await db.get(Alert, c.alertId) if c.alertId else None
        if alert is not None and alert.ackAt is not None:
            c.escalationState, c.escalationAckAt, c.escalationAckById = "ACKNOWLEDGED", alert.ackAt, alert.ackBy
            acked += 1
            continue
        if c.status in CANDIDATE_TERMINAL and c.reviewedById:
            await acknowledge(db, c, user_id=c.reviewedById, now=now)
            acked += 1
            continue
        if (c.contextJson or {}).get("escalation", {}).get("exhausted"):
            continue
        eff = await vsettings.for_plant(db, c.plantId)
        if not ack_window_passed(c.escalationNotifiedAt, eff.escalation_ack_sec, now):
            continue
        roles = list(eff.escalation_roles)
        level, who = await recipients(db, plant_id=c.plantId, area_id=c.areaId, roles=roles,
                                      start_level=int(c.escalationLevel or 0) + 1, now=now)
        if level is None:
            _log(c, {"at": now.isoformat(), "note": "no higher escalation level at this plant"}, exhausted=True)
            exhausted += 1
            continue
        rule = await db.get(VisionRuleDef, c.ruleCode)
        camera = await db.get(VisionCamera, c.cameraId)
        area = await db.get(Area, c.areaId) if c.areaId else None
        await _send(db, c, level=level, user_ids=who, rule_name=rule.name if rule else c.ruleCode,
                    area_name=area.name if area else None, camera_name=camera.name if camera else None,
                    roles=roles, now=now, send_mail=True)
        c.escalationState, c.escalationLevel, c.escalationNotifiedAt = "ESCALATED", level, now
        escalated += 1
    await db.flush()
    return {"checked": len(rows), "acknowledged": acked, "escalated": escalated, "exhausted": exhausted}


__all__ = [
    "ACTIVE_STATES", "RoleHolding", "SUPPLEMENT_NOTICE", "ack_window_passed", "acknowledge", "holders_at_plant",
    "level_plan", "notify_initial", "recipients", "role_holdings", "should_escalate", "tick",
]
