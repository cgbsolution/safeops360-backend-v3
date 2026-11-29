"""Deterministic observation drafts per Vision rule (pure; no DB, no network).

Every candidate gets a template draft the moment it is created, whatever the
enrichment setting. On an air-gapped site this IS the observation text, so it
is written as product copy: what was seen, where, when, how many people, and
what the PTW/LOTO context said — never who (no identification, ever).

Contract (docs/vision/ARCHITECTURE.md §7, PHASE0_DIAGNOSTIC A8/A9):
  • the description is always ≥ 50 characters (the BBS quality gate on at-risk
    observations, services/bbs_quality.py);
  • the STOP pair comes from the rule catalogue (VisionRuleDef, seeded by
    prisma/apply-vision-ddl.ts) and is never invented here — NVR_NATIVE_EVENT
    takes its pair from the binding, PATROL_VLM from the (clamped) enrichment
    finding;
  • severity on the draft is the candidate's (context-adjusted) severity; the
    observation severity is re-resolved from the matrix at promotion.

Also home to the small time helpers the pipeline shares (plant-local zone,
naive→aware UTC), because they are pure and every other module imports this one.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any

TEMPLATE_VERSION = 1
MIN_DESCRIPTION = 50  # mirrors services/bbs_quality.MIN_AT_RISK_DESCRIPTION
SEVERITY_ORDER = ("LOW", "MEDIUM", "HIGH", "CRITICAL")

# The catalogue fallback when a binding gives NVR_NATIVE_EVENT no STOP mapping:
# an unspecified camera-analytics event is treated as "procedure not followed"
# (an act), and the draft says the mapping was defaulted so the reviewer fixes it.
NVR_DEFAULT_STOP = ("UNSAFE_ACT", "PROCEDURES", "PR_NOT_FOLLOWED")
# Patrol findings with no usable classification.
PATROL_DEFAULT_STOP = ("UNSAFE_CONDITION", "HOUSEKEEPING", "HK_CLUTTER_DEBRIS")

# Fixed offsets for the zones this product ships to, used only when the host has
# no tz database (Windows dev boxes without `tzdata`). Production (Linux) uses
# zoneinfo. Unknown names fall back to UTC rather than guessing.
_FIXED_OFFSETS = {
    "Asia/Kolkata": (330, "IST"), "Asia/Calcutta": (330, "IST"), "UTC": (0, "UTC"),
    "Etc/UTC": (0, "UTC"), "Asia/Dubai": (240, "GST"), "Asia/Singapore": (480, "SGT"),
    "Europe/London": (0, "GMT"),
}


# ── time helpers ─────────────────────────────────────────────────────────────
def as_utc(dt: datetime | None) -> datetime | None:
    """Aware UTC. Naive values are UTC by platform convention (Prisma-created
    business tables are `timestamp without time zone`, written in UTC)."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def naive_utc(dt: datetime) -> datetime:
    return as_utc(dt).replace(tzinfo=None)  # type: ignore[union-attr]


def local_tz(name: str | None) -> tzinfo:
    name = (name or "Asia/Kolkata").strip()
    try:
        from zoneinfo import ZoneInfo  # noqa: PLC0415

        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 — no tz database on this host
        minutes, label = _FIXED_OFFSETS.get(name, (0, "UTC"))
        return timezone(timedelta(minutes=minutes), label)


def tz_label(tz: tzinfo, at: datetime) -> str:
    if getattr(tz, "key", "") in ("Asia/Kolkata", "Asia/Calcutta"):
        return "IST"
    try:
        label = at.astimezone(tz).tzname()
    except Exception:  # noqa: BLE001
        label = None
    if label and label[0] in "+-":  # zoneinfo spells unnamed offsets "+04"
        label = f"UTC{label}"
    return label or "UTC"


def severity_rank(sev: str | None) -> int:
    return SEVERITY_ORDER.index(sev) if sev in SEVERITY_ORDER else 1


