"""Shared fixtures for tests/test_vision_pipeline_*.py (offline, no DB).

CATALOGUE mirrors the RULES array of safeops_360/prisma/apply-vision-ddl.ts (the
schema of record); `ddl_catalogue()` parses that file when the sibling repo is
checked out so a drift between the two fails a test instead of shipping.
TAXONOMY is the 40 active ObservationTaxonomy rows read off the live database
(read-only probe, 2026-11-30); MATRIX the SeverityMatrixRule base severities for
the pairs the catalogue uses.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

CATALOGUE: dict[str, dict] = {
    "PPE_HELMET_MISSING": dict(name="Helmet missing", stop=("UNSAFE_ACT", "PPE", "PPE_NOT_WORN"), severity="MEDIUM", auto=True, escalate=False, dwell=5),
    "PPE_VEST_MISSING": dict(name="Hi-vis vest missing", stop=("UNSAFE_ACT", "PPE", "PPE_NOT_WORN"), severity="MEDIUM", auto=True, escalate=False, dwell=5),
    "ZONE_INTRUSION": dict(name="Restricted zone intrusion", stop=("UNSAFE_ACT", "PROCEDURES", "PR_NOT_FOLLOWED"), severity="MEDIUM", auto=True, escalate=False, dwell=3),
    "VEHICLE_PERSON_PROXIMITY": dict(name="Vehicle–person proximity", stop=("UNSAFE_ACT", "POSITIONS_OF_PEOPLE", "PP_STRUCK_BY"), severity="HIGH", auto=True, escalate=True, dwell=0.5),
    "PEDESTRIAN_OFF_WALKWAY": dict(name="Pedestrian off walkway", stop=("UNSAFE_ACT", "POSITIONS_OF_PEOPLE", "PP_STRUCK_BY"), severity="LOW", auto=False, escalate=False, dwell=5),
    "EXIT_BLOCKED": dict(name="Emergency exit blocked", stop=("UNSAFE_CONDITION", "HOUSEKEEPING", "HK_BLOCKED_EGRESS"), severity="HIGH", auto=True, escalate=False, dwell=300),
    "PERSON_DOWN": dict(name="Person down", stop=("UNSAFE_ACT", "POSITIONS_OF_PEOPLE", "PP_FALLING_SAME_LEVEL"), severity="HIGH", auto=False, escalate=True, dwell=10),
    "SMOKE_FIRE": dict(name="Smoke / fire (secondary confirmation)", stop=("UNSAFE_CONDITION", "TOOLS_EQUIPMENT", "TE_UNSAFE_CONDITION"), severity="HIGH", auto=False, escalate=True, dwell=5),
    "HOT_WORK_NO_PERMIT": dict(name="Hot work without a valid permit", stop=("UNSAFE_ACT", "PROCEDURES", "PR_PERMIT_LOTO_BYPASSED"), severity="MEDIUM", auto=False, escalate=False, dwell=10),
    "WORK_AT_HEIGHT_NO_HARNESS": dict(name="Work at height without harness", stop=("UNSAFE_ACT", "PPE", "PPE_NOT_WORN"), severity="HIGH", auto=False, escalate=False, dwell=10),
    "PHONE_NEAR_MACHINERY": dict(name="Phone use near machinery", stop=("UNSAFE_ACT", "PROCEDURES", "PR_NOT_FOLLOWED"), severity="MEDIUM", auto=False, escalate=False, dwell=5),
    "GUARD_ZONE_ENTRY_NO_LOTO": dict(name="Guard-zone entry without LOTO", stop=("UNSAFE_ACT", "PROCEDURES", "PR_PERMIT_LOTO_BYPASSED"), severity="MEDIUM", auto=False, escalate=False, dwell=3),
    "NVR_NATIVE_EVENT": dict(name="NVR / camera native analytics event", stop=(None, None, None), severity="MEDIUM", auto=True, escalate=False, dwell=0),
    "PATROL_VLM": dict(name="Virtual safety walk finding", stop=(None, None, None), severity="LOW", auto=False, escalate=False, dwell=0),
}

_T = """ACT HOUSEKEEPING HK_IMPROPER_WASTE_DISPOSAL|ACT HOUSEKEEPING HK_NOT_CLEAN_AS_YOU_GO|ACT HOUSEKEEPING HK_OBSTRUCTING_PATH
|ACT POSITIONS_OF_PEOPLE PP_CAUGHT_IN_ON_BETWEEN|ACT POSITIONS_OF_PEOPLE PP_CONTACT_ELECTRICAL|ACT POSITIONS_OF_PEOPLE PP_CONTACT_TEMPERATURE
|ACT POSITIONS_OF_PEOPLE PP_FALLING_DIFFERENT_LEVEL|ACT POSITIONS_OF_PEOPLE PP_FALLING_SAME_LEVEL|ACT POSITIONS_OF_PEOPLE PP_OVEREXERTION
|ACT POSITIONS_OF_PEOPLE PP_STRIKING_AGAINST|ACT POSITIONS_OF_PEOPLE PP_STRUCK_BY|ACT PPE PPE_NOT_WORN|ACT PPE PPE_REMOVED_DURING_TASK
|ACT PPE PPE_WORN_INCORRECTLY|ACT PROCEDURES PR_DEVIATED_FROM_SOP|ACT PROCEDURES PR_NOT_FOLLOWED|ACT PROCEDURES PR_PERMIT_LOTO_BYPASSED
|ACT REACTIONS_OF_PEOPLE RP_ADJUSTED_PPE|ACT REACTIONS_OF_PEOPLE RP_ATTACHED_GROUNDS|ACT REACTIONS_OF_PEOPLE RP_CHANGED_POSITION
|ACT REACTIONS_OF_PEOPLE RP_REARRANGED_JOB|ACT REACTIONS_OF_PEOPLE RP_STOPPED_JOB|ACT TOOLS_EQUIPMENT TE_IMPROVISED_TOOL
|ACT TOOLS_EQUIPMENT TE_USED_INCORRECTLY|ACT TOOLS_EQUIPMENT TE_WRONG_TOOL|CONDITION HOUSEKEEPING HK_BLOCKED_EGRESS
|CONDITION HOUSEKEEPING HK_CLUTTER_DEBRIS|CONDITION HOUSEKEEPING HK_DAMAGED_FLOORING|CONDITION HOUSEKEEPING HK_POOR_LIGHTING
|CONDITION HOUSEKEEPING HK_SPILL_NOT_CLEANED|CONDITION PPE PPE_DAMAGED_OR_EXPIRED|CONDITION PPE PPE_NOT_AVAILABLE
|CONDITION PPE PPE_WRONG_SPEC|CONDITION PROCEDURES PR_INADEQUATE_OR_OUTDATED|CONDITION PROCEDURES PR_NOT_AVAILABLE
|CONDITION PROCEDURES PR_NOT_UNDERSTOOD|CONDITION TOOLS_EQUIPMENT TE_DAMAGED|CONDITION TOOLS_EQUIPMENT TE_GUARD_MISSING
|CONDITION TOOLS_EQUIPMENT TE_OVERDUE_MAINTENANCE|CONDITION TOOLS_EQUIPMENT TE_UNSAFE_CONDITION"""
TAXONOMY: set[tuple[str, str, str]] = {tuple(x.split()) for x in _T.replace("\n", "").split("|")}  # type: ignore[misc]
STOP_ROWS = [
    {"axis": a, "categoryCode": c, "categoryLabel": c.title(), "subCategoryCode": s, "subCategoryLabel": s,
     "stopReferenceCode": "STOP"}
    for a, c, s in sorted(TAXONOMY)
]

MATRIX: dict[tuple[str, str, str], str] = {
    ("ACT", "PPE", "PPE_NOT_WORN"): "MEDIUM",
    ("ACT", "PROCEDURES", "PR_NOT_FOLLOWED"): "MEDIUM",
    ("ACT", "POSITIONS_OF_PEOPLE", "PP_STRUCK_BY"): "HIGH",
    ("CONDITION", "HOUSEKEEPING", "HK_BLOCKED_EGRESS"): "HIGH",
    ("ACT", "PROCEDURES", "PR_PERMIT_LOTO_BYPASSED"): "CRITICAL",
    ("ACT", "POSITIONS_OF_PEOPLE", "PP_FALLING_SAME_LEVEL"): "MEDIUM",
    ("CONDITION", "TOOLS_EQUIPMENT", "TE_UNSAFE_CONDITION"): "HIGH",
}


def axis(obs_type: str) -> str:
    return "ACT" if obs_type.endswith("_ACT") else "CONDITION"


def rule_row(code: str, **over) -> SimpleNamespace:
    c = CATALOGUE[code]
    t, cat, sub = c["stop"]
    base = dict(code=code, name=c["name"], stopObservationType=t, stopCategoryCode=cat, stopSubCategoryCode=sub,
                defaultSeverity=c["severity"], defaultDwellSec=c["dwell"], autoPromoteEligible=c["auto"],
                escalate=c["escalate"], promoteTo="OBSERVATION")
    base.update(over)
    return SimpleNamespace(**base)


DDL_PATH = Path(__file__).resolve().parents[2] / "safeops_360" / "prisma" / "apply-vision-ddl.ts"


def ddl_catalogue() -> dict[str, dict] | None:
    """{code: {stop, severity, auto, escalate}} parsed from the DDL, or None."""
    if not DDL_PATH.exists():
        return None
    src = DDL_PATH.read_text(encoding="utf-8")
    body = src[src.index("const RULES: Rule[] = ["):src.index("async function seedRules")]
    out = {}
    for block in re.findall(r"\{ code: \"([A-Z_]+)\".*?escalate: (true|false) \}", body, flags=re.S):
        code = block[0]
        chunk = body[body.index(f'code: "{code}"'):]
        chunk = chunk[:chunk.index("escalate:") + 20]

        def grab(key: str, text: str = chunk) -> str | None:
            m = re.search(rf"{key}: (null|\"([^\"]*)\"|true|false)", text)
            if not m:
                return None
            return None if m.group(1) == "null" else (m.group(2) if m.group(2) is not None else m.group(1))

        out[code] = {"stop": (grab("obsType"), grab("cat"), grab("sub")), "severity": grab("severity"),
                     "auto": grab("autoPromote") == "true", "escalate": grab("escalate") == "true"}
    return out
