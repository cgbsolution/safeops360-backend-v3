"""Rule performance: precision, the auto-promote state machine, the daily rollup
and the Rule Performance matrix (ARCHITECTURE §7 "Auto-promote state").

Precision (per camera × rule, rolling 30 days of review decisions):

    precision = accepted ÷ (accepted + rejected-for-a-detection-error)

  • accepted: a human ACCEPT / ACCEPT_EDITED, or a spot-check CONFIRM;
  • rejected: REJECT for FALSE_DETECTION, WRONG_CLASS, OUTSIDE_ZONE, POOR_IMAGE,
    NOT_A_SAFETY_ISSUE or OTHER, or a spot-check OVERTURN;
  • excluded: AUTHORISED_ACTIVITY and DUPLICATE (the detector was right — the
    activity was permitted, or already reported), system suppression, merges,
    and auto-acceptances that were not spot-checked (no human looked).
  "Reviewed" is the precision denominator, so `reviewed ≥ minReviews` and the
  precision are measured on the same sample. Cells with n < 20 are "insufficient".

State (per binding; recomputed after every review and by the daily rollup):
  OFF        rule not eligible, or the thresholds are not met;
  ELIGIBLE   thresholds met (reviewed ≥ minReviews, precision ≥ threshold) but the
             binding's autoPromoteEnabled flag is off;
  ON         thresholds met and the flag on — candidates on this binding are
             auto-accepted at close-out;
  SUSPENDED  spot-check precision (≥ 10 checks since the state last changed) fell
             below threshold − 0.05. Sticky: only an admin RESUME clears it.
"""

from __future__ import annotations

import logging
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select

from app.models.vision import (
    VisionCamera,
    VisionCandidate,
    VisionReview,
    VisionRuleBinding,
    VisionRuleDef,
    VisionRulePerformance,
)
from app.services.vision.templates import as_utc

log = logging.getLogger("safeops360.vision.performance")

PRECISION_REJECT_REASONS = frozenset({
    "FALSE_DETECTION", "WRONG_CLASS", "OUTSIDE_ZONE", "POOR_IMAGE", "NOT_A_SAFETY_ISSUE", "OTHER",
})
EXCLUDED_REJECT_REASONS = frozenset({"AUTHORISED_ACTIVITY", "DUPLICATE"})
ROLLING_DAYS = 30
INSUFFICIENT_BELOW = 20
SPOT_MIN = 10
SUSPEND_MARGIN = 0.05
STATE_RANK = {"SUSPENDED": 3, "ON": 2, "ELIGIBLE": 1, "OFF": 0}


@dataclass(frozen=True)
class ReviewLite:
    decision: str
    reject_reason: str | None = None
    is_system: bool = False
    decided_at: datetime | None = None
    review_ms: int | None = None


@dataclass
class Tally:
    accepted: int = 0
    rejected: int = 0
    excluded: int = 0
    auto_accepted: int = 0
    suppressed: int = 0
    spot_checked: int = 0
    spot_overturned: int = 0
    by_reason: Counter = field(default_factory=Counter)

    @property
    def reviewed(self) -> int:
        return self.accepted + self.rejected

    @property
    def precision(self) -> float | None:
        return precision(self.accepted, self.rejected)

    @property
    def spot_precision(self) -> float | None:
        if not self.spot_checked:
            return None
        return round((self.spot_checked - self.spot_overturned) / self.spot_checked, 4)


def precision(accepted: int, rejected: int) -> float | None:
    n = accepted + rejected
    return round(accepted / n, 4) if n else None


def tally(reviews: list[ReviewLite], *, spot_since: datetime | None = None) -> Tally:
    """Count review decisions under the precision definition. Spot checks
    decided at or before `spot_since` still count toward precision but not
    toward the suspension test (a RESUME starts a fresh spot sample)."""
    t = Tally()
    since = as_utc(spot_since)
    for r in reviews:
        d = r.decision
        if d in ("ACCEPT", "ACCEPT_EDITED"):
            if r.is_system:
                t.auto_accepted += 1
            else:
                t.accepted += 1
        elif d == "REJECT":
            reason = r.reject_reason or "OTHER"
            if reason in EXCLUDED_REJECT_REASONS:
                t.excluded += 1
            else:
                t.rejected += 1
            t.by_reason[reason] += 1
        elif d in ("SPOT_CHECK_CONFIRM", "SPOT_CHECK_OVERTURN"):
            overturn = d == "SPOT_CHECK_OVERTURN"
            if overturn:
                t.rejected += 1
                t.by_reason[r.reject_reason or "SPOT_CHECK_OVERTURN"] += 1
            else:
                t.accepted += 1
            if since is None or (r.decided_at is not None and as_utc(r.decided_at) > since):  # type: ignore[operator]
                t.spot_checked += 1
                t.spot_overturned += 1 if overturn else 0
        elif d == "SYSTEM_SUPPRESS":
            t.suppressed += 1
            t.excluded += 1
        else:  # MERGE, SYSTEM_EXPIRE
            t.excluded += 1
    return t