def max_severity(*sevs: str | None) -> str:
    known = [s for s in sevs if s in SEVERITY_ORDER]
    return max(known, key=SEVERITY_ORDER.index) if known else "MEDIUM"


# ── inputs ───────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class RuleInfo:
    """The slice of VisionRuleDef a draft needs (decoupled from the ORM row)."""

    code: str
    name: str
    stop_type: str | None
    stop_category: str | None
    stop_sub: str | None
    default_severity: str = "MEDIUM"
    default_dwell_sec: float = 5

    @classmethod
    def of(cls, row: Any) -> RuleInfo:
        return cls(
            code=row.code, name=row.name, stop_type=row.stopObservationType,
            stop_category=row.stopCategoryCode, stop_sub=row.stopSubCategoryCode,
            default_severity=row.defaultSeverity or "MEDIUM",
            default_dwell_sec=float(row.defaultDwellSec or 0),
        )


@dataclass
class DraftInputs:
    rule: RuleInfo
    camera_name: str
    area_id: str | None
    area_name: str | None
    first_seen: datetime
    last_seen: datetime
    tz_name: str = "Asia/Kolkata"
    zone_name: str | None = None
    zone_type: str | None = None
    sub_location: str | None = None
    equipment_label: str | None = None
    track_count: int = 1
    event_count: int = 1
    severity: str = "MEDIUM"
    context_flags: list[str] = field(default_factory=list)
    context: dict[str, Any] = field(default_factory=dict)
    candidate_number: str | None = None
    binding_params: dict[str, Any] = field(default_factory=dict)
    distance_m: float | None = None
    native_event: str | None = None
    finding: dict[str, Any] | None = None   # PATROL_VLM: a clamped enrichment finding


# ── per-rule copy ────────────────────────────────────────────────────────────
# (title, what-was-seen sentence, immediate action). {n} people, {who} "1 person"
# / "3 people", {where} zone-or-area phrase.
_COPY: dict[str, tuple[str, str, str]] = {
    "PPE_HELMET_MISSING": (
        "Safety helmet not worn — {where}",
        "{who} seen without a safety helmet inside a PPE-required zone",
        "Stop the work, have helmets put on before anyone re-enters the zone, and brief the crew on "
        "the zone's PPE requirement.",
    ),
    "PPE_VEST_MISSING": (
        "High-visibility vest not worn — {where}",
        "{who} seen without a high-visibility vest inside a zone that requires one",
        "Have hi-vis vests put on before re-entering the zone and check that vests are available at the "
        "entry point.",
    ),
    "ZONE_INTRUSION": (
        "Restricted zone entered — {where}",
        "{who} entered a restricted zone during its active hours",
        "Clear the restricted zone, confirm the barrier and signage are intact, and find out why it was entered.",
    ),
    "VEHICLE_PERSON_PROXIMITY": (
        "Vehicle–pedestrian proximity — {where}",
        "A person and a moving vehicle came closer than the safe separation distance{dist}",
        "Stop vehicle movement in the lane, separate pedestrians from vehicles and review the traffic "
        "management plan for this area.",
    ),
    "PEDESTRIAN_OFF_WALKWAY": (
        "Pedestrian outside the marked walkway — {where}",
        "{who} walked outside the marked pedestrian lane",
        "Remind the crew to use the marked walkway and check whether the walkway is obstructed.",
    ),
    "EXIT_BLOCKED": (
        "Emergency exit obstructed — {where}",
        "An object was left inside the keep-clear zone of an emergency exit for longer than {dwell}",
        "Clear the exit route now and find out who left the material there.",
    ),
    "PERSON_DOWN": (
        "Person down — {where}",
        "A person was seen lying on the ground and not moving for longer than {dwell}",
        "Check on the person immediately and start the site's emergency response if needed. SafeOps Vision "
        "supplements and does not replace the site's emergency response.",
    ),
    "SMOKE_FIRE": (
        "Smoke or flame seen by camera — {where}",
        "Smoke or flame was detected on camera (a secondary confirmation only — it does not replace the "
        "fire detection system or alarms)",
        "Verify on site and raise the alarm under the site emergency procedure if confirmed.",
    ),
    "HOT_WORK_NO_PERMIT": (
        "Hot work without a valid permit — {where}",
        "Hot work (flame, sparks or a welding arc) was seen in a hot-work area",
        "Stop the hot work until a valid hot-work permit with an assigned fire watch covers this area.",
    ),
    "WORK_AT_HEIGHT_NO_HARNESS": (
        "Work at height without a harness — {where}",
        "{who} seen working at height with no harness detected",
        "Bring the person down safely; do not resume until a harness is worn and anchored.",
    ),
    "PHONE_NEAR_MACHINERY": (
        "Phone use near machinery — {where}",
        "{who} seen using a phone inside a machinery or vehicle zone",
        "Remind the person of the no-phone rule near moving machinery and vehicles.",
    ),
    "GUARD_ZONE_ENTRY_NO_LOTO": (
        "Machine guard zone entered — {where}",
        "{who} entered a machine-guard zone{equipment}",
        "Stop the machine, get the person clear, and confirm the LOTO procedure is applied before any "
        "further entry.",
    ),
    "NVR_NATIVE_EVENT": (
        "Camera analytics event — {where}",
        "The camera / NVR raised a {native} analytics event",
        "Check the footage and the location, and record the actual condition found.",
    ),
    "PATROL_VLM": (
        "Virtual safety walk finding — {where}",
        "The scheduled virtual safety walk flagged a condition on this camera's view",
        "Check the location and correct the condition.",
    ),
}

