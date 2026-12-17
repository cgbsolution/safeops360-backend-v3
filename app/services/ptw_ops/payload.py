"""The single control-center payload — a pure function of the snapshot.

GET /api/ptw/control-center returns exactly this (docs/ptw-control-center/PLAN.md;
shape per the build brief §4). Every widget reads from it, so one refresh is one
request. Nothing here formats for display beyond short labels; numbers stay
numbers and the UI decides how to render them.

Zero-baseline rule: a delta whose baseline is 0 is `null` (UI shows "—"),
never a percentage against nothing.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from app.services.ptw_ops import impairment_check as ic
from app.services.ptw_ops import simops, steps
from app.services.ptw_ops.derived import (
    RUNNING_STATUSES,
    WORKING_STATUSES,
    expired_open,
    expiring_2h,
    is_open,
    starting_2h,
)
from app.services.ptw_ops.rules import approval_sla_breach as sla_rule
from app.services.ptw_ops.rules import evaluate_all, impairment_overdue
from app.services.ptw_ops.shifts import local_day
from app.services.ptw_ops.types import ExceptionDraft, ImpairmentView, PermitView, Snapshot

# Relative risk of one permit of each type on site (type-mix "risk-weighted load").
RISK_WEIGHT = {
    "HOT_WORK": 3.0,
    "CONFINED_SPACE": 3.0,
    "ELECTRICAL_LOTO": 2.5,
    "WORK_AT_HEIGHT": 2.0,
    "LIFTING": 2.0,
    "EXCAVATION": 2.0,
    "GENERAL_COLD": 1.0,
}
TYPE_LABEL = {
    "HOT_WORK": "Hot work",
    "CONFINED_SPACE": "Confined space",
    "ELECTRICAL_LOTO": "Electrical / LOTO",
    "WORK_AT_HEIGHT": "Work at height",
    "LIFTING": "Lifting",
    "EXCAVATION": "Excavation",
    "GENERAL_COLD": "Cold work",
}
DUE_SOON_MIN = 60
ON_TIME_GRACE = timedelta(minutes=60)
MAX_LANES = 3
MAP_STATUSES = RUNNING_STATUSES  # pins: issued / active / suspended (+ expired-open)
# Undrawn areas are laid out as a grid of named tiles. Up to this many fit the map's 2:1 box in
# 4 columns; a bigger plant (JSL-HSR has 226) gets 6 columns and a taller map that scrolls
# (the payload's autoRows tells the page how tall to draw it). Every area is always shown.
AUTO_LAYOUT_MAX = 40
# A plant with that many undrawn areas, all named "Main location / Area" (JSL-HSR: 226 areas
# in 24 departments), shows its main locations instead: one tile each, a permit pinned in the
# tile of its area's main location. Permits with no area of the plant (a scanned paper whose
# location matched none) sit in a "Location not specified" tile.
MAIN_LOCATIONS_MAX = 30
NOT_SPECIFIED_ID = "loc:none"
NOT_SPECIFIED_NAME = "Location not specified"


def iso(d: datetime | None) -> str | None:
    return d.isoformat() if d else None


def _mins(a: datetime, b: datetime) -> int:
    return int((b - a).total_seconds() // 60)


@dataclass
class Extras:
    """Context the loader resolves alongside the snapshot."""
    windowStart: datetime
    windowEnd: datetime
    rangeKey: str = "today"
    shiftCode: str | None = None
    areaFilter: str | None = None
    plantName: str | None = None
    plantLocation: str | None = None
    areaNames: dict[str, str] = field(default_factory=dict)
    userNames: dict[str, str] = field(default_factory=dict)
    persisted: dict[str, dict[str, Any]] = field(default_factory=dict)  # dedupeKey -> row
    brief: dict[str, Any] | None = None
    signals: dict[str, Any] = field(default_factory=dict)
    contractorCompanies: dict[str, dict[str, Any]] = field(default_factory=dict)
    activeBaseline: int = 0
    cardsExpiring7d: int = 0
    guidanceUpdated: dict[str, str] = field(default_factory=dict)
    tablesReady: bool = True


# ── helpers ──────────────────────────────────────────────────────────────────
def zero_baseline_delta(current: int, baseline: int) -> int | None:
    """Signed difference vs the baseline; None when the baseline is 0."""
    if not baseline:
        return None
    return current - baseline


def impairment_status(imp: ImpairmentView, now: datetime) -> str:
    if imp.plannedRestoreAt is None:
        return "on_track"
    if imp.plannedRestoreAt < now:
        return "overdue"
    if imp.plannedRestoreAt <= now + timedelta(minutes=DUE_SOON_MIN):
        return "due_soon"
    return "on_track"


def auto_grid_shape(n: int, cols: int | None = None) -> tuple[int, int]:
    """(columns, rows) of the automatic layout for n zones (cols: a fixed column count)."""
    if n <= 0:
        return 0, 0
    if cols is None:
        cols = min(4 if n <= AUTO_LAYOUT_MAX else 6, max(1, math.ceil(math.sqrt(n * 2))))
    cols = max(1, min(cols, n))
    return cols, math.ceil(n / cols)


def auto_grid(n: int, cols: int | None = None) -> list[list[dict[str, float]]]:
    """Placeholder rectangles for zones nobody has drawn yet, so the map is
    usable from day one. Display only — SIMOPS distance never uses these."""
    if n <= 0:
        return []
    cols, rows = auto_grid_shape(n, cols)
    gap_x = 2.0
    gap_y = min(2.0, 20.0 / (rows + 1))  # gaps take at most 20 %, so a zone never gets a negative height
    w = (100 - gap_x * (cols + 1)) / cols
    h = (100 - gap_y * (rows + 1)) / rows
    out = []
    for i in range(n):
        r, c = divmod(i, cols)
        x, y = gap_x + c * (w + gap_x), gap_y + r * (h + gap_y)
        out.append([{"x": round(x, 2), "y": round(y, 2)}, {"x": round(x + w, 2), "y": round(y, 2)},
                    {"x": round(x + w, 2), "y": round(y + h, 2)}, {"x": round(x, 2), "y": round(y + h, 2)}])
    return out


def main_location(name: str) -> str | None:
    """'HRM / Steckel Mill' → 'HRM'; None when the name has no main-location part."""
    head, sep, rest = (name or "").partition(" / ")
    if not sep or not head.strip() or not rest.strip():
        return None
    return head.strip()


def location_groups(zones: list[Any]) -> dict[str, str] | None:
    """Area id → main location when the map shows main locations (see MAIN_LOCATIONS_MAX);
    None to show every area. A drawn layout always shows its areas."""
    if len(zones) <= AUTO_LAYOUT_MAX or any(z.polygon for z in zones):
        return None
    out: dict[str, str] = {}
    for z in zones:
        k = main_location(z.name)
        if k is None:
            return None
        out[z.id] = k
    return out if 2 <= len(set(out.values())) <= MAIN_LOCATIONS_MAX else None


def location_grid_cols(n: int) -> int:
    """Main-location tiles: 4 columns for a few, 5 for 21 to 31 (JSL-HSR: 24 + 1 → 5 x 5)."""
    return 5 if n > 20 else 4


def pin_positions(polygon: list[dict[str, float]], n: int) -> list[tuple[float, float]]:
    """n deterministic pin points inside a zone's bounding box (inset so pins
    clear the zone label at top and the impairment badge at bottom-left)."""
    if n <= 0 or not polygon:
        return []
    xs = [float(p["x"]) for p in polygon]
    ys = [float(p["y"]) for p in polygon]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    w, h = max(x1 - x0, 0.1), max(y1 - y0, 0.1)
    ix0, ix1 = x0 + w * 0.14, x1 - w * 0.10
    iy0, iy1 = y0 + h * 0.34, y1 - h * 0.26
    cols = max(1, math.ceil(math.sqrt(n * (w / h))))
    rows = math.ceil(n / cols)
    out = []
    for i in range(n):
        r, c = divmod(i, cols)
        x = ix0 + (ix1 - ix0) * ((c + 0.5) / cols)
        y = iy0 + (iy1 - iy0) * ((r + 0.5) / rows) if rows > 1 else (iy0 + iy1) / 2
        out.append((round(x, 2), round(y, 2)))
    return out


# Which bars get a lane first when a row is crowded. Active work always gets one: before,
# the oldest bars won, so a few long overruns (JSL-HSR: paper permits from 2024 never closed)
# filled every lane and that day's active permits were only counted in "+N" (2026-12-17).
LANE_PRIORITY = {"active": 0, "overrun": 1, "scheduled": 2, "closed": 3}


def pack_lanes(bars: list[dict[str, Any]], max_lanes: int = MAX_LANES) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Pack a row's bars into lanes: active bars first and never left out (they may open
    more than max_lanes lanes), then overrun, scheduled and closed bars, which fill free
    room but never open a lane past max_lanes. Returns (placed, more): `more` is what did
    not fit, packed into the lanes below, for a row the page lets the user expand."""
    lanes: list[list[tuple[datetime, datetime]]] = []

    def fits(lane: list[tuple[datetime, datetime]], b: dict[str, Any]) -> bool:
        return all(b["_end"] <= s or b["_start"] >= e for s, e in lane)

    def put(b: dict[str, Any], i: int) -> None:
        if i == len(lanes):
            lanes.append([])
        lanes[i].append((b["_start"], b["_end"]))
        b["lane"] = i

    placed, more = [], []
    for b in sorted(bars, key=lambda x: (LANE_PRIORITY.get(x.get("kind"), 9), x["_start"])):
        i = next((i for i, lane in enumerate(lanes) if fits(lane, b)), len(lanes))
        if i < len(lanes) or i < max_lanes or b.get("kind") == "active":
            put(b, i)
            placed.append(b)
        else:
            more.append(b)
    shown = len(lanes)
    for b in sorted(more, key=lambda x: x["_start"]):
        put(b, next((i for i in range(shown, len(lanes)) if fits(lanes[i], b)), len(lanes)))
    return placed, more


