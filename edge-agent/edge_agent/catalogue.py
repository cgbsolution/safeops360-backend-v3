"""Edge copy of the rule catalogue.

Source of truth: `safeops_360/prisma/apply-vision-ddl.ts` (the `RULES` array). The server sends
the effective thresholds per binding in the config payload; this copy supplies defaults when a
field is missing, the class requirements used for the heartbeat `capabilities`, and which rules
run on the edge at all. `tests/test_catalogue.py` checks it against the DDL file when the
frontend repo is next to this one.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RuleDef:
    code: str
    scope: str  # ZONE | CAMERA | SERVER
    zone_types: tuple[str, ...]
    classes: tuple[str, ...]  # requiredModelClasses
    conf: float
    dwell: float
    cooldown: float
    frames: int
    params: dict[str, Any] = field(default_factory=dict)
    escalate: bool = False
    edge: bool = True  # evaluated by the edge rule engine


RULES: dict[str, RuleDef] = {r.code: r for r in [
    RuleDef("PPE_HELMET_MISSING", "ZONE", ("PPE_REQUIRED", "HOT_WORK_AREA", "HEIGHT_WORK_AREA"),
            ("person", "no_helmet"), 0.5, 5, 120, 5, {"minFrameRatio": 0.6}),
    RuleDef("PPE_VEST_MISSING", "ZONE", ("PPE_REQUIRED", "VEHICLE_LANE"),
            ("person", "no_vest"), 0.5, 5, 120, 5, {"minFrameRatio": 0.6}),
    RuleDef("ZONE_INTRUSION", "ZONE", ("RESTRICTED",), ("person",), 0.5, 3, 300, 3,
            {"targets": ["person"]}),
    RuleDef("VEHICLE_PERSON_PROXIMITY", "CAMERA", ("VEHICLE_LANE",), ("person", "vehicle"),
            0.5, 0.5, 60, 2, {"proximityM": 3.0, "proximityPx": 120, "highBelowM": 1.5}, escalate=True),
    RuleDef("PEDESTRIAN_OFF_WALKWAY", "ZONE", ("PEDESTRIAN_LANE",), ("person",), 0.5, 5, 300, 3, {}),
    RuleDef("EXIT_BLOCKED", "ZONE", ("EXIT_KEEP_CLEAR",), ("object",), 0.4, 300, 1800, 10,
            {"overlapPct": 0.2}),
    RuleDef("PERSON_DOWN", "CAMERA", (), ("person",), 0.5, 10, 600, 10, {"aspectRatioMin": 1.3},
            escalate=True),
    RuleDef("SMOKE_FIRE", "CAMERA", (), ("smoke", "fire"), 0.5, 5, 600, 5,
            {"classes": ["smoke", "fire"]}, escalate=True),
    RuleDef("HOT_WORK_NO_PERMIT", "ZONE", ("HOT_WORK_AREA",), ("fire",), 0.5, 10, 900, 5,
            {"classes": ["fire", "welding_arc", "sparks"]}),
    RuleDef("WORK_AT_HEIGHT_NO_HARNESS", "ZONE", ("HEIGHT_WORK_AREA",), ("person", "harness"),
            0.5, 10, 300, 5, {"minFrameRatio": 0.6}),
    RuleDef("PHONE_NEAR_MACHINERY", "ZONE", ("MACHINE_GUARD", "VEHICLE_LANE"), ("person", "phone"),
            0.5, 5, 300, 5, {}),
    RuleDef("GUARD_ZONE_ENTRY_NO_LOTO", "ZONE", ("MACHINE_GUARD",), ("person",), 0.5, 3, 300, 3, {}),
    # Not evaluated by the frame rule engine: native events come from native_events.py, patrol
    # findings are produced on the server.
    RuleDef("NVR_NATIVE_EVENT", "CAMERA", (), (), 0.0, 0, 60, 1, {}, edge=False),
    RuleDef("PATROL_VLM", "SERVER", (), (), 0.0, 0, 0, 1, {}, edge=False),
]}

ZONE_TYPES = (
    "RESTRICTED", "PPE_REQUIRED", "VEHICLE_LANE", "PEDESTRIAN_LANE",
    "EXIT_KEEP_CLEAR", "HOT_WORK_AREA", "HEIGHT_WORK_AREA", "MACHINE_GUARD",
)

# Safety-critical rules that keep uplinking even when the licence is EXPIRED_LOCKED / INVALID /
# MISSING (licence.py degradation ladder).
SAFETY_CRITICAL_RULES = frozenset({"PERSON_DOWN", "SMOKE_FIRE"})

# Rules whose first segment is flushed as soon as the episode opens, so the server's real-time
# escalation is not delayed by up to maxEpisodeSec (the contract has no "event update").
EARLY_FLUSH_RULES = frozenset({"PERSON_DOWN", "SMOKE_FIRE"})


def rule_available(code: str, classes: set[str]) -> tuple[bool, str | None]:
    """A rule is AVAILABLE when every required class is produced by an installed, verified model.
    Never faked: with no PPE model, PPE rules are UNAVAILABLE and the engine skips them."""
    r = RULES.get(code)
    if r is None:
        return False, "unknown rule"
    if not r.edge:
        return (code == "NVR_NATIVE_EVENT"), (None if code == "NVR_NATIVE_EVENT" else "server-side rule")
    if code == "SMOKE_FIRE":
        # either class is enough: a fire-only or smoke-only model still confirms half the rule
        ok = bool({"smoke", "fire"} & classes)
        return ok, None if ok else "no model provides smoke/fire"
    if code == "HOT_WORK_NO_PERMIT":
        ok = bool({"fire", "welding_arc", "sparks"} & classes)
        return ok, None if ok else "no model provides fire/welding_arc/sparks"
    missing = [c for c in r.classes if c not in classes]
    if missing:
        return False, "missing model classes: " + ",".join(missing)
    return True, None