def next_state(*, rule_eligible: bool, binding_enabled: bool, current: str, t: Tally,
               min_reviews: int, threshold: float) -> tuple[str, str]:
    """The binding's auto-promote state and a one-line reason. Pure."""
    if current == "SUSPENDED":
        return "SUSPENDED", "Suspended — stays suspended until an admin resumes it."
    if not rule_eligible:
        return "OFF", "This rule is never auto-promoted."
    met = t.reviewed >= min_reviews and t.precision is not None and t.precision >= threshold
    would_run = current == "ON" or (met and binding_enabled)
    sp = t.spot_precision
    floor = round(threshold - SUSPEND_MARGIN, 4)  # rounded: 0.9 − 0.05 is 0.8500000000000001 in floats
    if would_run and t.spot_checked >= SPOT_MIN and sp is not None and sp < floor:
        return "SUSPENDED", (
            f"Spot-check precision {sp:.0%} over {t.spot_checked} checks is below "
            f"{floor:.0%} (threshold {threshold:.0%} − 5 points)."
        )
    if met and binding_enabled:
        return "ON", f"Precision {t.precision:.0%} over {t.reviewed} reviews meets {threshold:.0%}."
    if met:
        return "ELIGIBLE", (
            f"Precision {t.precision:.0%} over {t.reviewed} reviews meets {threshold:.0%}; "
            "auto-promotion is not enabled on this binding."
        )
    if t.reviewed < min_reviews:
        return "OFF", f"{t.reviewed} of {min_reviews} reviews needed."
    return "OFF", f"Precision {t.precision:.0%} is below {threshold:.0%}."


def auto_promote_allowed(binding: Any, rule: Any) -> bool:
    """Belt and braces at close-out: every gate, not just the stored state."""
    return bool(
        rule is not None and binding is not None and rule.autoPromoteEligible and binding.autoPromoteEnabled
        and binding.enabled and binding.autoPromoteState == "ON"
    )


def median_ms(values: list[int]) -> int | None:
    vals = [v for v in values if v is not None and v >= 0]
    return int(statistics.median(vals)) if vals else None


# ── DB ───────────────────────────────────────────────────────────────────────
async def reviews_for(db: Any, *, camera_id: str, rule_code: str, since: datetime) -> list[ReviewLite]:
    rows = (await db.execute(
        select(VisionReview.decision, VisionReview.rejectReason, VisionReview.isSystem, VisionReview.decidedAt,
               VisionReview.timeToDecisionMs)
        .join(VisionCandidate, VisionCandidate.id == VisionReview.candidateId)
        .where(VisionCandidate.cameraId == camera_id, VisionCandidate.ruleCode == rule_code,
               VisionReview.decidedAt >= since)
    )).all()
    return [ReviewLite(r[0], r[1], bool(r[2]), r[3], r[4]) for r in rows]


async def _admins_at_plant(db: Any, plant_id: str, now: datetime) -> list[str]:
    from app.models.user import Permission, Role, RolePermission  # noqa: PLC0415
    from app.services.vision import access  # noqa: PLC0415
    from app.services.vision.escalation import holders_at_plant, role_holdings  # noqa: PLC0415

    roles = (await db.execute(
        select(Role.code).join(RolePermission, RolePermission.roleId == Role.id)
        .join(Permission, Permission.id == RolePermission.permissionId)
        .where(Permission.code == access.PERFORMANCE_ADMIN, Role.isActive.is_(True))
    )).scalars().all()
    out: list[str] = []
    for code in sorted(set(roles)):
        for uid in holders_at_plant(await role_holdings(db, code), plant_id, now):
            if uid not in out:
                out.append(uid)
    return out