_CONTEXT_COPY: dict[str, str] = {
    "NO_ACTIVE_PERMIT": "No live hot-work permit covered this area at the time.",
    "PERMIT_VALID_FIREWATCH_UNCONFIRMED": (
        "A live hot-work permit ({permits}) covered the area, but no fire watch was recorded on it."
    ),
    "NO_ACTIVE_ISOLATION": "No active LOTO isolation was recorded on the linked equipment.",
    "EQUIPMENT_NOT_LINKED": "The zone has no equipment link, so the isolation state could not be checked.",
    "SIMOPS_OVERLAP": (
        "Two or more permits ({permits}) were live in this area at the same time (simultaneous operations)."
    ),
    "PERMIT_PPE_REQUIRED": "The live permit ({permits}) also lists this PPE as required.",
}


def _who(n: int) -> str:
    n = max(1, int(n or 1))
    return "1 person" if n == 1 else f"{n} people"


def _dur(sec: float) -> str:
    sec = max(0, int(sec or 0))
    if sec >= 120:
        return f"{sec // 60} minutes"
    return f"{sec} seconds"


def _where(inp: DraftInputs) -> str:
    bits = [b for b in (inp.zone_name, inp.area_name) if b]
    return " · ".join(dict.fromkeys(bits)) or inp.camera_name


def _when(inp: DraftInputs) -> str:
    tz = local_tz(inp.tz_name)
    a, b = as_utc(inp.first_seen).astimezone(tz), as_utc(inp.last_seen).astimezone(tz)  # type: ignore[union-attr]
    label = tz_label(tz, a)
    day = a.strftime("%d %b %Y").lstrip("0")
    if (b - a).total_seconds() < 60:
        return f"at {a:%H:%M} {label} on {day}"
    if a.date() == b.date():
        return f"between {a:%H:%M} and {b:%H:%M} {label} on {day}"
    return f"between {a:%H:%M} {label} on {day} and {b:%H:%M} on {b.strftime('%d %b %Y').lstrip('0')}"


def _permit_numbers(ctx: dict[str, Any], key: str = "livePermits") -> str:
    nums = [p.get("number") for p in ((ctx.get("ptw") or {}).get(key) or []) if p.get("number")]
    return ", ".join(nums[:4]) or "on record"


