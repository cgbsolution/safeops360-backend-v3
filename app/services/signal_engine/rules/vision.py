"""Signal Engine — SafeOps Vision rules (XVIS-001…006).

Camera findings read as one more data source next to PTW, LOTO, CAPA and
Training. Each rule is `load()` (read-only SQL, plain dicts) + `compute()`
(pure; unit-tested on synthetic rows in tests/test_vision_pipeline_signals.py).

Source token `VISION` maps to `VISION.READ` in routers/signals.py `_MODULE_READ`
— without it non-admins would silently never see these signals.

Clock: `ctx.now` is naive UTC (Prisma business tables are `timestamp without
time zone`); the Vision tables are `timestamptz`, so their parameters are passed
aware. Never mixed in one comparison.

  XVIS-001  PPE lapse rate rising in an area (14 days vs the prior 14, per camera-hour)
  XVIS-002  The same zone keeps producing accepted findings with no CAPA raised
  XVIS-003  Hot work with no live permit / guard-zone entry with no isolation
  XVIS-004  People working inside SIMOPS overlaps (≥ 2 live permits in the area)
  XVIS-005  High PPE-lapse area at a plant with overdue PPE training
  XVIS-006  Camera blind for > 24 h in an area with running permits
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from app.services.signal_engine.base import EvidenceRef, RuleContext, SignalCandidate, SignalRuleImpl
from app.services.signal_engine.domain import LabelBook, load_labels, plural, rows

PPE_RULES = ("PPE_HELMET_MISSING", "PPE_VEST_MISSING", "WORK_AT_HEIGHT_NO_HARNESS")
ACCEPTED = ("ACCEPTED", "AUTO_ACCEPTED")
GAP_FLAGS = ("NO_ACTIVE_PERMIT", "NO_ACTIVE_ISOLATION")
_PPE_SQL = "('PPE_HELMET_MISSING','PPE_VEST_MISSING','WORK_AT_HEIGHT_NO_HARNESS')"


def _aware(now: datetime) -> datetime:
    return now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now


def _ev(c: dict[str, Any], weight: float = 1.0) -> EvidenceRef:
    return EvidenceRef("VISION", c["id"], c.get("number"), weight,
                       {"rule": c.get("ruleCode"), "status": c.get("status"),
                        "seen": str(c.get("firstSeenAt"))[:16], "flags": list(c.get("contextFlags") or [])})


class _VisionRule(SignalRuleImpl):
    rule_class = "CORRELATION"
    source_modules: tuple[str, ...] = ("VISION",)

    async def load(self, ctx: RuleContext) -> dict[str, Any]:  # pragma: no cover - overridden
        return {}

    def compute(self, data: dict[str, Any], t: dict[str, Any], now: datetime, lb: LabelBook) -> list[SignalCandidate]:
        raise NotImplementedError  # pragma: no cover

    async def evaluate(self, ctx: RuleContext) -> list[SignalCandidate]:
        # A deployment without the Vision DDL has no camera data and can hold no
        # prior XVIS signal, so "nothing found" is the true answer there. Any
        # other failure propagates: the runner then skips expiry, as it should.
        ready = await rows(ctx.db, """SELECT to_regclass('"VisionCandidate"') IS NOT NULL AS ok""")
        if not (ready and ready[0]["ok"]):
            ctx.notes["skipped"] = "SafeOps Vision tables are not installed"
            return []
        data = await self.load(ctx)
        return self.compute(data, ctx.thresholds, ctx.now, await load_labels(ctx.db))

    def render_action(self, c: SignalCandidate) -> str:  # pragma: no cover - overridden
        return "Review the camera findings."


# ── XVIS-001 ────────────────────────────────────────────────────────────────
class Xvis001PpeTrend(_VisionRule):
    code = "XVIS-001"
    name = "Camera-observed PPE lapses rising in an area"
    description = ("Accepted camera PPE findings in an area over the last 14 days are well above the prior 14 days, "
                   "per hour of camera coverage where coverage is known.")
    category = "LEADING_INDICATOR"
    rule_class = "STATISTICAL"
    default_severity = "MEDIUM"
    window_days = 28
    default_thresholds = {"windowDays": 14, "minCurrent": 5, "ratio": 1.5, "minCoverageHours": 8}

    async def load(self, ctx: RuleContext) -> dict[str, Any]:
        d = int(ctx.thresholds["windowDays"])
        now = _aware(ctx.now)
        cands = await rows(ctx.db, f'''
            SELECT id, number, "plantId", "areaId", "ruleCode", status, "firstSeenAt", "contextFlags"
              FROM "VisionCandidate"
             WHERE "tenantId" = :tenant AND "ruleCode" IN {_PPE_SQL} AND status IN ('ACCEPTED','AUTO_ACCEPTED')
               AND "firstSeenAt" >= :start AND "firstSeenAt" < :end''',  # noqa: S608 — constant list
            tenant=ctx.tenant, start=now - timedelta(days=2 * d), end=now)
        cov = await rows(ctx.db, '''
            SELECT "areaId", day, "onlineSeconds" FROM "VisionCameraCoverage"
             WHERE "tenantId" = :tenant AND day >= :startd AND day < :endd''',
            tenant=ctx.tenant, startd=(now - timedelta(days=2 * d)).date(), endd=(now + timedelta(days=1)).date())
        return {"candidates": cands, "coverage": cov}

    def compute(self, data: dict[str, Any], t: dict[str, Any], now: datetime, lb: LabelBook) -> list[SignalCandidate]:
        now = _aware(now)
        d = int(t["windowDays"])
        mid = now - timedelta(days=d)
        cur: dict[tuple[str, str], list[dict]] = defaultdict(list)
        prior: dict[tuple[str, str], int] = defaultdict(int)
        for c in data["candidates"]:
            key = (c["plantId"], c["areaId"])
            seen = _aware(c["firstSeenAt"])
            if seen >= mid:
                cur[key].append(c)
            elif seen >= mid - timedelta(days=d):
                prior[key] += 1
        hours_cur: dict[str, float] = defaultdict(float)
        hours_prior: dict[str, float] = defaultdict(float)
        for r in data["coverage"]:
            h = int(r["onlineSeconds"] or 0) / 3600
            (hours_cur if r["day"] >= mid.date() else hours_prior)[r["areaId"]] += h
        out = []
        for (site, area), items in cur.items():
            n, p = len(items), prior.get((site, area), 0)
            if n < int(t["minCurrent"]):
                continue
            hc, hp = hours_cur.get(area, 0.0), hours_prior.get(area, 0.0)
            per_hour = hc >= t["minCoverageHours"] and hp >= t["minCoverageHours"]
            if per_hour:
                rc, rp = 100 * n / hc, 100 * p / hp
                if not (rc > rp and rc >= float(t["ratio"]) * max(rp, 1e-9)):
                    continue
            else:
                rc = rp = None
                if n < float(t["ratio"]) * max(p, 1):
                    continue
            items.sort(key=lambda c: str(c["firstSeenAt"]), reverse=True)
            out.append(SignalCandidate(
                signalKey=f"PPE_TREND::{area}", severity="HIGH" if n >= 3 * int(t["minCurrent"]) else "MEDIUM",
                confidence=0.75 if per_hour else 0.6, siteId=site, areaId=area,
                windowStart=(now - timedelta(days=2 * d)).replace(tzinfo=None), windowEnd=now.replace(tzinfo=None),
                facts={"area": lb.area(area), "site": lb.site(site), "current": n, "prior": p, "days": d,
                       "perHour": per_hour, "rateCurrent": round(rc, 2) if rc is not None else None,
                       "ratePrior": round(rp, 2) if rp is not None else None,
                       "hoursCurrent": round(hc, 1), "hoursPrior": round(hp, 1)},
                evidence=[_ev(c) for c in items[:6]],
            ))
        return out

    def render_narrative(self, c: SignalCandidate) -> str:
        f = c.facts
        head = (f"{f['area']} ({f['site']}) — {f['current']} accepted camera PPE {plural(f['current'], 'lapse')} in "
                f"the last {f['days']} days against {f['prior']} in the {f['days']} days before")
        if f.get("perHour"):
            return (f"{head}: {f['rateCurrent']} per 100 camera-hours, up from {f['ratePrior']} "
                    f"({f['hoursCurrent']} h vs {f['hoursPrior']} h of coverage).")
        return f"{head}. Camera coverage hours are too low to normalise, so this is a raw count."

    def render_action(self, c: SignalCandidate) -> str:
        return (f"Walk {c.facts['area']} with the supervisor, check PPE availability at the entry points and brief "
                "the crews; raise a CAPA if the lapses cluster on one task or shift.")


# ── XVIS-002 ────────────────────────────────────────────────────────────────
class Xvis002RepeatZone(_VisionRule):
    code = "XVIS-002"
    name = "Repeat camera findings in one zone with no CAPA"
    description = "The same camera zone produced several accepted findings in a week and none led to a CAPA."
    category = "OPERATIONAL_RISK"
    source_modules = ("VISION", "OBSERVATION", "CAPA")
    default_severity = "MEDIUM"
    window_days = 7
    default_thresholds = {"days": 7, "minAccepted": 3}

    async def load(self, ctx: RuleContext) -> dict[str, Any]:
        now = _aware(ctx.now)
        cands = await rows(ctx.db, '''
            SELECT c.id, c.number, c."plantId", c."areaId", c."zoneId", c."ruleCode", c.status, c."firstSeenAt",
                   c."contextFlags", c."observationId", o.number AS "obsNumber", o."capaId"
              FROM "VisionCandidate" c LEFT JOIN "Observation" o ON o.id = c."observationId"
             WHERE c."tenantId" = :tenant AND c.status IN ('ACCEPTED','AUTO_ACCEPTED') AND c."zoneId" IS NOT NULL
               AND c."firstSeenAt" >= :start''',
            tenant=ctx.tenant, start=now - timedelta(days=int(ctx.thresholds["days"])))
        zones = await rows(ctx.db, 'SELECT id, name FROM "VisionZone" WHERE "tenantId" = :tenant', tenant=ctx.tenant)
        return {"candidates": cands, "zones": {z["id"]: z["name"] for z in zones}}

    def compute(self, data: dict[str, Any], t: dict[str, Any], now: datetime, lb: LabelBook) -> list[SignalCandidate]:
        by_zone: dict[str, list[dict]] = defaultdict(list)
        for c in data["candidates"]:
            by_zone[c["zoneId"]].append(c)
        out = []
        for zone, items in by_zone.items():
            if len(items) < int(t["minAccepted"]) or any(c.get("capaId") for c in items):
                continue
            site, area = items[0]["plantId"], items[0]["areaId"]
            rules = sorted({c["ruleCode"] for c in items})
            ev = [_ev(c) for c in items[:6]]
            ev += [EvidenceRef("OBSERVATION", c["observationId"], c.get("obsNumber"), 0.8, {"capa": None})
                   for c in items[:6] if c.get("observationId")]
            out.append(SignalCandidate(
                signalKey=f"REPEAT_ZONE::{zone}",
                severity="HIGH" if len(items) >= 2 * int(t["minAccepted"]) else "MEDIUM", confidence=0.8,
                siteId=site, areaId=area,
                facts={"zone": data["zones"].get(zone, "a camera zone"), "area": lb.area(area), "site": lb.site(site),
                       "count": len(items), "days": int(t["days"]), "rules": rules},
                evidence=ev,
            ))
        return out

    def render_narrative(self, c: SignalCandidate) -> str:
        f = c.facts
        return (f"Zone “{f['zone']}” in {f['area']} ({f['site']}) produced {f['count']} accepted camera "
                f"findings in {f['days']} days ({', '.join(f['rules'])}) and none of the resulting observations has "
                "a CAPA.")

    def render_action(self, c: SignalCandidate) -> str:
        return ("Raise a CAPA on one of the observations to fix the cause in this zone — repeat findings with no "
                "corrective action mean the zone is being watched, not fixed.")


# ── XVIS-003 ────────────────────────────────────────────────────────────────
class Xvis003PermitGap(_VisionRule):
    code = "XVIS-003"
    name = "Camera saw hazardous work with no permit or isolation"
    description = ("Hot work with no live hot-work permit, or entry into a machine guard zone with no active LOTO "
                   "isolation, seen by camera and not rejected as a false detection.")
    category = "COMPLIANCE_GAP"
    source_modules = ("VISION", "PTW", "LOTO")
    default_severity = "HIGH"
    window_days = 14
    default_thresholds = {"days": 14, "minFindings": 1}

    async def load(self, ctx: RuleContext) -> dict[str, Any]:
        now = _aware(ctx.now)
        cands = await rows(ctx.db, '''
            SELECT id, number, "plantId", "areaId", "ruleCode", status, "firstSeenAt", "contextFlags", "observationId"
              FROM "VisionCandidate"
             WHERE "tenantId" = :tenant AND "firstSeenAt" >= :start
               AND status IN ('PENDING_ENRICHMENT','PENDING_REVIEW','ACCEPTED','AUTO_ACCEPTED')
               AND "contextFlags" && ARRAY['NO_ACTIVE_PERMIT','NO_ACTIVE_ISOLATION']::text[]''',
            tenant=ctx.tenant, start=now - timedelta(days=int(ctx.thresholds["days"])))
        return {"candidates": cands}

    def compute(self, data: dict[str, Any], t: dict[str, Any], now: datetime, lb: LabelBook) -> list[SignalCandidate]:
        groups: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
        for c in data["candidates"]:
            if set(c.get("contextFlags") or []) & set(GAP_FLAGS):
                groups[(c["plantId"], c["areaId"], c["ruleCode"])].append(c)
        out = []
        for (site, area, rule), items in groups.items():
            if len(items) < int(t["minFindings"]):
                continue
            accepted = sum(1 for c in items if c["status"] in ACCEPTED)
            out.append(SignalCandidate(
                signalKey=f"PERMIT_GAP::{area}::{rule}", severity="CRITICAL" if accepted >= 3 else "HIGH",
                confidence=0.85 if accepted else 0.6, siteId=site, areaId=area,
                facts={"area": lb.area(area), "site": lb.site(site), "rule": rule, "count": len(items),
                       "accepted": accepted, "days": int(t["days"]),
                       "kind": "isolation" if rule == "GUARD_ZONE_ENTRY_NO_LOTO" else "permit"},
                evidence=[_ev(c) for c in items[:8]],
            ))
        return out

    def render_narrative(self, c: SignalCandidate) -> str:
        f = c.facts
        what = ("entered a machine guard zone with no active LOTO isolation" if f["kind"] == "isolation"
                else "did hot work with no live hot-work permit")
        return (f"In {f['area']} ({f['site']}) the camera saw people who {what} {f['count']} "
                f"{plural(f['count'], 'time')} in {f['days']} days ({f['accepted']} accepted by a reviewer).")

    def render_action(self, c: SignalCandidate) -> str:
        if c.facts["kind"] == "isolation":
            return "Stop guard-zone entry without LOTO: confirm the procedure is applied and brief the maintenance crew."
        return "Stop hot work without a permit: confirm who authorised it and enforce the hot-work permit with fire watch."


# ── XVIS-004 ────────────────────────────────────────────────────────────────
class Xvis004Simops(_VisionRule):
    code = "XVIS-004"
    name = "People working inside overlapping permits (SIMOPS)"
    description = "Camera findings of people in a zone while two or more permits were live in the same area."
    category = "OPERATIONAL_RISK"
    source_modules = ("VISION", "PTW")
    default_severity = "MEDIUM"
    window_days = 14
    default_thresholds = {"days": 14, "minFindings": 1}

    async def load(self, ctx: RuleContext) -> dict[str, Any]:
        now = _aware(ctx.now)
        cands = await rows(ctx.db, '''
            SELECT id, number, "plantId", "areaId", "ruleCode", status, "firstSeenAt", "contextFlags", "contextJson"
              FROM "VisionCandidate"
             WHERE "tenantId" = :tenant AND "firstSeenAt" >= :start AND status <> 'MERGED'
               AND 'SIMOPS_OVERLAP' = ANY("contextFlags")''',
            tenant=ctx.tenant, start=now - timedelta(days=int(ctx.thresholds["days"])))
        return {"candidates": cands}

    def compute(self, data: dict[str, Any], t: dict[str, Any], now: datetime, lb: LabelBook) -> list[SignalCandidate]:
        groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
        for c in data["candidates"]:
            if "SIMOPS_OVERLAP" in (c.get("contextFlags") or []):
                groups[(c["plantId"], c["areaId"])].append(c)
        out = []
        for (site, area), items in groups.items():
            if len(items) < int(t["minFindings"]):
                continue
            permits: dict[str, str] = {}
            for c in items:
                for p in (((c.get("contextJson") or {}).get("ptw") or {}).get("livePermits") or []):
                    if p.get("id"):
                        permits[p["id"]] = p.get("number") or p["id"]
            ev = [_ev(c) for c in items[:6]] + [EvidenceRef("PTW", pid, num, 0.7, {}) for pid, num in list(permits.items())[:6]]
            out.append(SignalCandidate(
                signalKey=f"SIMOPS::{area}", severity="HIGH" if len(items) >= 3 else "MEDIUM", confidence=0.7,
                siteId=site, areaId=area,
                facts={"area": lb.area(area), "site": lb.site(site), "count": len(items),
                       "permits": sorted(permits.values())[:6], "days": int(t["days"])},
                evidence=ev,
            ))
        return out

    def render_narrative(self, c: SignalCandidate) -> str:
        f = c.facts
        permits = ", ".join(f["permits"]) or "two or more permits"
        return (f"{f['count']} camera {plural(f['count'], 'finding')} in {f['area']} ({f['site']}) over "
                f"{f['days']} days happened while {permits} were live in the same area at the same time.")

    def render_action(self, c: SignalCandidate) -> str:
        return "Review the simultaneous-operations controls for these permits and separate the crews in time or space."


# ── XVIS-005 ────────────────────────────────────────────────────────────────
class Xvis005TrainingLink(_VisionRule):
    code = "XVIS-005"
    name = "PPE lapses on camera where PPE training is overdue"
    description = ("An area with a high rate of accepted camera PPE findings at a plant where PPE-related training "
                   "assignments are overdue.")
    category = "LEADING_INDICATOR"
    source_modules = ("VISION", "TRAINING")
    default_severity = "MEDIUM"
    window_days = 30
    default_thresholds = {"days": 30, "minPpe": 5, "minOverdue": 1}

    async def load(self, ctx: RuleContext) -> dict[str, Any]:
        now = _aware(ctx.now)
        cands = await rows(ctx.db, f'''
            SELECT id, number, "plantId", "areaId", "ruleCode", status, "firstSeenAt", "contextFlags"
              FROM "VisionCandidate"
             WHERE "tenantId" = :tenant AND "ruleCode" IN {_PPE_SQL} AND status IN ('ACCEPTED','AUTO_ACCEPTED')
               AND "firstSeenAt" >= :start''',  # noqa: S608 — constant list
            tenant=ctx.tenant, start=now - timedelta(days=int(ctx.thresholds["days"])))
        plants = sorted({c["plantId"] for c in cands})
        overdue: list[dict[str, Any]] = []
        if plants:
            try:
                overdue = await rows(ctx.db, '''
                    SELECT ta.id, ta."plantId", ta."sourceRecordRef" AS ref, c.name AS competency
                      FROM "TrainingAssignment" ta JOIN "Competency" c ON c.id = ta."competencyId"
                     WHERE ta."isDeleted" = false AND ta."plantId" = ANY(:plants)
                       AND (upper(ta.status) IN ('OVERDUE','ESCALATED')
                            OR (upper(ta.status) IN ('ASSIGNED','IN_PROGRESS') AND ta."dueDate" < :nown))
                       AND (c.name ~* '(ppe|personal protective|helmet|hi-?vis|harness)' OR c.code ~* 'ppe'
                            OR ta."competencyId" IN (
                                SELECT "competencyId" FROM "HazardToSkillMapping"
                                 WHERE "isActive" AND NOT "isDeleted"
                                   AND upper("classificationValue") IN ('PPE','PPE_NOT_WORN','PPE_WORN_INCORRECTLY',
                                                                        'PPE_REMOVED_DURING_TASK')))''',
                    plants=plants, nown=ctx.now.replace(tzinfo=None))
            except Exception as e:  # noqa: BLE001 — training tables absent on this deployment
                ctx.notes["training"] = f"training join unavailable: {str(e)[:120]}"
                await ctx.db.rollback()
        return {"candidates": cands, "overdue": overdue}

    def compute(self, data: dict[str, Any], t: dict[str, Any], now: datetime, lb: LabelBook) -> list[SignalCandidate]:
        per_area: dict[tuple[str, str], list[dict]] = defaultdict(list)
        for c in data["candidates"]:
            per_area[(c["plantId"], c["areaId"])].append(c)
        overdue: dict[str, list[dict]] = defaultdict(list)
        for o in data["overdue"]:
            overdue[o["plantId"]].append(o)
        out = []
        for (site, area), items in per_area.items():
            od = overdue.get(site, [])
            if len(items) < int(t["minPpe"]) or len(od) < int(t["minOverdue"]):
                continue
            comps = sorted({o["competency"] for o in od if o.get("competency")})
            out.append(SignalCandidate(
                signalKey=f"TRAINING_LINK::{area}", severity="HIGH" if len(od) >= 10 else "MEDIUM", confidence=0.65,
                siteId=site, areaId=area,
                facts={"area": lb.area(area), "site": lb.site(site), "ppe": len(items), "overdue": len(od),
                       "competencies": comps[:4], "days": int(t["days"])},
                evidence=[_ev(c) for c in items[:5]] + [EvidenceRef("TRAINING", o["id"], o.get("ref"), 0.6,
                                                                    {"competency": o.get("competency")}) for o in od[:5]],
            ))
        return out

    def render_narrative(self, c: SignalCandidate) -> str:
        f = c.facts
        comps = f" ({', '.join(f['competencies'])})" if f["competencies"] else ""
        return (f"{f['area']} ({f['site']}) had {f['ppe']} accepted camera PPE lapses in {f['days']} days while "
                f"{f['overdue']} PPE-related training {plural(f['overdue'], 'assignment')}{comps} "
                "at the plant are overdue.")

    def render_action(self, c: SignalCandidate) -> str:
        return "Close the overdue PPE training for the crews working in this area first; the camera lapses say it matters."


# ── XVIS-006 ────────────────────────────────────────────────────────────────
class Xvis006CameraBlind(_VisionRule):
    code = "XVIS-006"
    name = "Camera offline over 24 h where permits are running"
    description = "A camera has been offline for more than a day in an area where permits to work are running."
    category = "DATA_QUALITY"
    source_modules = ("VISION", "PTW")
    default_severity = "MEDIUM"
    window_days = 1
    default_thresholds = {"offlineHours": 24}

    async def load(self, ctx: RuleContext) -> dict[str, Any]:
        cams = await rows(ctx.db, '''
            SELECT id, name, "plantId", "areaId", status, "lastFrameAt", "createdAt"
              FROM "VisionCamera" WHERE "tenantId" = :tenant AND active AND status <> 'ONLINE' ''',
            tenant=ctx.tenant)
        areas = sorted({c["areaId"] for c in cams})
        permits = await rows(ctx.db, '''
            SELECT id, number, "areaId", status::text AS status FROM "Permit"
             WHERE "isDeleted" = false AND "areaId" = ANY(:areas)
               AND status::text IN ('ISSUED','ACTIVE','SUSPENDED') AND "validTo" > :nown''',
            areas=areas, nown=ctx.now.replace(tzinfo=None)) if areas else []
        return {"cameras": cams, "permits": permits}

    def compute(self, data: dict[str, Any], t: dict[str, Any], now: datetime, lb: LabelBook) -> list[SignalCandidate]:
        now = _aware(now)
        cutoff = now - timedelta(hours=float(t["offlineHours"]))
        by_area: dict[str, list[dict]] = defaultdict(list)
        for p in data["permits"]:
            by_area[p["areaId"]].append(p)
        out = []
        for c in data["cameras"]:
            last = c.get("lastFrameAt") or c.get("createdAt")
            if last is None or _aware(last) > cutoff:
                continue
            permits = by_area.get(c["areaId"], [])
            if not permits:
                continue
            hours = round((now - _aware(last)).total_seconds() / 3600)
            active = any(p["status"] == "ACTIVE" for p in permits)
            out.append(SignalCandidate(
                signalKey=f"CAMERA_BLIND::{c['id']}", severity="HIGH" if active else "MEDIUM", confidence=0.9,
                siteId=c["plantId"], areaId=c["areaId"],
                facts={"camera": c["name"], "area": lb.area(c["areaId"]), "site": lb.site(c["plantId"]),
                       "hours": hours, "permits": sorted(p["number"] for p in permits)[:6], "active": active},
                evidence=[EvidenceRef("VISION", c["id"], c["name"], 1.0, {"status": c["status"], "lastFrameAt": str(last)[:16]})]
                + [EvidenceRef("PTW", p["id"], p["number"], 0.7, {"status": p["status"]}) for p in permits[:6]],
            ))
        return out

    def render_narrative(self, c: SignalCandidate) -> str:
        f = c.facts
        return (f"Camera {f['camera']} in {f['area']} ({f['site']}) has been offline for about {f['hours']} hours while "
                f"{len(f['permits'])} {plural(len(f['permits']), 'permit')} ({', '.join(f['permits'])}) "
                f"{'are' if len(f['permits']) != 1 else 'is'} running there.")

    def render_action(self, c: SignalCandidate) -> str:
        return ("Restore the camera or brief the permit holders that camera monitoring is down in this area; "
                "do not rely on camera findings there until it is back.")


VISION_RULES: tuple[SignalRuleImpl, ...] = (
    Xvis001PpeTrend(), Xvis002RepeatZone(), Xvis003PermitGap(), Xvis004Simops(),
    Xvis005TrainingLink(), Xvis006CameraBlind(),
)

__all__ = ["VISION_RULES"]