async def _set_state(db: Any, b: VisionRuleBinding, state: str, reason: str, now: datetime, *,
                     actor_reason: str | None = None) -> bool:
    if b.autoPromoteState == state:
        b.autoPromoteStateReason = reason
        return False
    before = b.autoPromoteState
    b.autoPromoteState, b.autoPromoteStateReason, b.autoPromoteStateChangedAt = state, reason, now
    try:
        from app.services.audit_log import record_event  # noqa: PLC0415

        await record_event(
            db, entity_type="VisionRuleBinding", entity_id=b.id, entity_code=b.ruleCode, plant_id=b.plantId,
            action="STATE_TRANSITION", before={"autoPromoteState": before},
            after={"autoPromoteState": state, "reason": reason}, reason=actor_reason or f"Auto-promote: {reason}",
        )
    except Exception as e:  # noqa: BLE001
        log.warning("auto-promote audit failed for binding %s: %s", b.id, e)
    if state == "SUSPENDED":
        from app.services.erm_notifications import create_notification  # noqa: PLC0415

        for uid in await _admins_at_plant(db, b.plantId, now):
            await create_notification(
                db, user_id=uid, type="VISION_AUTOPROMOTE_SUSPENDED",
                title=f"Auto-promotion suspended: {b.ruleCode}",
                body=f"{reason} Camera findings on this rule go to the review queue until an admin resumes it.",
                severity="WARNING", entity_type="VisionRuleBinding", entity_id=b.id,
                link_url=f"/vision/performance?cameraId={b.cameraId}&ruleCode={b.ruleCode}", send_mail=False,
            )
    return True


async def recompute_binding_state(db: Any, *, camera_id: str, rule_code: str, now: datetime | None = None,
                                  resume: bool = False) -> list[dict[str, Any]]:
    """Re-derive the state of every binding of (camera, rule). Called after each
    review and by the daily rollup. Returns the changes made."""
    now = as_utc(now) or datetime.now(timezone.utc)
    rule = await db.get(VisionRuleDef, rule_code)
    bindings = list((await db.execute(
        select(VisionRuleBinding).where(VisionRuleBinding.cameraId == camera_id, VisionRuleBinding.ruleCode == rule_code)
    )).scalars().all())
    if not bindings:
        return []
    reviews = await reviews_for(db, camera_id=camera_id, rule_code=rule_code, since=now - timedelta(days=ROLLING_DAYS))
    changes = []
    for b in bindings:
        t = tally(reviews, spot_since=b.autoPromoteStateChangedAt)
        current = "OFF" if resume and b.autoPromoteState == "SUSPENDED" else b.autoPromoteState
        state, reason = next_state(
            rule_eligible=bool(rule and rule.autoPromoteEligible), binding_enabled=bool(b.autoPromoteEnabled),
            current=current, t=t, min_reviews=int(b.autoPromoteMinReviews or 50),
            threshold=float(b.autoPromoteThreshold or 0.9),
        )
        before = b.autoPromoteState
        if await _set_state(db, b, state, reason, now):
            changes.append({"bindingId": b.id, "from": before, "to": state, "reason": reason})
    await db.flush()
    return changes


async def admin_action(db: Any, binding: VisionRuleBinding, *, action: str, reason: str, user_id: str,
                       now: datetime | None = None) -> dict[str, Any]:
    """ENABLE / DISABLE / SUSPEND / RESUME, with an audited reason."""
    now = as_utc(now) or datetime.now(timezone.utc)
    rule = await db.get(VisionRuleDef, binding.ruleCode)
    action = action.upper()
    if action == "ENABLE":
        if not (rule and rule.autoPromoteEligible):
            raise ValueError("This rule is never auto-promoted (PERSON_DOWN, SMOKE_FIRE and PATROL_VLM are excluded).")
        binding.autoPromoteEnabled = True
    elif action == "DISABLE":
        binding.autoPromoteEnabled = False
    elif action == "SUSPEND":
        await _set_state(db, binding, "SUSPENDED", f"Suspended by an admin: {reason}", now,
                         actor_reason=f"Auto-promote suspended by {user_id}: {reason}")
        binding.updatedById = user_id
        return {"state": binding.autoPromoteState, "reason": binding.autoPromoteStateReason}
    elif action != "RESUME":
        raise ValueError("action must be ENABLE, DISABLE, SUSPEND or RESUME")
    binding.updatedById = user_id
    try:
        from app.services.audit_log import record_event  # noqa: PLC0415

        await record_event(
            db, entity_type="VisionRuleBinding", entity_id=binding.id, entity_code=binding.ruleCode,
            plant_id=binding.plantId, action="UPDATE",
            after={"autoPromoteAction": action, "autoPromoteEnabled": binding.autoPromoteEnabled},
            reason=f"Auto-promote {action.lower()} by {user_id}: {reason}",
        )
    except Exception as e:  # noqa: BLE001
        log.warning("auto-promote admin audit failed: %s", e)
    await db.flush()
    await recompute_binding_state(db, camera_id=binding.cameraId, rule_code=binding.ruleCode, now=now,
                                  resume=action == "RESUME")
    return {"state": binding.autoPromoteState, "reason": binding.autoPromoteStateReason}