def stop_for(inp: DraftInputs) -> tuple[str, str, str, bool]:
    """(observationType, categoryCode, subCategoryCode, defaulted) for the draft."""
    r = inp.rule
    if r.code == "NVR_NATIVE_EVENT" or not (r.stop_type and r.stop_category and r.stop_sub):
        stop = (inp.binding_params or {}).get("stop") or {}
        t, c, s = stop.get("observationType"), stop.get("categoryCode"), stop.get("subCategoryCode")
        if t and c and s:
            return t, c, s, False
        if r.code == "PATROL_VLM":
            f = inp.finding or {}
            if f.get("observationType") and f.get("categoryCode") and f.get("subCategoryCode"):
                return f["observationType"], f["categoryCode"], f["subCategoryCode"], False
            return (*PATROL_DEFAULT_STOP, True)
        return (*NVR_DEFAULT_STOP, True)
    return r.stop_type, r.stop_category, r.stop_sub, False


def context_sentences(flags: list[str], ctx: dict[str, Any]) -> list[str]:
    out = []
    for flag in flags:
        text = _CONTEXT_COPY.get(flag)
        if text:
            out.append(text.format(permits=_permit_numbers(ctx)))
    return out


def draft(inp: DraftInputs) -> dict[str, Any]:
    """The deterministic draft observation for a candidate."""
    code = inp.rule.code
    title_f, seen_f, action = _COPY.get(code, _COPY["NVR_NATIVE_EVENT"])
    obs_type, cat, sub, defaulted = stop_for(inp)
    fmt = {
        "where": _where(inp), "who": _who(inp.track_count),
        "dwell": _dur(inp.rule.default_dwell_sec),
        "dist": f" (about {inp.distance_m:.1f} m)" if inp.distance_m else "",
        "equipment": f" around {inp.equipment_label}" if inp.equipment_label else "",
        "native": (inp.native_event or "camera").replace("_", " ").lower(),
    }
    title = title_f.format(**fmt)[:120]
    seen = seen_f.format(**fmt)
    if code == "PATROL_VLM" and inp.finding:
        title = (inp.finding.get("title") or title)[:120]
        seen = (inp.finding.get("description") or seen).rstrip(".")

    place = f"in {inp.area_name}" if inp.area_name else "on site"
    if inp.zone_name:
        place += f", zone “{inp.zone_name}”"
    if inp.sub_location:
        place += f" ({inp.sub_location})"
    parts = [
        f"{seen}.",
        f"Recorded by camera {inp.camera_name} {place} {_when(inp)}.",
    ]
    if inp.event_count > 1:
        parts.append(f"{inp.event_count} detections were merged into this finding.")
    parts.extend(context_sentences(inp.context_flags, inp.context))
    if defaulted:
        parts.append("The STOP classification was defaulted — confirm it before accepting.")
    if inp.candidate_number:
        parts.append(f"Camera finding {inp.candidate_number}.")
    description = " ".join(p.strip() for p in parts if p.strip())
    if len(description) < MIN_DESCRIPTION:  # defensive: every template above is longer
        description += " Detected by SafeOps Vision camera monitoring; verify on site."
    return {
        "source": "TEMPLATE",
        "templateVersion": TEMPLATE_VERSION,
        "ruleCode": code,
        "title": title,
        "description": description[:2000],
        "observationType": obs_type,
        "categoryCode": cat,
        "subCategoryCode": sub,
        "stopDefaulted": defaulted,
        "severity": inp.severity if inp.severity in SEVERITY_ORDER else inp.rule.default_severity,
        "areaId": inp.area_id,
        "immediateAction": action,
        "secondaryFindings": [],
    }


__all__ = [
    "DraftInputs", "MIN_DESCRIPTION", "NVR_DEFAULT_STOP", "PATROL_DEFAULT_STOP", "RuleInfo",
    "SEVERITY_ORDER", "TEMPLATE_VERSION", "as_utc", "context_sentences", "draft", "local_tz",
    "max_severity", "naive_utc", "severity_rank", "stop_for", "tz_label",
]