def timeline_active_end(p: PermitView, now: datetime) -> datetime | None:
    """Where a permit's timeline bar ends, or None when the permit is not active now: the
    timeline draws active permits only (not draft, scheduled, expired-open or closed)."""
    if not is_open(p):
        return None
    if p.status in WORKING_STATUSES:
        # Work on site: drawn to now even if its validity has run out, as it is still working.
        return max(p.validTo, now)
    if p.status == "ISSUED" and p.validFrom <= now <= p.validTo:
        return p.validTo
    if p.status in ("WORK_COMPLETED", "HANDBACK_INSPECTION") and now <= p.validTo:
        return p.workCompletedAt or p.validTo
    return None


# ── sections ─────────────────────────────────────────────────────────────────
def _in_area(p: PermitView, area: str | None) -> bool:
    return area is None or p.areaId == area


def build(snap: Snapshot, ex: Extras) -> dict[str, Any]:
    now = snap.now
    area = ex.areaFilter
    permits = [p for p in snap.permits if _in_area(p, area)]
    in_force = [i for i in snap.impairments if i.is_in_force(now) and (area is None or i.areaId == area)]
    pending_imps = [i for i in snap.impairments if i.status == "requested" and (area is None or i.areaId == area)]
    day_start, _ = local_day(now)

    conflicts = [
        c for c in simops.detect(snap.permits, snap.simopsRules, snap.zones, snap.layout, snap.plantId)
        if area is None or area in c.areaIds
    ]
    drafts = [d for d in evaluate_all(snap) if area is None or d.areaId == area]

    name = ex.areaNames.get
    users = ex.userNames.get

    # ── KPIs ──
    active = [p for p in permits if p.status == "ACTIVE"]
    approvals = [p for p in permits if p.step in steps.APPROVAL_STEPS and is_open(p)]
    past_sla = [p for p in approvals if sla_rule.breached(snap, p)]
    starting = sorted([p for p in permits if starting_2h(p, now)], key=lambda p: p.validFrom)
    expiring = [p for p in permits if expiring_2h(p, now)]
    exp_open = [p for p in permits if expired_open(p, now)]
    exp_today = [p for p in exp_open if p.validTo >= day_start]
    working = [p for p in permits if p.status in WORKING_STATUSES and is_open(p)]
    uses_checkin = any(p.crewCheckedIn for p in snap.permits)
    workers = sum((p.crewCheckedIn if uses_checkin else p.crewCount) for p in working)
    contractors_on_site = {p.contractorCompanyId or (p.contractorName or "").strip().lower()
                           for p in working if p.contractorCompanyId or (p.contractorName or "").strip()}
    blocking = [i for i in in_force if any(
        r.systemType == i.systemType and r.effect == "block_new" and r.plantId in (None, snap.plantId)
        for r in snap.impairmentRules)]
    overdue_imps = [i for i in in_force if impairment_overdue.is_overdue(i, now)]
    suspended = [p for p in permits if p.status == "SUSPENDED"]
    reasons = Counter((p.suspendedReason or "").strip() for p in suspended if (p.suspendedReason or "").strip())
    starting_hot = [p for p in starting if p.type == "HOT_WORK"]

    kpis = {
        "activeNow": len(active),
        "pendingApproval": len(approvals),
        "pendingPastSla": len(past_sla),
        "starting2h": len(starting),
        "expiring2h": len(expiring),
        "expiredOpen": len(exp_open),
        "expiredOpenToday": len(exp_today),
        "workersUnderPermit": workers,
        "contractorsOnSite": len(contractors_on_site),
        "simopsConflicts": len(conflicts),
        "activeImpairments": len(in_force),
        "impairmentsOverdue": len(overdue_imps),
        "impairmentsBlocking": len(blocking),
        "suspended": len(suspended),
        "deltas": {"activeNow": zero_baseline_delta(len(active), ex.activeBaseline)},
        "baselines": {"activeNow": ex.activeBaseline},
        "context": {
            "nextStart": ({"type": starting[0].type, "at": iso(starting[0].validFrom)} if starting else None),
            "startingHotWork": len(starting_hot),
            "simopsLabel": (" ↔ ".join(name(a, "Unassigned") for a in conflicts[0].areaIds) if conflicts else None),
            "topSuspendedReason": (reasons.most_common(1)[0][0] if reasons else None),
        },
    }

    # ── map ──
    flagged_ids = {d.permitId for d in drafts if d.ruleKey in (
        "loto_not_verified", "gas_test_overdue", "hot_work_blocked_by_impairment", "impairment_controls_missing",
        "competency_expiring") and d.permitId}
    on_map = [p for p in snap.permits if (p.status in MAP_STATUSES and is_open(p)) or expired_open(p, now)]
    zones_out, pins = [], []
    ordered = sorted(snap.zones, key=lambda z: (z.sortOrder if z.sortOrder is not None else 9999, z.name))
    zone_name = {z.id: z.name for z in ordered}
    imps_by_zone = {z.id: sorted(i.code for i in snap.impairments if i.areaId == z.id and i.is_in_force(now))
                    for z in ordered}
    all_undrawn = bool(ordered) and not any(z.polygon for z in ordered)
    groups = location_groups(ordered) if all_undrawn else None

    # Tiles: (id, name, member area ids). One per area, or one per main location; plus
    # "Location not specified" when showing main locations, or when an automatic layout
    # has permits that name no area of the plant.
    if groups is not None:
        keys = sorted(set(groups.values()), key=str.casefold)
        tiles = [(f"loc:{k}", k, [z.id for z in ordered if groups[z.id] == k]) for k in keys]
        tile_of = {aid: f"loc:{k}" for aid, k in groups.items()}
    else:
        tiles = [(z.id, z.name, [z.id]) for z in ordered]
        tile_of = {z.id: z.id for z in ordered}
    no_area = [p for p in on_map if p.areaId not in tile_of]
    if all_undrawn and (groups is not None or no_area):
        tiles.append((NOT_SPECIFIED_ID, NOT_SPECIFIED_NAME, []))
        for p in no_area:
            tile_of.setdefault(p.areaId or "", NOT_SPECIFIED_ID)
    cols = location_grid_cols(len(tiles)) if groups is not None else None
    grid = auto_grid(len(tiles), cols) if all_undrawn else []
    drawn = {z.id: z.polygon for z in ordered}

    by_tile: dict[str, list[PermitView]] = defaultdict(list)
    for p in on_map:
        t = tile_of.get(p.areaId or "")
        if t is not None:
            by_tile[t].append(p)
    for i, (tid, tname, members) in enumerate(tiles):
        polygon = grid[i] if all_undrawn else (drawn.get(tid) or [])
        zp = sorted(by_tile.get(tid, []), key=lambda p: (p.type, p.number))
        imp_codes = sorted({c for a in members for c in imps_by_zone.get(a, [])})
        tile = {
            "id": tid, "name": tname, "polygon": polygon, "impairmentCodes": imp_codes,
            "activeCount": sum(1 for p in zp if p.status == "ACTIVE"), "permitCount": len(zp),
            "dimmed": area is not None and area not in members,
        }
        if groups is not None or tid == NOT_SPECIFIED_ID:
            tile.update({"kind": "location" if members else "none", "areaIds": members})
        zones_out.append(tile)
        for p, (x, y) in zip(zp, pin_positions(polygon, len(zp)), strict=False):
            pins.append({
                "permitId": p.id, "number": p.number, "type": p.type, "x": x, "y": y,
                "areaId": tid, "status": p.status,
                "overdue": expired_open(p, now), "flagged": p.id in flagged_ids,
                "areaName": zone_name.get(p.areaId or ""), "location": p.location,
                "validTo": iso(p.validTo),
            })
    map_out = {
        "layoutImageUrl": snap.layout.imageUrl,
        "hasGeometry": any(z.polygon for z in snap.zones),
        "autoLayout": all_undrawn,
        "autoRows": auto_grid_shape(len(tiles), cols)[1] if all_undrawn else 0,
        "grouped": groups is not None,
        "areaCount": len(ordered),
        "zones": zones_out,
        "pins": pins,
        "conflicts": [
            {"areaIds": [tile_of.get(a, a) for a in c.areaIds], "label": c.label, "permitIds": list(c.permitIds),
             "severity": c.severity, "distanceM": c.distanceM}
            for c in conflicts
        ],
    }

    # ── exceptions ──
    exceptions = []
    for d in drafts:
        row = ex.persisted.get(d.dedupeKey) or {}
        owner_id = row.get("ownerUserId") or d.ownerUserId
        exceptions.append({
            "id": row.get("id") or d.dedupeKey,
            "ruleKey": d.ruleKey,
            "severity": d.severity,
            "title": d.title,
            "detail": d.detail,
            "ref": d.ref,
            "permitId": d.permitId,
            "impairmentId": d.impairmentId,
            "areaId": d.areaId,
            "areaName": name(d.areaId or "", "Unassigned"),
            "since": iso(row.get("openedAt") or d.since),
            "owner": users(owner_id or "") if owner_id else None,
            "acknowledged": bool(row.get("acknowledgedAt")),
        })

    # ── impairments ──
    imps_out = []
    for i in sorted(in_force + pending_imps, key=lambda i: (i.status == "requested", i.plannedRestoreAt or now)):
        effect, sev = ic.effect_summary(i, snap.impairmentRules, snap.plantId)
        st = impairment_status(i, now) if i.is_in_force(now) else "awaiting_approval"
        imps_out.append({
            "id": i.id, "code": i.code, "systemType": i.systemType, "systemName": i.systemName,
            "areaId": i.areaId, "areaName": name(i.areaId or "", "Unassigned"), "reason": i.reason,
            "startedAt": iso(i.startedAt), "plannedRestoreAt": iso(i.plannedRestoreAt),
            "minutesToRestore": _mins(now, i.plannedRestoreAt) if i.plannedRestoreAt else None,
            "status": st, "lifecycle": i.status, "precautions": i.precautions,
            "effect": effect, "effectSeverity": sev,
            "approvedBy": i.approvedByName or (users(i.approvedById or "") if i.approvedById else None),
        })

    # ── pipeline ──
    at_step: dict[str, list[PermitView]] = defaultdict(list)
    for p in permits:
        if is_open(p) and p.step in steps.PIPELINE_BY_KEY:
            at_step[p.step].append(p)
    pipeline = []
    for spec in steps.PIPELINE:
        ps = at_step.get(spec.key, [])
        if spec.key == steps.APPROVAL_OTHER and not ps:
            continue
        dwell = [sla_rule.dwell_min(p, now) for p in ps]
        dwell = [d for d in dwell if d is not None]
        own = [sla_rule.sla_for(snap, spec.key, p) for p in ps]
        own = [x for x in own if x is not None]
        sla = min(own) if own else sla_rule.sla_for(snap, spec.key)
        n_breached = sum(1 for p in ps if sla_rule.breached(snap, p))
        pipeline.append({
            "step": spec.key, "label": spec.label, "count": len(ps),
            "avgDwellMin": round(sum(dwell) / len(dwell)) if dwell else None,
            "slaMin": sla, "breached": n_breached > 0, "breachedCount": n_breached, "tint": spec.tint,
        })

    # ── timeline ──
    # Active permits only, each in its type colour (user, 2026-12-17): expired-but-open
    # (overrun), scheduled and closed permits are no longer drawn. On JSL-HSR the expired
    # paper permits took the named rows with red stripes from 00:00 and the day's active work
    # sat under them; overdue permits are still counted in "On site now" and the exceptions.
    w0, w1 = ex.windowStart, ex.windowEnd
    rows: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
    for p in permits:
        end = timeline_active_end(p, now)
        if end is None:
            continue
        start = p.validFrom
        if start > now:
            # Working before its validity starts (00033: activated 17 Dec, valid from 18 Dec):
            # still work on site now, so it is drawn from when it went active.
            start = min(p.activatedAt or now, now)
        if end <= w0 or start >= w1:
            continue
        rows[p.areaId].append({
            "permitId": p.id, "number": p.number, "type": p.type, "kind": "active",
            "start": iso(start), "end": iso(end), "validTo": iso(p.validTo),
            "holder": p.receiverName, "_start": start, "_end": end,
        })
    zone_order = {z.id: (z.sortOrder if z.sortOrder is not None else 9999, z.name) for z in snap.zones}
    timeline = []
    for aid in sorted(rows, key=lambda a: zone_order.get(a, (99999, name(a or "", "~")))):
        placed, more = pack_lanes(rows[aid])
        for b in placed + more:
            b.pop("_start"), b.pop("_end")
        timeline.append({"areaId": aid, "areaName": name(aid or "", "Unassigned"), "bars": placed,
                         "hidden": len(more), "more": more})

    # ── type mix (on site now: working + expired-open) ──
    on_site = [p for p in permits if (p.status in WORKING_STATUSES and is_open(p)) or expired_open(p, now)]
    mix = Counter(p.type for p in on_site)
    type_mix = sorted(
        ({"type": t, "label": TYPE_LABEL.get(t, t), "count": n, "riskWeight": RISK_WEIGHT.get(t, 1.0),
          "load": round(n * RISK_WEIGHT.get(t, 1.0), 1)} for t, n in mix.items()),
        key=lambda m: (-m["load"], m["type"]),
    )

    # ── compliance ──
    def pct(num: int, den: int) -> float | None:
        return round(100.0 * num / den, 1) if den else None

    gas_active = [p for p in permits if p.status == "ACTIVE" and p.gasRequired]
    gas_ok = [p for p in gas_active if p.lastGasAt and not (p.gasRefreshDueBy and now > p.gasRefreshDueBy)]
    iso_permits = [p for p in permits if p.status in ("ISSUED", "ACTIVE") and p.isolationsTotal]
    iso_total = sum(p.isolationsTotal for p in iso_permits)
    iso_ok = iso_total - sum(p.isolationsUnverified for p in iso_permits)
    closed_w = [p for p in permits if p.closedAt and w0 <= p.closedAt < w1]
    closed_on_time = [p for p in closed_w if p.closedAt <= p.validTo + ON_TIME_GRACE]
    crew_running = [p for p in permits if p.status in RUNNING_STATUSES and is_open(p)]
    crew_total = sum(p.crewCount for p in crew_running)
    crew_exp = sum(p.crewCertExpiringCount for p in crew_running)
    flra_need = [p for p in permits if p.status == "ACTIVE" and p.flraRequired]
    flra_ok = [p for p in flra_need if p.hasActiveFlra]
    compliance = [
        {"key": "gas_on_time", "label": "Gas tests on time", "pct": pct(len(gas_ok), len(gas_active)),
         "num": len(gas_ok), "den": len(gas_active)},
        {"key": "isolations_verified", "label": "Isolations verified", "pct": pct(iso_ok, iso_total),
         "num": iso_ok, "den": iso_total},
        {"key": "approvals_in_sla", "label": "Approvals within SLA",
         "pct": pct(len(approvals) - len(past_sla), len(approvals)),
         "num": len(approvals) - len(past_sla), "den": len(approvals)},
        {"key": "closed_on_time", "label": "Closed on time", "pct": pct(len(closed_on_time), len(closed_w)),
         "num": len(closed_on_time), "den": len(closed_w)},
        {"key": "crew_competent", "label": "Crew competency current",
         "pct": pct(crew_total - crew_exp, crew_total), "num": crew_total - crew_exp, "den": crew_total},
        {"key": "flra_done", "label": "FLRA completed", "pct": pct(len(flra_ok), len(flra_need)),
         "num": len(flra_ok), "den": len(flra_need)},
    ]

    # ── contractors & people ──
    sev_by_permit: dict[str, list[str]] = defaultdict(list)
    for d in drafts:
        if d.permitId:
            sev_by_permit[d.permitId].append(d.severity)
    groups: dict[str, dict[str, Any]] = {}
    for p in crew_running:
        key = p.contractorCompanyId or ("name:" + (p.contractorName or "").strip().lower()
                                         if (p.contractorName or "").strip() else "in-house")
        g = groups.setdefault(key, {"companyId": p.contractorCompanyId, "name": None, "permits": 0,
                                    "workers": 0, "sev": [], "expiring": 0})
        co = ex.contractorCompanies.get(p.contractorCompanyId or "") if p.contractorCompanyId else None
        g["name"] = (co or {}).get("name") or (p.contractorName or "").strip() or "In-house"
        g["permits"] += 1
        g["workers"] += p.crewCheckedIn if uses_checkin else p.crewCount
        g["sev"].extend(sev_by_permit.get(p.id, []))
        g["expiring"] += p.crewCertExpiringCount
    contractors = []
    for g in groups.values():
        co = ex.contractorCompanies.get(g["companyId"] or "") or {}
        flag, fsev = None, None
        if (co.get("status") or "ACTIVE") != "ACTIVE":
            flag, fsev = f"Company {str(co.get('status')).lower()}", "critical"
        elif "critical" in g["sev"]:
            n = g["sev"].count("critical")
            flag, fsev = f"{n} critical exception{'s' if n != 1 else ''}", "critical"
        elif g["expiring"]:
            flag, fsev = f"{g['expiring']} card{'s' if g['expiring'] != 1 else ''} expiring", "warning"
        elif co.get("score") is not None and int(co["score"]) < 70:
            flag, fsev = f"Safety score {co['score']}", "warning"
        elif "high" in g["sev"]:
            flag, fsev = "Open high exception", "warning"
        contractors.append({"name": g["name"], "permits": g["permits"], "workers": g["workers"],
                            "flag": flag, "flagSeverity": fsev})
    contractors.sort(key=lambda c: (-c["workers"], c["name"]))

    signals = dict(ex.signals)
    signals.setdefault("weekly", [])
    signals.setdefault("expiryRate", {"expired": 0, "total": 0})

    return {
        "generatedAt": iso(now),
        "plant": {"id": snap.plantId, "name": ex.plantName, "location": ex.plantLocation},
        "filters": {"area": area, "shift": ex.shiftCode, "range": ex.rangeKey,
                    "windowStart": iso(w0), "windowEnd": iso(w1)},
        "shifts": [{"id": s.get("id"), "code": s["code"], "label": s.get("label"), "startHour": s["startHour"], "endHour": s["endHour"]}
                   for s in snap.shifts],
        "areas": [{"id": z.id, "name": z.name} for z in sorted(
            snap.zones, key=lambda z: (z.sortOrder if z.sortOrder is not None else 9999, z.name))],
        "brief": ex.brief,
        "kpis": kpis,
        "map": map_out,
        "exceptions": exceptions,
        "impairments": imps_out,
        "impairmentRules": ic.rule_cards([r for r in snap.impairmentRules if r.plantId in (None, snap.plantId)]),
        "pipeline": pipeline,
        "timeline": timeline,
        "typeMix": type_mix,
        "compliance": compliance,
        "contractors": contractors,
        "muster": {"workers": workers, "cardsExpiring7d": ex.cardsExpiring7d},
        "signals": signals,
        "setup": {"tablesReady": ex.tablesReady, "hasGeometry": map_out["hasGeometry"]},
    }


def drafts_for(snap: Snapshot) -> list[ExceptionDraft]:
    return evaluate_all(snap)


__all__ = ["Extras", "build", "drafts_for", "zero_baseline_delta", "pin_positions", "pack_lanes",
           "impairment_status"]