async def rollup(db: Any, now: datetime | None = None, *, days_back: int = 1) -> dict[str, Any]:
    """Daily VisionRulePerformance rows (yesterday + today by default) with the
    rolling-30 figures, then every binding's state."""
    now = as_utc(now) or datetime.now(timezone.utc)
    since = now - timedelta(days=ROLLING_DAYS)
    pairs = set((await db.execute(
        select(VisionCandidate.cameraId, VisionCandidate.ruleCode, VisionCandidate.plantId)
        .where(VisionCandidate.firstSeenAt >= since)
    )).all())
    pairs |= set((await db.execute(
        select(VisionRuleBinding.cameraId, VisionRuleBinding.ruleCode, VisionRuleBinding.plantId)
    )).all())
    written = state_changes = 0
    for camera_id, rule_code, plant_id in sorted(pairs):
        reviews = await reviews_for(db, camera_id=camera_id, rule_code=rule_code, since=since)
        rolling = tally(reviews)
        binding = (await db.execute(
            select(VisionRuleBinding.id, VisionRuleBinding.autoPromoteState)
            .where(VisionRuleBinding.cameraId == camera_id, VisionRuleBinding.ruleCode == rule_code)
        )).first()
        for back in range(days_back, -1, -1):
            day = (now - timedelta(days=back)).date()
            start = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
            end = start + timedelta(days=1)
            day_reviews = [r for r in reviews if r.decided_at and start <= as_utc(r.decided_at) < end]  # type: ignore[operator]
            dt = tally(day_reviews)
            n_cands = (await db.execute(
                select(VisionCandidate.id).where(VisionCandidate.cameraId == camera_id,
                                                 VisionCandidate.ruleCode == rule_code,
                                                 VisionCandidate.firstSeenAt >= start, VisionCandidate.firstSeenAt < end)
            )).scalars().all()
            row = (await db.execute(
                select(VisionRulePerformance).where(VisionRulePerformance.cameraId == camera_id,
                                                    VisionRulePerformance.ruleCode == rule_code,
                                                    VisionRulePerformance.day == day)
            )).scalar_one_or_none()
            if row is None:
                row = VisionRulePerformance(plantId=plant_id, cameraId=camera_id, ruleCode=rule_code, day=day)
                db.add(row)
            row.bindingId = binding[0] if binding else None
            row.candidates = len(n_cands)
            row.reviewed, row.accepted, row.rejected = dt.reviewed + dt.excluded, dt.accepted, dt.rejected
            row.autoAccepted, row.suppressed = dt.auto_accepted, dt.suppressed
            row.rejectedByReason = dict(dt.by_reason)
            row.spotChecked, row.spotOverturned = dt.spot_checked, dt.spot_overturned
            row.precision = dt.precision
            row.medianReviewMs = median_ms([r.review_ms for r in day_reviews if not r.is_system and r.review_ms])
            row.rolling30Reviewed, row.rolling30Precision = rolling.reviewed, rolling.precision
            row.rolling30SpotPrecision = rolling.spot_precision
            row.autoPromoteState = binding[1] if binding else "OFF"
            row.computedAt = now
            written += 1
        state_changes += len(await recompute_binding_state(db, camera_id=camera_id, rule_code=rule_code, now=now))
    await db.flush()
    return {"pairs": len(pairs), "written": written, "stateChanges": state_changes}


async def matrix(db: Any, *, scope: Any, plant_id: str | None, camera_id: str | None, rule_code: str | None,
                 date_from: datetime | None, date_to: datetime | None, now: datetime | None = None) -> dict[str, Any]:
    """GET /performance: camera × rule cells, reject-reason breakdown, daily trend."""
    now = as_utc(now) or datetime.now(timezone.utc)
    start = as_utc(date_from) or now - timedelta(days=ROLLING_DAYS)
    end = as_utc(date_to) or now
    q = (select(VisionReview.decision, VisionReview.rejectReason, VisionReview.isSystem, VisionReview.decidedAt,
                VisionReview.timeToDecisionMs, VisionCandidate.cameraId, VisionCandidate.ruleCode)
         .join(VisionCandidate, VisionCandidate.id == VisionReview.candidateId)
         .where(VisionReview.decidedAt >= start, VisionReview.decidedAt <= end))
    q = scope.apply(q, VisionCandidate)
    if plant_id:
        q = q.where(VisionCandidate.plantId == plant_id)
    if camera_id:
        q = q.where(VisionCandidate.cameraId == camera_id)
    if rule_code:
        q = q.where(VisionCandidate.ruleCode == rule_code)
    rows = (await db.execute(q.limit(50_000))).all()

    per_cell: dict[tuple[str, str], list[ReviewLite]] = defaultdict(list)
    per_day: dict[date, list[ReviewLite]] = defaultdict(list)
    everything: list[ReviewLite] = []
    for d, rr, sysf, at, ms, cam, rule in rows:
        lite = ReviewLite(d, rr, bool(sysf), at, ms)
        per_cell[(cam, rule)].append(lite)
        per_day[as_utc(at).date()].append(lite)  # type: ignore[union-attr]
        everything.append(lite)

    bq = scope.apply(select(VisionRuleBinding), VisionRuleBinding)
    if plant_id:
        bq = bq.where(VisionRuleBinding.plantId == plant_id)
    if camera_id:
        bq = bq.where(VisionRuleBinding.cameraId == camera_id)
    if rule_code:
        bq = bq.where(VisionRuleBinding.ruleCode == rule_code)
    bindings = list((await db.execute(bq)).scalars().all())
    by_pair: dict[tuple[str, str], list[VisionRuleBinding]] = defaultdict(list)
    for b in bindings:
        by_pair[(b.cameraId, b.ruleCode)].append(b)

    keys = set(per_cell) | set(by_pair)
    cam_ids = sorted({k[0] for k in keys})
    cams = {c.id: c.name for c in (await db.execute(select(VisionCamera).where(VisionCamera.id.in_(cam_ids)))).scalars()} \
        if cam_ids else {}
    rules = {r.code: r for r in (await db.execute(select(VisionRuleDef))).scalars()}
    zone_ids = sorted({b.zoneId for b in bindings if b.zoneId})
    from app.models.vision import VisionZone  # noqa: PLC0415

    zone_names = {z.id: z.name for z in (await db.execute(select(VisionZone).where(VisionZone.id.in_(zone_ids))))
                  .scalars()} if zone_ids else {}
    cells = []
    for cam, rule in sorted(keys):
        t = tally(per_cell.get((cam, rule), []))
        bs = by_pair.get((cam, rule), [])
        state = max((b.autoPromoteState for b in bs), key=lambda s: STATE_RANK.get(s, 0), default="OFF")
        cells.append({
            "cameraId": cam, "cameraName": cams.get(cam), "ruleCode": rule,
            "ruleName": rules[rule].name if rule in rules else rule,
            "reviewed": t.reviewed, "accepted": t.accepted, "rejected": t.rejected, "excluded": t.excluded,
            "autoAccepted": t.auto_accepted, "precision": t.precision,
            "insufficient": t.reviewed < INSUFFICIENT_BELOW, "autoPromoteState": state,
            "autoPromoteEligible": bool(rules[rule].autoPromoteEligible) if rule in rules else False,
            "bindingId": bs[0].id if bs else None,
            "bindings": [{"bindingId": b.id, "id": b.id, "zoneId": b.zoneId, "zoneName": zone_names.get(b.zoneId or ""),
                          "autoPromoteState": b.autoPromoteState, "autoPromoteEnabled": b.autoPromoteEnabled,
                          "autoPromoteThreshold": b.autoPromoteThreshold,
                          "autoPromoteMinReviews": b.autoPromoteMinReviews,
                          "autoPromoteStateReason": b.autoPromoteStateReason} for b in bs],
        })
    total = tally(everything)
    trend = []
    for day in sorted(per_day):
        t = tally(per_day[day])
        trend.append({"day": day.isoformat(), "reviewed": t.reviewed, "accepted": t.accepted,
                      "rejected": t.rejected, "precision": t.precision})
    return {
        "from": start.isoformat(), "to": end.isoformat(),
        "cells": cells,
        "cameras": [{"id": cid, "name": cams.get(cid) or cid} for cid in cam_ids],
        "rules": [{"code": code, "name": rules[code].name if code in rules else code}
                  for code in sorted({k[1] for k in keys})],
        "rejectReasons": [{"reason": k, "count": v} for k, v in total.by_reason.most_common()],
        "trend": trend,
        "insufficientBelow": INSUFFICIENT_BELOW,
        "definition": "precision = accepted / (accepted + rejected as a detection error); "
                      "AUTHORISED_ACTIVITY and DUPLICATE rejections are correct detections and excluded",
    }


__all__ = [
    "EXCLUDED_REJECT_REASONS", "INSUFFICIENT_BELOW", "PRECISION_REJECT_REASONS", "ReviewLite", "SPOT_MIN",
    "Tally", "admin_action", "auto_promote_allowed", "matrix", "next_state", "precision",
    "recompute_binding_state", "rollup", "tally",
]
