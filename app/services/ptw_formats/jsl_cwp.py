"""JSL Hisar "Common Work Permit (Ref.- IS 17893:2023)", plant HRD & CRD.

The client's paper form, transcribed as data so the digital permit can mirror
it section for section:

  FRONT   type of work (tick all that apply) · work description (dates, shift
          General / A / B / C, location, department, contractor / agency) · 13
          safety checks (Yes / No / NA) · LOTO / isolation table · gas test log ·
          persons on the job (height fitness) · declaration (Receiver, Issuer,
          Area In-charge, each with department) · permit closure (7 ticks + 3
          signatures) · handover / extension (max 4 h, same workers only, 6 rules)
          · "Very Important" notes · emergency
  BACK    precaution blocks A (all jobs) … I (cold work), each line Done / NA;
          ★ = critical · other precautions · checklist verified by

Two versions of the paper exist, and a stored record keeps the one it was made on
(PermitFormRecord.formatVersion), so it is always shown and checked with its own wording:
  1  the client's draft of 2026-12-03. Safety check 11 = legal & other requirements,
     12 = gas test, 13 = back side; shorter back side; [V] = "JSL to validate".
  2  the final form (client, 2026-12-09). Check 11 = gas test, 12 = back side,
     13 = energy sources isolated (LOTO); General shift; department and contractor /
     agency lines; reworded checks and back side with new lines in every block but A.
New permits are always made on VERSION; spec(version) gives a version's wording.

Everything here is pure (no DB, no I/O) and unit-tested in
tests/test_ptw_jsl_cwp.py. The service layer (service.py) turns a record into
Permit rows; the scan reader (jsl_scan.py) turns a photo into a record.

Interpretations the paper leaves open, decided here and listed in the docs:
  * NA on a ★ line needs a reason (the paper says "no work until done").
  * A "No" on a front safety check stops the permit (version 1: except check 11,
    "If no, please specify", where a written specification is accepted).
  * Excavation gas testing is "where required": prompted, not forced.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

FORMAT_CODE = "JSL_CWP"
VERSION = 2          # the paper new permits are made on
VERSIONS = (1, 2)    # every version a stored record may carry
WORKFLOW_RECORD_TYPE = "JSL_CWP"

MAX_HOURS = 8
EXTENSION_MAX_HOURS = 4
MAX_PERSONS = 30
MAX_LOTO_ROWS = 20
MAX_GAS_ROWS = 20
MAX_HANDOVER_ROWS = 10

HEADER = {
    "organisation": "Jindal Stainless Limited, Hisar",
    "plantLine": "Plant – HRD & CRD",
    "title": "COMMON WORK PERMIT (Ref.- IS 17893:2023)",
    "docNo": "-",
    "revNo": "-",
    "docDate": "-",
    "copies": "Copies: Original – Field Copy, Duplicate – Book Copy",
}
HEADER_V1 = {**HEADER, "title": "COMMON WORK PERMIT (As per IS 17893:2023)",
             "copies": "Copies: Original – Book Copy, Duplicate – Field Copy"}
UNITS = ["HRD", "CRD"]
# The plant this paper form was made for. Its units (HRD / CRD), letterhead and emergency numbers
# apply there only; every other plant gets the same form under its own name, with no unit to tick.
HOME_PLANT_CODES = frozenset({"JSL-HSR"})
SHIFTS = ["GENERAL", "A", "B", "C"]
SHIFTS_V1 = ["A", "B", "C"]
SHIFT_LABELS = {"GENERAL": "General", "A": "A", "B": "B", "C": "C"}
# What a reader or a person may write for a shift → its code.
_SHIFT_ALIASES = {"G": "GENERAL", "GEN": "GENERAL", "GENERAL": "GENERAL", "GS": "GENERAL"}


def clean_shift(v: Any) -> str | None:
    """'A' / 'a' / 'General' / 'Gen' / 'G' → a SHIFTS code, else None."""
    s = re.sub(r"[^A-Z]", "", str(v or "").upper().replace("SHIFT", ""))
    s = _SHIFT_ALIASES.get(s, s)
    return s if s in SHIFTS else None

# ── TYPE OF WORK ───────────────────────────────────────────────────────────
# permitType / hazard: the codebase's own vocabularies (app.models.permit), so
# competency, analytics and the control center keep working on these permits.
WORK_TYPES: list[dict[str, Any]] = [
    {"code": "HOT_WORK", "label": "Hot Work", "block": "B", "permitType": "HOT_WORK", "hazard": "HOT_WORK"},
    {"code": "COLD_WORK", "label": "Cold / General Work", "block": "I", "permitType": "GENERAL_COLD", "hazard": "GENERAL"},
    {"code": "WORK_AT_HEIGHT", "label": "Work at Height", "block": "C", "permitType": "WORK_AT_HEIGHT", "hazard": "WORK_AT_HEIGHT"},
    {"code": "CONFINED_SPACE", "label": "Confined Space Entry", "block": "E", "permitType": "CONFINED_SPACE", "hazard": "CONFINED_SPACE"},
    {"code": "EXCAVATION", "label": "Excavation", "block": "D", "permitType": "EXCAVATION", "hazard": "EXCAVATION"},
    {"code": "ELECTRICAL_SHUTDOWN", "label": "Electrical Shutdown", "block": "F", "permitType": "ELECTRICAL_LOTO", "hazard": "ELECTRICAL_LOTO"},
    # Gantry work is work at height on a de-energised crane; it borrows that
    # type for competency and the register.
    {"code": "EOT_CRANE_GANTRY", "label": "EOT Crane Gantry", "block": "G", "permitType": "WORK_AT_HEIGHT", "hazard": "WORK_AT_HEIGHT"},
    {"code": "LIFTING_RIGGING", "label": "Lifting / Rigging", "block": "H", "permitType": "LIFTING", "hazard": "LIFTING"},
    {"code": "OTHER", "label": "Other", "block": None, "permitType": "GENERAL_COLD", "hazard": "GENERAL"},
]
WORK_TYPE_BY_CODE = {w["code"]: w for w in WORK_TYPES}
GAS_TEST_REQUIRED = frozenset({"HOT_WORK", "CONFINED_SPACE"})
GAS_TEST_PROMPTED = frozenset({"EXCAVATION"})
HEIGHT_PASS_REQUIRED = frozenset({"WORK_AT_HEIGHT", "EOT_CRANE_GANTRY"})
LOTO_ROWS_REQUIRED = frozenset({"ELECTRICAL_SHUTDOWN", "EOT_CRANE_GANTRY"})
LOTO_ROWS_PROMPTED = frozenset({"CONFINED_SPACE"})
# Most severe first: picks Permit.type, which keys the register, numbering and
# competency. Same order as app.services.ptw_hazards._RISK_RANK.
_TYPE_RANK = ["CONFINED_SPACE", "HOT_WORK", "WORK_AT_HEIGHT", "EXCAVATION", "ELECTRICAL_LOTO", "LIFTING", "GENERAL_COLD"]

# ── SAFETY CHECKS (front, Yes / No / NA) ───────────────────────────────────
# detail: a write-in on the line. detailWhen: which answer makes it required.
# role: what the rules use the line for, so they follow its meaning, not its number
# (the gas test is line 12 on the draft and line 11 on the final form).
SAFETY_CHECKS: list[dict[str, Any]] = [
    {"code": "S1", "no": 1, "role": "HIRA",
     "text": "HIRA/JSA for the job has been carried out and attached with this Work Permit.",
     "detail": "HIRA/JSA Document No.", "detailWhen": "YES"},
    {"code": "S2", "no": 2, "text": "Safe access and egress to/from the work location are available."},
    {"code": "S3", "no": 3, "text": "All potential hazards and corresponding control measures have been communicated "
                                    "to all personnel involved in the job."},
    {"code": "S4", "no": 4, "text": "All identified control measures have been implemented and verified at the work location."},
    {"code": "S5", "no": 5, "text": "Emergency Response Plan and necessary emergency arrangements are available at the "
                                    "work location."},
    {"code": "S6", "no": 6, "text": "All personnel involved in the job are adequately trained, competent and authorised."},
    {"code": "S7", "no": 7, "role": "PPE",
     "text": "All required PPEs, as identified in HIRA/JSA, have been provided and are in good condition.",
     "detail": "PPEs (specify)", "detailWhen": "YES"},
    {"code": "S8", "no": 8, "text": "All equipment, machinery, tools and lifting accessories required for the job have "
                                    "been inspected and found safe and fit for use."},
    {"code": "S9", "no": 9, "text": "Nearby fire-fighting equipment has been identified, is readily accessible and is in "
                                    "good condition."},
    {"code": "S10", "no": 10, "role": "HEIGHT",
     "text": "All personnel involved in the job are medically fit for the assigned work. (Valid Height Fitness "
             "Certificate available, wherever applicable.)"},
    {"code": "S11", "no": 11, "role": "GAS",
     "text": "Gas testing / atmospheric monitoring has been carried out wherever required (Hot Work, Confined Space, "
             "Excavation, etc.) and results recorded below."},
    {"code": "S12", "no": 12, "role": "BACK_SIDE", "naAllowed": False,
     "text": "The job-specific checklist on the reverse side of this Work Permit has been completed, as applicable to "
             "the category of work selected above."},
    {"code": "S13", "no": 13, "role": "LOTO",
     "text": "All applicable energy sources have been identified, isolated and locked / tagged (LOTO), and "
             "effectiveness of isolation has been verified wherever required."},
]
SAFETY_CHECKS_V1: list[dict[str, Any]] = [
    {"code": "S1", "no": 1, "role": "HIRA", "text": "HIRA/JSA has been carried out for this job & attached with this permit",
     "detail": "HIRA/JSA Doc. No.", "detailWhen": "YES"},
    {"code": "S2", "no": 2, "text": "Whether safe access to work location is provided?"},
    {"code": "S3", "no": 3, "text": "Are all the potential hazards & control measures communicated to crews?"},
    {"code": "S4", "no": 4, "text": "Have all the control measures been taken & are evident at work place?"},
    {"code": "S5", "no": 5, "text": "Is Emergency Response Plan available at work location?"},
    {"code": "S6", "no": 6, "text": "Are all the involved crews trained & authorised?"},
    {"code": "S7", "no": 7, "role": "PPE", "text": "Have all required PPEs as per job been provided & are in good condition?",
     "detail": "PPEs provided (please specify)", "detailWhen": "YES"},
    {"code": "S8", "no": 8, "text": "Are all the involved equipment / machines inspected & in good condition?"},
    {"code": "S9", "no": 9, "text": "Are all nearby fire equipment identified & in good condition?"},
    {"code": "S10", "no": 10, "role": "HEIGHT", "text": "Are all involved crews medically fit? (Height Pass valid for work at height)"},
    {"code": "S11", "no": 11, "role": "LEGAL", "text": "Have all legal & other requirements involved been identified?",
     "detail": "If no, please specify", "detailWhen": "NO", "noAllowed": True},
    {"code": "S12", "no": 12, "role": "GAS", "text": "Gas test / atmosphere check done where required (hot work, confined space, excavation) and recorded below?"},
    {"code": "S13", "no": 13, "role": "BACK_SIDE", "text": "Checklist on the BACK side completed for every type of work ticked above?", "naAllowed": False},
]
SAFETY_CHECK_BY_CODE = {c["code"]: c for c in SAFETY_CHECKS}
CHECK_ANSWERS = ("YES", "NO", "NA")


def check_code(checks: list[dict[str, Any]], role: str) -> str | None:
    """The code of the line with that role on a version's form, e.g. GAS → 'S11'."""
    return next((c["code"] for c in checks if c.get("role") == role), None)


# ── LOTO / ISOLATION ───────────────────────────────────────────────────────
# The codes are the platform's isolation types (ptw_scan.ISOLATION_TYPES); the labels are
# the energy sources the paper names.
LOTO_HEADING = "LOTO / ISOLATION (if required, mention in detail)"
LOTO_SOURCE_HINT = ("Energy source / service / equipment to be isolated (e.g. Electrical, Gas, Process Water, "
                    "Hydraulic Oil, Compressed Air, Chemicals, Mechanical Energy, etc.)")
LOTO_CONTROL_TYPES = [
    {"code": "ELECTRICAL", "label": "Electrical"},
    {"code": "FLUID", "label": "Gas / process water / chemicals"},
    {"code": "HYDRAULIC", "label": "Hydraulic oil"},
    {"code": "PNEUMATIC", "label": "Compressed air"},
    {"code": "MECHANICAL", "label": "Mechanical energy"},
    {"code": "STEAM", "label": "Steam"},
]
LOTO_CONTROL_TYPES_V1 = [
    {"code": "ELECTRICAL", "label": "Electrical"},
    {"code": "MECHANICAL", "label": "Mechanical"},
    {"code": "PNEUMATIC", "label": "Pneumatic"},
    {"code": "HYDRAULIC", "label": "Hydraulic"},
    {"code": "FLUID", "label": "Process fluid / gas"},
    {"code": "STEAM", "label": "Steam"},
]
LOTO_CONFIRMATION = ("I hereby confirm that the identified energy sources have been isolated, locked and tagged, "
                     "wherever applicable, and effectiveness of isolation verified.")
LOTO_CONFIRMATION_V1 = ("I hereby confirm that above isolation & precautions have been taken, "
                        "the equipment has been isolated.")

# ── GAS TEST / ATMOSPHERE LOG ──────────────────────────────────────────────
GAS_HEADING = "GAS TEST / ATMOSPHERE LOG (before issue and at every extension)"
GAS_LIMITS = {
    "o2Min": 19.5, "o2Max": 23.0,
    "lelHotWorkMax": 0.0, "lelOtherMax": 5.0,
}
GAS_LIMITS_NOTE = ("Ref.- IS 17893:2023 cl. 6.2 (limits) & Annex B-6.7: O2 min. 19.5 % (above 23 % = enrichment, "
                   "hazardous); LEL zero for hot work, 5 % or less for entry; toxic gases below TLV.")
GAS_LIMITS_NOTE_V1 = ("Limits per IS 17893:2023 cl. 6.2 & Annex B-6.7: O2 min. 19.5 % (above 23 % = oxygen "
                      "enrichment, hazardous); LEL zero for hot work, 5 % or less for entry without hot work; "
                      "toxic gases below TLV. Activity-specific limits [JSL to validate].")
# The form says "Below TLV of the gas (specify)" and gives no values. These are
# the defaults the rest of the platform already uses (wizard-config.ts); the
# tester can type the TLV that applies. [JSL to validate]
TOXIC_GAS_DEFAULT_TLV_PPM = {"CO": 35.0, "H2S": 10.0, "SO2": 2.0, "NH3": 25.0, "CL2": 0.5}
GAS_PHASES = ("BEFORE_ISSUE", "EXTENSION", "RETEST")

# ── PERSONS ON THE JOB ─────────────────────────────────────────────────────
PERSONS_HEADING = "PERSONS ON THE JOB / कार्य करने वाले व्यक्ति"
PERSONS_NOTE = "Height Fitness (Yes / NA): a valid Height Fitness Certificate"
PERSONS_NOTE_V1 = "Ht fit = medically fit for work at height"
HEIGHT_FIT_LABEL = "Height fitness"
HEIGHT_FIT_LABEL_V1 = "Ht fit"

# ── WORK DESCRIPTION ───────────────────────────────────────────────────────
WORK_DESCRIPTION_HEADING = "WORK DESCRIPTION (filled by Permit Receiver)"
TYPE_OF_WORK_HEADING = "TYPE OF WORK (tick all that apply; complete the matching checklist(s) on the BACK side)"

# ── DECLARATION ────────────────────────────────────────────────────────────
DECLARATION = (
    "I hereby confirm that I have read and understood this Work Permit, the associated HIRA/JSA and the applicable "
    "safety precautions. I shall ensure that all prescribed control measures are implemented and maintained "
    "throughout the job."
)
DECLARATION_V1 = (
    "I certify that I have read and verified this work permit. I am aware of all risks mentioned in HIRA/JSA. "
    "I commit that I will adhere to all safety rules mentioned in the work permit as well as all control "
    "measures mentioned in HIRA/JSA. I / We have read and understood all the work-related instructions and "
    "precautions mentioned on the back side of this work permit, and ensure that they are followed "
    "throughout the job."
)
DECLARATION_HEADING = "DECLARATION OF PERMIT RECEIVER, PERMIT ISSUER & AREA IN-CHARGE"
SIGNATORIES = [
    {"code": "receiver", "label": "Permit Receiver (Executor)"},
    {"code": "issuer", "label": "Permit Issuer"},
    {"code": "areaIncharge", "label": "Area In-charge"},
]

# ── PERMIT CLOSURE ─────────────────────────────────────────────────────────
CLOSURE_HEADING = "PERMIT CLOSURE / कार्य समाप्ति"
CLOSURE_ITEMS: list[dict[str, Any]] = [
    {"code": "JOB_COMPLETED", "text": "Job completed"},
    {"code": "TOOLS_REMOVED", "text": "Tools & material removed"},
    {"code": "HOUSEKEEPING", "text": "Housekeeping done"},
    {"code": "PERSONS_WITHDRAWN", "text": "Persons withdrawn"},
    {"code": "GUARDS_REINSTATED", "text": "Guards reinstated", "naAllowed": True},
    {"code": "LOTO_REMOVED", "text": "LOTO removed", "naAllowed": True},
    {"code": "FINAL_INSPECTION", "text": "Final inspection done"},
]
CLOSURE_ITEMS_V1: list[dict[str, Any]] = [
    *CLOSURE_ITEMS[:5],
    {"code": "LOTO_REMOVED", "text": "LOTO removed / re-energised by authorised person", "naAllowed": True},
    {"code": "FINAL_INSPECTION", "text": "Final inspection done / area safe"},
]
CLOSURE_ITEM_CODES = [c["code"] for c in CLOSURE_ITEMS]

# ── HANDOVER / EXTENSION ───────────────────────────────────────────────────
HANDOVER_HEADING = "PERMIT HANDOVER / EXTENSION (Allowed 4 hours only, and only if the workers are the same.)"
HANDOVER_RULES = [
    "Extension shall be permitted only for the same job and at the same work location.",
    "Personnel involved in the job shall remain unchanged.",
    "All identified hazards and safety control measures shall be reviewed and verified as effective.",
    "No change in working conditions or scope of work shall be permitted without reassessment and fresh authorisation.",
    "Gas testing shall be repeated wherever applicable.",
    "Extension shall be permitted only after revalidation and approval by the Permit Issuer.",
]

# ── VERY IMPORTANT (foot of the front) ─────────────────────────────────────
IMPORTANT_NOTES = [
    "If any installed Radiography Testing (RT) source / equipment is located in or near the work area, the Permit "
    "Receiver shall consult the Radiation Safety Officer (RSO) and ensure that all prescribed radiation safety "
    "precautions are verified and implemented before starting the job.",
    "Safety requirements specified under Section A – General (Applicable to All Jobs) shall be complied with for all "
    "categories of work covered under Sections B to I, along with the respective job-specific safety precautions.",
]

EMERGENCY_NOTE = ("EMERGENCY (fire alarm / siren): all permits stand cancelled. Stop work, make safe, go to "
                  "assembly point; a fresh permit is needed.")
EMERGENCY_CONTACTS = [
    {"unit": "HRD", "numbers": ["2220", "2221", "9896095074"]},
    {"unit": "CRD", "numbers": ["3419", "3240", "9896437855"]},
]

# ── BACK SIDE: PRECAUTIONS CHECKLIST ───────────────────────────────────────
BACK_NOTE = ("Tick Done or NA for every item of each block that applies. ★ = critical item: an NA on it needs "
             "a reason.")
BACK_NOTE_V1 = ("Tick Done or NA for every item of each block that applies. ★ = critical: no work until done. "
                "[V] = JSL to validate.")
OTHER_PRECAUTIONS_HEADING = "OTHER PRECAUTIONS / REMARKS (to be filled by Receiver)"


def _items(prefix: str, rows: list[tuple[str, bool, bool]]) -> list[dict[str, Any]]:
    return [{"code": f"{prefix}{i}", "text": t, "critical": c, "validate": v} for i, (t, c, v) in enumerate(rows, 1)]


def _items2(prefix: str, rows: list[tuple[str, bool]]) -> list[dict[str, Any]]:
    """The final form has no "JSL to validate" lines."""
    return _items(prefix, [(t, c, False) for t, c in rows])


# The final form (version 2), as printed; ★ lines are critical.
BLOCKS: list[dict[str, Any]] = [
    {"code": "A", "title": "GENERAL – ALL JOBS", "workTypes": "ALL", "items": _items2("A", [
        ("SOPs, WIs and applicable safety guidelines are available and followed at the work location", False),
        ("HIRA/JSA done before start; control measures followed by crews", False),
        ("Toolbox talk conducted before the start of work", False),
        ("Required PPE provided and being worn by all crews", False),
        ("All involved crews are trained & authorised for the activity", False),
        ("Rescue arrangements in place and known to all crews", False),
        ("Work supervised throughout by a competent supervisor", False),
        ("Workplace inspected for existing hazards; area barricaded", False),
        ("Any change in job conditions, identified hazards or any abnormality shall be immediately communicated to "
         "the Permit Issuer. Work shall remain suspended until the situation has been reassessed and the necessary "
         "precautionary measures have been implemented and verified.", False),
        ("Permit not for more than 8 hrs; entered in DPR, told to next shift", False),
        ("All unsafe acts, unsafe conditions, near misses and incidents shall be reported promptly in accordance "
         "with the established reporting procedure.", False),
    ])},
    {"code": "B", "title": "HOT WORK", "workTypes": ["HOT_WORK"], "items": _items2("B", [
        ("Welding set, cables and holders sound; correctly earthed", True),
        ("Fire extinguisher at site; fire watcher assigned", True),
        ("Combustibles within 35 ft removed or covered", True),
        ("Gas test done, LEL zero; recorded in gas test log", True),
        ("Nearby equipment, pipelines, drains and openings checked for flammable materials, oil residues and "
         "vapours", True),
        ("Flashback arrestors on cutting set; cylinders upright and tied", True),
        ("Sparks controlled using fire-resistant screens / blankets; floor wetted wherever appropriate; nearby drains "
         "and openings protected; cables and gas / oil pipelines below or near the hot-work area covered with fire "
         "blankets, wherever applicable", False),
        ("Welding / cutting hoses, regulators and gas connections inspected and found leak-free; flashback arrestors "
         "fitted and checked for proper functioning; cylinders kept away from heat and ignition sources", False),
        ("Fire detectors / sprinklers status known; area watched 60 min after work", False),
    ])},
    {"code": "C", "title": "WORK AT HEIGHT", "workTypes": ["WORK_AT_HEIGHT"], "items": _items2("C", [
        ("Workers medically fit with valid Height Pass", True),
        ("Scaffold / platform sound and tagged; ladder tied; safe access", True),
        ("Full body harness, double lanyard, secure anchorage / lifeline", True),
        ("Full body harness, lanyards, lifeline and anchorage points inspected and found safe and suitable for the "
         "intended work", False),
        ("Both lanyards of the safety harness anchored overhead and secured separately to independent anchorage "
         "points", False),
        ("Guard rail and toe board; fragile roof covered; edge protected", False),
        ("Area below barricaded; no person below", True),
        ("Tools tied or in bags; no throwing of material", True),
        ("Weather OK (no rain / high wind); adequate lighting", False),
        ("Nearby moving machinery / cranes isolated from all power sources, LOTO applied, and stoppers provided "
         "wherever required", False),
        ("Nearby live electrical lines / conductors identified; necessary isolation carried out and safe clearance "
         "ensured", False),
        ("Rescue arrangement ready at work place", False),
    ])},
    {"code": "D", "title": "EXCAVATION", "workTypes": ["EXCAVATION"], "items": _items2("D", [
        ("Underground cables, pipelines and other utilities identified; necessary clearances obtained and isolation "
         "carried out wherever required", True),
        ("Hand digging adopted near underground cables, pipelines and other utilities, wherever applicable", True),
        ("Excavation barricaded on all sides; warning signs displayed and adequate lighting provided during night "
         "work", True),
        ("Suitable sloping / shoring / benching provided based on excavation depth and soil conditions", True),
        ("Safe access and exit provided; suitable ladder provided, extending at least 1 m above ground level, "
         "wherever applicable", True),
        ("Gas testing carried out before entry wherever hazardous gases or oxygen deficiency may be present; "
         "confined-space entry requirements followed for deep trenches, wherever applicable", False),
        ("Excavated soil / material kept at least 1 m away from the excavation edge; vehicles / equipment kept at a "
         "safe distance and stop blocks provided wherever required", False),
        ("Nearby structures protected against undermining / collapse; water accumulation / inflow controlled through "
         "suitable drainage / dewatering arrangements", False),
        ("Temporary electrical cables for lighting, pumps and other equipment properly routed through safe passages "
         "and protected against mechanical damage, water and vehicle movement", False),
    ])},
    {"code": "E", "title": "CONFINED SPACE ENTRY", "workTypes": ["CONFINED_SPACE"], "items": _items2("E", [
        ("Equipment and all connected energy / material sources positively isolated, blinded / disconnected wherever "
         "required, and LOTO applied", True),
        ("Space emptied and cleaned; entry danger board displayed", True),
        ("Gas testing (O2, flammable and toxic gases) conducted before entry; retesting / continuous monitoring "
         "carried out as required", True),
        ("Adequate ventilation provided; suitable flameproof equipment used wherever required", True),
        ("24 V low-voltage lighting provided; flameproof electrical equipment and ELCB protection provided wherever "
         "required", True),
        ("Entrants provided with harness and lifeline; respirator / SCBA used as required", True),
        ("Standby attendant at entry throughout, no other duty", True),
        ("Effective communication maintained between entrants and standby attendant", True),
        ("Rescue arrangement and retrieval equipment ready", True),
        ("Entry / exit register maintained; confined space verified clear of personnel before closure", False),
        ("Adequate earthing / grounding provided to the shell, duct line, vessel or other equipment, wherever "
         "applicable", False),
        ("Overhead loose materials / objects checked and removed, where applicable", False),
        ("Protruding / projecting objects checked and removed or adequately protected, if any", False),
        ("Electrical equipment checked and found free from damage, with earthing and ELCB protection, where "
         "applicable", False),
    ])},
    {"code": "F", "title": "ELECTRICAL SHUTDOWN", "workTypes": ["ELECTRICAL_SHUTDOWN"], "items": _items2("F", [
        ("Equipment identified by name and tag no.; confirmed with area operator", True),
        ("Job done only by authorised person", True),
        ("Breaker racked out / fuse removed; back-feed isolated", True),
        ("LOTO lock and tag on main switch; DANGER board displayed", True),
        ("Equipment isolated, de-energized, and absence of voltage verified using a proven voltage tester", True),
        ("Line discharged; temporary earthing where required", False),
        ("Electrical PPE, insulated tools, rubber gloves and insulating mats provided and used as required; hands "
         "kept dry", False),
        ('Concerned departments informed; "do not switch on" notice displayed', False),
        ("Relevant circuit breakers switched OFF, isolated and secured with LOTO, wherever required", False),
        ("Stored electrical energy in capacitors, UPS, VFDs and other equipment safely discharged; absence of residual "
         "voltage verified before commencement of work, wherever applicable", False),
    ])},
    {"code": "G", "title": "EOT CRANE GANTRY", "workTypes": ["EOT_CRANE_GANTRY"], "items": _items2("G", [
        ("Non-DSL side: mechanical stoppers provided on the LT track on both sides of the work location, at a "
         "suitable distance, wherever required", True),
        ("DSL side: electrical power supply of neighbouring EOT cranes on both sides of the work location, including "
         "the DSL supply, isolated and LOTO applied, wherever required", True),
        ("Only designated fixed ladder / staircase used for EOT crane access; climbing on columns or gantry "
         "structures is prohibited", True),
        ("Full body harness secured to approved anchorage points; guardrails available wherever applicable", True),
        ("Area below barricaded; no other agency / person permitted to work in the affected area", True),
        ("Operators of all cranes in the bay informed; effective communication established", False),
        ("Tools and dismantled components safely lowered, and replacement components safely lifted using suitable "
         "lifting arrangements; throwing is strictly prohibited", False),
        ("Rescue arrangements, including necessary equipment and trained personnel, available and ready at the work "
         "location", False),
        ("Valid Height Fitness Certificate / Height Pass verified for all personnel engaged in work at height", False),
    ])},
    {"code": "H", "title": "LIFTING / SHIFTING & RIGGING", "workTypes": ["LIFTING_RIGGING"], "items": _items2("H", [
        ("Lifting plan prepared and available; lifting tools and tackles tested and certified, with SWL and test "
         "validity displayed", False),
        ("All tools and tackles inspected and found free from defects or unsafe conditions", False),
        ("Ground conditions and overhead power lines checked; lifting and travel path clear of obstructions", False),
        ("No person permitted under suspended load; lifting area properly barricaded", True),
        ("Competent signaller / rigger assigned and effective communication established", False),
    ])},
    {"code": "I", "title": "COLD / GENERAL (SHOP FLOOR) WORK", "workTypes": ["COLD_WORK"], "items": _items2("I", [
        ("Machine / equipment stopped and isolated; LOTO applied and guards / safety devices ensured in place", True),
        ("Safe access and good housekeeping ensured; slip, trip and fall hazards controlled", False),
        ("Vehicle / pedestrian movement and nearby operations controlled", False),
        ("In case the job involves work at height, hot work or confined-space entry, applicable job-specific safety "
         "precautions implemented", False),
        ("Floor openings, open pits and trenches securely covered or barricaded, wherever applicable", False),
    ])},
]

# The client's draft (version 1): kept so permits made on it read as they were made.
BLOCKS_V1: list[dict[str, Any]] = [
    {"code": "A", "title": "GENERAL – ALL JOBS", "workTypes": "ALL", "items": _items("A", [
        ("SOPs, WI & safety guidelines of the job followed at location", False, False),
        ("HIRA/JSA done before start; control measures followed by crews", False, False),
        ("Toolbox talk conducted before the start of work", False, False),
        ("Required PPE provided and being worn by all crews", False, False),
        ("All involved crews are trained & authorised for the activity", False, False),
        ("Rescue arrangements in place and known to all crews", False, False),
        ("Work supervised throughout by a competent supervisor", False, False),
        ("Workplace inspected for existing hazards; area barricaded", False, False),
        ("Any change / abnormality communicated to Permit Issuer", False, False),
        ("Permit not for more than 8 hrs; entered in DPR, told to next shift", False, False),
        ("Unsafe act / condition, near miss or injury reported; none hidden", False, False),
    ])},
    {"code": "B", "title": "HOT WORK", "workTypes": ["HOT_WORK"], "items": _items("B", [
        ("Welding set, cables and holders sound; correctly earthed", True, False),
        ("Fire extinguisher at site; fire watcher assigned", True, False),
        ("Combustibles within 35 ft removed or covered", True, True),
        ("Gas test done, LEL zero; recorded in gas test log", True, False),
        ("Flammable / oil traps in nearby equipment and pipes checked", True, False),
        ("Flashback arrestors on cutting set; cylinders upright and tied", True, False),
        ("Sparks arrested; floor wetted / fire sheet; drains and openings covered", False, False),
        ("Fire detectors / sprinklers status known; area watched 60 min after work", False, False),
    ])},
    {"code": "C", "title": "WORK AT HEIGHT", "workTypes": ["WORK_AT_HEIGHT"], "items": _items("C", [
        ("Workers medically fit with valid Height Pass", True, False),
        ("Scaffold / platform sound and tagged; ladder tied; safe access", True, False),
        ("Full body harness, double lanyard, secure anchorage / lifeline", True, False),
        ("Guard rail and toe board; fragile roof covered; edge protected", False, False),
        ("Area below barricaded; no person below", True, False),
        ("Tools tied or in bags; no throwing of material", True, False),
        ("Weather OK (no rain / high wind); adequate lighting", False, False),
        ("Nearby crane / machine off, stoppers placed; live lines made safe", False, False),
        ("Rescue arrangement ready at work place", False, False),
    ])},
    {"code": "D", "title": "EXCAVATION", "workTypes": ["EXCAVATION"], "items": _items("D", [
        ("Clearances for cables / pipes / utilities valid; live lines off", True, False),
        ("Hand digging near underground utilities", True, False),
        ("Barricade on all sides; warning signs; light at night", True, False),
        ("Sloping / shoring / benching as per depth", True, True),
        ("Safe entry and exit; ladder 1 m above ground", True, False),
        ("Gas test before entry if gas possible; deep trench = confined space", False, True),
        ("Spoil kept 1 m from edge; vehicles kept away with stop blocks", False, False),
        ("Nearby structures protected; water inflow prevented", False, False),
    ])},
    {"code": "E", "title": "CONFINED SPACE ENTRY", "workTypes": ["CONFINED_SPACE"], "items": _items("E", [
        ("Equipment isolated, blinded / disconnected; LOTO applied", True, False),
        ("Space emptied and cleaned; entry danger board displayed", True, False),
        ("Gas test O2, LEL, toxic before entry; retest", True, False),
        ("Ventilation arranged; flameproof type for flammables", True, False),
        ("Lighting 24 V flameproof; ELCB on electrics", True, False),
        ("Entrants in harness with lifeline; respirator / SCBA as needed", True, False),
        ("Standby attendant at entry throughout, no other duty", True, False),
        ("Communication between entrants and attendant", True, False),
        ("Rescue arrangement and retrieval equipment ready", True, False),
        ("Entry / exit register kept; space confirmed empty before box-up", False, False),
    ])},
    {"code": "F", "title": "ELECTRICAL SHUTDOWN", "workTypes": ["ELECTRICAL_SHUTDOWN"], "items": _items("F", [
        ("Equipment identified by name and tag no.; confirmed with area operator", True, False),
        ("Job done only by authorised person", True, False),
        ("Breaker racked out / fuse removed; back-feed isolated", True, False),
        ("LOTO lock and tag on main switch; DANGER board displayed", True, False),
        ("Absence of voltage proved with approved tester", True, False),
        ("Line discharged; temporary earthing where required", False, False),
        ("Rubber gloves / mat and insulated tools; no wet hands", False, False),
        ('Concerned departments informed; "do not switch on" notice displayed', False, False),
    ])},
    {"code": "G", "title": "EOT CRANE GANTRY", "workTypes": ["EOT_CRANE_GANTRY"], "items": _items("G", [
        ("Crane power and main supply (DSL) off at cabin; LOTO fitted", True, False),
        ("Neighbouring crane and its supply off; strong stoppers both ends", True, False),
        ("Only fixed crane ladder used; no climbing on columns / gantry", True, False),
        ("Full body harness anchored; guard rails on platform", True, False),
        ("Area below cordoned; no other agency working on crane", True, False),
        ("Operators of all cranes in bay informed; communication set", False, False),
        ("Tools / motor lowered with sound ropes, never thrown", False, False),
        ("Rescue arrangement ready; Height Pass valid", False, False),
    ])},
    {"code": "H", "title": "LIFTING / SHIFTING & RIGGING", "workTypes": ["LIFTING_RIGGING"], "items": _items("H", [
        ("Lifting plan prepared; certified tackles, SWL and test date displayed", False, False),
        ("Ground and overhead power lines checked; path clear", False, False),
        ("No person under suspended load; area barricaded", True, False),
        ("Signaller / rigger assigned; communication established", False, False),
    ])},
    {"code": "I", "title": "COLD / GENERAL (SHOP FLOOR) WORK", "workTypes": ["COLD_WORK"], "items": _items("I", [
        ("Machine stopped, isolated and locked; guards in place", True, False),
        ("Safe access; housekeeping; no slip / trip hazard", False, False),
        ("Vehicle / pedestrian movement and nearby operations controlled", False, False),
        ("Tick matching type if height, excavation, hot or confined work involved", False, False),
    ])},
]
BLOCK_BY_CODE = {b["code"]: b for b in BLOCKS}
ITEM_BY_CODE = {i["code"]: (b["code"], i) for b in BLOCKS for i in b["items"]}
BACK_ANSWERS = ("DONE", "NA")
CHECKLIST_VERIFIERS = ["Permit Receiver (Executor)", "Permit Issuer", "Area In-charge", "Gas Tester (if required)"]
CHECKLIST_COMPLETED_LABEL = "All applicable blocks completed"

# Everything that differs between the two papers. Rules, codes and limits are shared.
_SPECS: dict[int, dict[str, Any]] = {
    1: {"header": HEADER_V1, "shifts": SHIFTS_V1, "safetyChecks": SAFETY_CHECKS_V1,
        "lotoControlTypes": LOTO_CONTROL_TYPES_V1, "lotoConfirmation": LOTO_CONFIRMATION_V1,
        "gasLimitsNote": GAS_LIMITS_NOTE_V1, "personsNote": PERSONS_NOTE_V1, "heightFitLabel": HEIGHT_FIT_LABEL_V1,
        "declaration": DECLARATION_V1, "closureItems": CLOSURE_ITEMS_V1, "backNote": BACK_NOTE_V1,
        "blocks": BLOCKS_V1, "handoverRules": [], "importantNotes": [],
        # Lines the draft did not have.
        "hasDepartment": False, "hasContractor": False, "signatoryDepartments": False},
    2: {"header": HEADER, "shifts": SHIFTS, "safetyChecks": SAFETY_CHECKS,
        "lotoControlTypes": LOTO_CONTROL_TYPES, "lotoConfirmation": LOTO_CONFIRMATION,
        "gasLimitsNote": GAS_LIMITS_NOTE, "personsNote": PERSONS_NOTE, "heightFitLabel": HEIGHT_FIT_LABEL,
        "declaration": DECLARATION, "closureItems": CLOSURE_ITEMS, "backNote": BACK_NOTE,
        "blocks": BLOCKS, "handoverRules": HANDOVER_RULES, "importantNotes": IMPORTANT_NOTES,
        "hasDepartment": True, "hasContractor": True, "signatoryDepartments": True},
}


def spec(version: int | None = None) -> dict[str, Any]:
    """A version's wording; None or an unknown version = the current paper."""
    return _SPECS.get(version or VERSION) or _SPECS[VERSION]


def home_plant(plant_code: str | None) -> bool:
    """True at Jindal Hisar (or when no plant is given): HRD / CRD units and its letterhead apply."""
    return plant_code is None or plant_code in HOME_PLANT_CODES


def definition(plant_code: str | None = None, plant_name: str | None = None,
               version: int | None = None) -> dict[str, Any]:
    """The whole form as JSON, for the web form, the scan review and print. At a plant other than
    Jindal Hisar the header carries that plant's name and there are no units or HRD / CRD numbers.
    `version`: the paper a stored record was made on (default: the current one)."""
    d = _definition(version)
    if not home_plant(plant_code):
        d["header"] = {**d["header"], "organisation": plant_name or d["header"]["organisation"], "plantLine": ""}
        d["units"] = []
        d["emergencyContacts"] = []
    return d


def _definition(version: int | None = None) -> dict[str, Any]:
    sp = spec(version)
    return {
        "code": FORMAT_CODE, "version": version if version in _SPECS else VERSION,
        "header": sp["header"], "units": UNITS, "shifts": sp["shifts"],
        "shiftLabels": {s: SHIFT_LABELS.get(s, s) for s in sp["shifts"]},
        "maxHours": MAX_HOURS, "extensionMaxHours": EXTENSION_MAX_HOURS, "maxPersons": MAX_PERSONS,
        "typeOfWorkHeading": TYPE_OF_WORK_HEADING, "workDescriptionHeading": WORK_DESCRIPTION_HEADING,
        "hasDepartment": sp["hasDepartment"], "hasContractor": sp["hasContractor"],
        "signatoryDepartments": sp["signatoryDepartments"],
        "workTypes": WORK_TYPES, "gasTestRequired": sorted(GAS_TEST_REQUIRED),
        "gasTestPrompted": sorted(GAS_TEST_PROMPTED), "heightPassRequired": sorted(HEIGHT_PASS_REQUIRED),
        "lotoRowsRequired": sorted(LOTO_ROWS_REQUIRED),
        "safetyChecks": sp["safetyChecks"], "lotoHeading": LOTO_HEADING, "lotoSourceHint": LOTO_SOURCE_HINT,
        "lotoControlTypes": sp["lotoControlTypes"], "lotoConfirmation": sp["lotoConfirmation"],
        "gasHeading": GAS_HEADING, "gasLimits": GAS_LIMITS, "gasLimitsNote": sp["gasLimitsNote"],
        "toxicGasDefaultTlvPpm": TOXIC_GAS_DEFAULT_TLV_PPM,
        "personsHeading": PERSONS_HEADING, "personsNote": sp["personsNote"], "heightFitLabel": sp["heightFitLabel"],
        "declarationHeading": DECLARATION_HEADING, "declaration": sp["declaration"], "signatories": SIGNATORIES,
        "closureHeading": CLOSURE_HEADING, "closureItems": sp["closureItems"],
        "handoverHeading": HANDOVER_HEADING, "handoverRules": sp["handoverRules"],
        "importantNotes": sp["importantNotes"],
        "emergencyNote": EMERGENCY_NOTE, "emergencyContacts": EMERGENCY_CONTACTS,
        "backNote": sp["backNote"], "blocks": sp["blocks"], "checklistVerifiers": CHECKLIST_VERIFIERS,
        "checklistCompletedLabel": CHECKLIST_COMPLETED_LABEL, "otherPrecautionsHeading": OTHER_PRECAUTIONS_HEADING,
    }


# ── derived facts ──────────────────────────────────────────────────────────
def clean_work_types(codes: Any) -> list[str]:
    out: list[str] = []
    for c in codes if isinstance(codes, list) else []:
        c = str(c).upper()
        if c in WORK_TYPE_BY_CODE and c not in out:
            out.append(c)
    # Paper order, so the record reads like the form.
    return [w["code"] for w in WORK_TYPES if w["code"] in out]


def applicable_blocks(work_types: list[str]) -> list[str]:
    """A always, then the block of every ticked type, in paper order."""
    wanted = {"A"} | {WORK_TYPE_BY_CODE[w]["block"] for w in work_types if WORK_TYPE_BY_CODE[w]["block"]}
    return [b["code"] for b in BLOCKS if b["code"] in wanted]


def base_permit_type(work_types: list[str]) -> str:
    types = {WORK_TYPE_BY_CODE[w]["permitType"] for w in work_types}
    for t in _TYPE_RANK:
        if t in types:
            return t
    return "GENERAL_COLD"


def extra_hazards(work_types: list[str]) -> list[str]:
    """Hazards beyond the base type's own (ptw_hazards vocabulary)."""
    base = base_permit_type(work_types)
    base_hazard = {"GENERAL_COLD": "GENERAL"}.get(base, base)
    out: list[str] = []
    for w in work_types:
        h = WORK_TYPE_BY_CODE[w]["hazard"]
        if h != base_hazard and h not in out:
            out.append(h)
    return out


def gas_test_required(work_types: list[str]) -> bool:
    return bool(set(work_types) & GAS_TEST_REQUIRED)


def gas_test_applies(work_types: list[str], gas_rows: list[dict[str, Any]] | None = None) -> bool:
    """Required for hot work / confined space; for excavation only once a reading is logged."""
    return gas_test_required(work_types) or bool(set(work_types) & GAS_TEST_PROMPTED and gas_rows)


def height_pass_required(work_types: list[str]) -> bool:
    return bool(set(work_types) & HEIGHT_PASS_REQUIRED)


def _num(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(str(v).replace("%", "").replace("ppm", "").strip())
    except (TypeError, ValueError):
        return None


@dataclass
class GasVerdict:
    ok: bool
    problems: list[str]


def gas_row_verdict(row: dict[str, Any], *, hot_work: bool) -> GasVerdict:
    """One gas log row against the IS 17893 limits printed on the form."""
    probs: list[str] = []
    o2, lel = _num(row.get("o2")), _num(row.get("lel"))
    if o2 is None:
        probs.append("O2 % not recorded")
    elif o2 < GAS_LIMITS["o2Min"]:
        probs.append(f"O2 {o2:g} % is below {GAS_LIMITS['o2Min']:g} % (oxygen deficient)")
    elif o2 > GAS_LIMITS["o2Max"]:
        probs.append(f"O2 {o2:g} % is above {GAS_LIMITS['o2Max']:g} % (oxygen enrichment)")
    lel_max = GAS_LIMITS["lelHotWorkMax"] if hot_work else GAS_LIMITS["lelOtherMax"]
    if lel is None:
        probs.append("LEL % not recorded")
    elif lel > lel_max:
        probs.append(f"LEL {lel:g} % is above {lel_max:g} %" + (" (hot work needs zero)" if hot_work else ""))
    ppm, tlv = _num(row.get("toxicPpm")), _num(row.get("toxicTlv"))
    gas = (row.get("toxicGas") or "").strip()
    if ppm is not None:
        if tlv is None:
            tlv = TOXIC_GAS_DEFAULT_TLV_PPM.get(gas.upper().replace(" ", ""))
        if tlv is None:
            probs.append(f"No TLV given for {gas or 'the toxic gas'}")
        elif ppm >= tlv:
            probs.append(f"{gas or 'Toxic gas'} {ppm:g} ppm is not below its TLV {tlv:g} ppm")
    return GasVerdict(not probs, probs)


def gas_readings_payload(row: dict[str, Any]) -> list[dict[str, Any]]:
    """Gas log row → PermitGasTestReading.readings (the platform's shape)."""
    out = []
    for key, param, unit in (("o2", "O2", "%"), ("lel", "LEL", "%")):
        v = _num(row.get(key))
        if v is not None:
            out.append({"parameter": param, "value": v, "unit": unit})
    v = _num(row.get("toxicPpm"))
    if v is not None:
        out.append({"parameter": (row.get("toxicGas") or "TOXIC").strip().upper()[:12], "value": v, "unit": "ppm"})
    return out


def gas_plan_parameters(work_types: list[str], gas_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    hot = "HOT_WORK" in work_types
    params = [
        {"parameter": "O2", "lowLimit": GAS_LIMITS["o2Min"], "highLimit": GAS_LIMITS["o2Max"], "unit": "%"},
        {"parameter": "LEL", "lowLimit": 0.0, "highLimit": GAS_LIMITS["lelHotWorkMax"] if hot else GAS_LIMITS["lelOtherMax"], "unit": "%"},
    ]
    seen = set()
    for r in gas_rows:
        gas = (r.get("toxicGas") or "").strip().upper()
        if not gas or gas in seen:
            continue
        seen.add(gas)
        tlv = _num(r.get("toxicTlv")) or TOXIC_GAS_DEFAULT_TLV_PPM.get(gas.replace(" ", ""))
        params.append({"parameter": gas[:12], "lowLimit": 0.0, "highLimit": tlv, "unit": "ppm"})
    return params


# ── record cleaning ────────────────────────────────────────────────────────
def _s(v: Any, n: int = 500) -> str | None:
    if v is None or isinstance(v, (dict, list)):
        return None
    s = re.sub(r"\s+", " ", str(v)).strip()
    return s[:n] or None


def _yn(v: Any) -> str | None:
    s = (_s(v, 4) or "").upper()
    return {"Y": "Y", "YES": "Y", "N": "N", "NO": "N"}.get(s)


def clean_record(raw: dict[str, Any] | None, version: int | None = None) -> dict[str, Any]:
    """Whatever the browser or the scan sends → the stored shape. Unknown keys and codes
    are dropped; nothing is invented. `version`: the paper the record is on (its back-side
    lines and shifts); default the current one."""
    r = raw if isinstance(raw, dict) else {}
    sp = spec(version)
    blocks = {b["code"]: b for b in sp["blocks"]}
    wt = clean_work_types(r.get("workTypes"))
    checks = {}
    for code, a in (r.get("safetyChecks") or {}).items() if isinstance(r.get("safetyChecks"), dict) else []:
        if code not in SAFETY_CHECK_BY_CODE or not isinstance(a, dict):
            continue
        ans = (_s(a.get("answer"), 4) or "").upper()
        checks[code] = {"answer": ans if ans in CHECK_ANSWERS else None, "detail": _s(a.get("detail"), 300)}
    loto_in = r.get("loto") if isinstance(r.get("loto"), dict) else {}
    rows = []
    for x in (loto_in.get("rows") or [])[:MAX_LOTO_ROWS]:
        if not isinstance(x, dict):
            continue
        control = _s(x.get("control"), 200)
        if not control and not _s(x.get("lockNo"), 60):
            continue
        ctype = (_s(x.get("controlType"), 20) or "").upper()
        rows.append({
            "controlType": ctype if ctype in {c["code"] for c in LOTO_CONTROL_TYPES} else None,
            "control": control, "lockNo": _s(x.get("lockNo"), 60), "tagged": _yn(x.get("tagged")),
            "remarks": _s(x.get("remarks"), 300),
        })
    sheet = (_s(loto_in.get("sheetAttached"), 4) or "").upper()
    gas = []
    for g in (r.get("gasLog") or [])[:MAX_GAS_ROWS]:
        if not isinstance(g, dict):
            continue
        row = {
            "at": _s(g.get("at"), 32), "o2": _num(g.get("o2")), "lel": _num(g.get("lel")),
            "toxicGas": _s(g.get("toxicGas"), 24), "toxicPpm": _num(g.get("toxicPpm")), "toxicTlv": _num(g.get("toxicTlv")),
            "testerName": _s(g.get("testerName"), 120), "testerUserId": _s(g.get("testerUserId"), 64),
            "phase": (_s(g.get("phase"), 16) or "BEFORE_ISSUE").upper(),
        }
        if row["phase"] not in GAS_PHASES:
            row["phase"] = "BEFORE_ISSUE"
        if row["o2"] is None and row["lel"] is None and row["toxicPpm"] is None:
            continue
        gas.append(row)
    persons = []
    for p in (r.get("persons") or [])[:MAX_PERSONS]:
        if not isinstance(p, dict):
            continue
        name = _s(p.get("name"), 120)
        if not name:
            continue
        person = {"name": name, "userId": _s(p.get("userId"), 64), "htFit": bool(p.get("htFit"))}
        if isinstance(p.get("signed"), bool):  # paper only: the person's sign on the row
            person["signed"] = p["signed"]
        persons.append(person)
    back: dict[str, dict[str, Any]] = {}
    for bcode, answers in (r.get("backSide") or {}).items() if isinstance(r.get("backSide"), dict) else []:
        if bcode not in blocks or not isinstance(answers, dict):
            continue
        codes = {i["code"] for i in blocks[bcode]["items"]}
        block = {}
        for icode, a in answers.items():
            if icode not in codes or not isinstance(a, dict):
                continue
            ans = (_s(a.get("answer"), 4) or "").upper()
            block[icode] = {"answer": ans if ans in BACK_ANSWERS else None, "remark": _s(a.get("remark"), 300)}
        back[bcode] = block
    shift = clean_shift(r.get("shift"))
    unit = (_s(r.get("unit"), 4) or "").upper()
    completed = r.get("allBlocksCompleted")
    return {
        "workTypes": wt,
        "otherWorkType": _s(r.get("otherWorkType"), 120) if "OTHER" in wt else None,
        "unit": unit if unit in UNITS else None,
        "shift": shift if shift in sp["shifts"] else None,
        # As written on the paper / picked in the form ("Department:-", "Contractor / Agency (if any):-").
        "department": _s(r.get("department"), 120),
        "contractorAgency": _s(r.get("contractorAgency"), 160),
        "safetyChecks": checks,
        "loto": {"sheetAttached": sheet if sheet in ("YES", "NO") else None, "rows": rows},
        "gasLog": gas,
        "persons": persons,
        "backSide": back,
        "otherPrecautions": _s(r.get("otherPrecautions"), 2000),
        # The "All applicable blocks completed" tick under the back side (paper).
        "allBlocksCompleted": completed if isinstance(completed, bool) else None,
        # Paper only: the "Date:-" written at the top right of the paper (YYYY-MM-DD).
        "docDate": _iso_day(r.get("docDate")),
    }


def _iso_day(v: Any) -> str | None:
    try:
        return date.fromisoformat(str(v)[:10]).isoformat() if v else None
    except ValueError:
        return None


# ── the checks a record must pass ──────────────────────────────────────────
@dataclass
class Issue:
    section: str
    message: str
    severity: str = "error"   # error = blocks a digital submit; warning = shown to the issuer
    # A paper permit signed past the issuer gets the form's errors as warnings; a
    # blocking issue stays an error at every stage.
    blocking: bool = False
    # Set on an issue the form answers with a control of its own (HEADER_DATE: "checked the dates").
    code: str | None = None

    def as_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"section": self.section, "message": self.message, "severity": self.severity}
        if self.blocking:
            d["blocking"] = True
        if self.code:
            d["code"] = self.code
        return d


def _parse_local(s: Any) -> datetime | None:
    if not s:
        return None
    if isinstance(s, datetime):
        return s
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(str(s)[:19], fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def check_record(rec: dict[str, Any], *, valid_from: Any = None, valid_to: Any = None,
                 location: str | None = None, work_description: str | None = None,
                 require_unit: bool = True, version: int | None = None) -> list[Issue]:
    """Every rule the paper states or implies. `rec` must be clean_record() output.
    `require_unit` is False away from Jindal Hisar (no HRD / CRD there). `version`: the
    paper the record is on (its line numbers and wording); default the current one."""
    sp = spec(version)
    sc = sp["safetyChecks"]
    blocks = {b["code"]: b for b in sp["blocks"]}
    out: list[Issue] = []
    wt = rec.get("workTypes") or []
    if not wt:
        out.append(Issue("workType", "Tick at least one type of work."))
    if "OTHER" in wt and not rec.get("otherWorkType"):
        out.append(Issue("workType", "Write what the 'Other' type of work is."))

    # Work description
    a, b = _parse_local(valid_from), _parse_local(valid_to)
    if a is None or b is None:
        out.append(Issue("workDescription", "Set the date and time the permit runs from and to."))
    elif b <= a:
        out.append(Issue("workDescription", "The 'To' time must be after the 'From' time."))
    elif (b - a).total_seconds() / 3600 > MAX_HOURS + 1e-6:
        out.append(Issue("workDescription", f"A permit runs for at most {MAX_HOURS} hrs."))
    if require_unit and not rec.get("unit"):
        out.append(Issue("workDescription", "Tick the unit (HRD or CRD)."))
    if not rec.get("shift"):
        names = [SHIFT_LABELS.get(x, x) for x in sp["shifts"]]
        out.append(Issue("workDescription", f"Tick the shift ({', '.join(names[:-1])} or {names[-1]})."))
    if not (location or "").strip():
        out.append(Issue("workDescription", "Write the location."))
    if sp["hasDepartment"] and not rec.get("department"):
        out.append(Issue("workDescription", "Write the department."))
    if len((work_description or "").strip()) < 10:
        out.append(Issue("workDescription", "Describe the work (at least 10 characters)."))

    # Safety checks
    checks = rec.get("safetyChecks") or {}

    def answer(role: str) -> tuple[int | None, str | None]:
        code = check_code(sc, role)
        no = next((c["no"] for c in sc if c["code"] == code), None)
        return no, (checks.get(code) or {}).get("answer") if code else None

    for c in sc:
        a_ = (checks.get(c["code"]) or {}).get("answer")
        detail = (checks.get(c["code"]) or {}).get("detail")
        n = c["no"]
        if a_ is None:
            out.append(Issue("safetyChecks", f"Safety check {n}: answer Yes, No or NA."))
            continue
        if a_ == "NO" and not c.get("noAllowed"):
            out.append(Issue("safetyChecks", f"Safety check {n} is No. The control must be in place before the permit is raised."))
        if a_ == "NA" and c.get("naAllowed") is False:
            out.append(Issue("safetyChecks", f"Safety check {n} cannot be NA."))
        if c.get("detail") and c.get("detailWhen") == a_ and not detail:
            out.append(Issue("safetyChecks", f"Safety check {n}: fill in '{c['detail']}'."))
        if c.get("role") == "LEGAL" and a_ == "NO":
            out.append(Issue("safetyChecks", f"Safety check {n} is No: the issuer must review the requirements written.", "warning"))
    gas_no, gas_a = answer("GAS")
    if gas_no and gas_test_required(wt) and gas_a not in (None, "YES"):
        out.append(Issue("safetyChecks", f"Safety check {gas_no} must be Yes: this type of work needs a gas test."))
    h_no, h_a = answer("HEIGHT")
    if h_no and height_pass_required(wt) and h_a not in (None, "YES"):
        out.append(Issue("safetyChecks", f"Safety check {h_no} must be Yes: work at height needs a valid Height Pass."))

    # LOTO
    rows = (rec.get("loto") or {}).get("rows") or []
    need_rows = [WORK_TYPE_BY_CODE[w]["label"] for w in wt if w in LOTO_ROWS_REQUIRED]
    if need_rows and not rows:
        out.append(Issue("loto", f"{', '.join(need_rows)} needs the isolations listed in the LOTO table."))
    elif not rows and set(wt) & LOTO_ROWS_PROMPTED:
        out.append(Issue("loto", "Confined space entry: list the isolations / blinds in the LOTO table.", "warning"))
    for i, r in enumerate(rows, 1):
        if not r.get("control"):
            out.append(Issue("loto", f"LOTO row {i}: name the control being isolated."))
        if not r.get("lockNo"):
            out.append(Issue("loto", f"LOTO row {i}: write the lock number."))
        if r.get("tagged") != "Y":
            out.append(Issue("loto", f"LOTO row {i}: the isolation must be tagged."))
    # The final form's line 13: energy sources isolated and locked / tagged.
    l_no, l_a = answer("LOTO")
    if l_no and l_a is not None:
        if need_rows and l_a != "YES":
            out.append(Issue("safetyChecks", f"Safety check {l_no} must be Yes: {', '.join(need_rows)} needs the energy "
                                             "sources isolated and locked / tagged."))
        elif rows and l_a == "NA":
            out.append(Issue("safetyChecks", f"Safety check {l_no} cannot be NA: isolations are listed in the LOTO table."))
        elif l_a == "YES" and not rows and (rec.get("loto") or {}).get("sheetAttached") != "YES":
            out.append(Issue("loto", f"Safety check {l_no} says energy sources are isolated: list them in the LOTO "
                                     "table, or tick 'LOTO sheet attached'.", "warning"))

    # Gas log
    gas = rec.get("gasLog") or []
    hot = "HOT_WORK" in wt
    before = [g for g in gas if g.get("phase") == "BEFORE_ISSUE"]
    if gas_test_required(wt) and not before:
        out.append(Issue("gasTest", "Record the gas test taken before issue."))
    elif (set(wt) & GAS_TEST_PROMPTED) and not gas:
        out.append(Issue("gasTest", "Excavation: record a gas test if gas is possible (deep trench = confined space).", "warning"))
    for i, g in enumerate(gas, 1):
        v = gas_row_verdict(g, hot_work=hot)
        for p in v.problems:
            out.append(Issue("gasTest", f"Gas test row {i}: {p}."))
        if not g.get("testerName"):
            out.append(Issue("gasTest", f"Gas test row {i}: name the gas tester."))

    # Persons
    persons = rec.get("persons") or []
    if not persons:
        out.append(Issue("persons", "List the persons on the job."))
    if height_pass_required(wt):
        unfit = [p["name"] for p in persons if not p.get("htFit")]
        if unfit:
            what = "height fitness" if sp["heightFitLabel"] == HEIGHT_FIT_LABEL else "Ht fit"
            out.append(Issue("persons", f"Work at height: confirm {what} for {', '.join(unfit[:5])}{'…' if len(unfit) > 5 else ''}."))

    # Back side
    back = rec.get("backSide") or {}
    for bcode in applicable_blocks(wt):
        block = blocks[bcode]
        answers = back.get(bcode) or {}
        missing = [i["code"] for i in block["items"] if not (answers.get(i["code"]) or {}).get("answer")]
        if missing:
            out.append(Issue("backSide", f"({bcode}) {block['title']}: tick Done or NA for {', '.join(missing)}."))
        for i in block["items"]:
            ans = answers.get(i["code"]) or {}
            if i["critical"] and ans.get("answer") == "NA" and not ans.get("remark"):
                out.append(Issue("backSide", f"{i['code']} is critical (★): give the reason it does not apply."))
    b_no, b_a = answer("BACK_SIDE")
    if b_no and b_a == "YES" and any(i.section == "backSide" and i.severity == "error" for i in out):
        out.append(Issue("safetyChecks", f"Safety check {b_no} says the back side is complete, but it is not."))
    return out


LOCAL_TZ = timezone(timedelta(minutes=330))  # the plant's clock (India)
# Stages that still need approving and accepting in the tool: the permit must
# still be valid then, or it can be approved but never activated.
STAGES_ACTIVATED_IN_TOOL = ("DIGITAL",)
SHORT_VALIDITY_MIN = 60


def local_text(dt: datetime) -> str:
    return dt.astimezone(LOCAL_TZ).strftime("%d %b %Y %H:%M")


def validity_issue(valid_to: datetime | None, now: datetime, *, stage: str = "DIGITAL") -> Issue | None:
    """Has the validity already run out for where the permit starts?

    `stage` is DIGITAL (made in the tool) or a paper_stage() code. Needs an
    aware `valid_to`; a naive one (no zone known) is not judged."""
    if valid_to is None or valid_to.tzinfo is None:
        return None
    when = local_text(valid_to)
    left_min = (valid_to - now).total_seconds() / 60
    if stage in STAGES_ACTIVATED_IN_TOOL:
        if left_min <= 0:
            if stage == "DIGITAL":
                return Issue("workDescription", f"The permit's 'To' time ({when}) has already passed. "
                                                "Set the From and To for when the work will be done.", blocking=True)
            return Issue("workDescription",
                         f"This permit's validity ended on {when}. It still has to be approved in the tool, and a "
                         "permit whose validity has ended can never be accepted. If the dates were read wrong, "
                         "correct them. If they are right, the paper permit has lapsed: raise a fresh permit.",
                         blocking=True)
        if left_min < SHORT_VALIDITY_MIN:
            return Issue("workDescription", f"The permit ends at {when}, less than an hour from now. The approvals "
                                            "may not finish before it runs out.", "warning")
        return None
    if stage == "ACTIVE" and left_min <= 0:
        return Issue("workDescription", f"This permit's validity ended on {when}. It is recorded as issued on paper "
                                        "and shows as expired until it is closed from the paper.", "warning")
    return None


def paper_dates_issue(valid_from: datetime | None, signatures: dict[str, Any] | None) -> Issue | None:
    """Do the dates on a paper permit fit each other? Closed on a day before it starts cannot be:
    one of the dates was misread, so it is not recorded until that is corrected. Signed more than a
    day away from the start is unusual and only pointed out. Signature times are plant-local text."""
    if valid_from is None:
        return None
    start = (valid_from.astimezone(LOCAL_TZ) if valid_from.tzinfo else valid_from).date()

    def days(keys: tuple[tuple[str, str], ...]) -> list[date]:
        out = []
        for key, _label in keys:
            s = (signatures or {}).get(key)
            try:
                out.append(date.fromisoformat(str((s or {}).get("at") or "")[:10]))
            except (ValueError, AttributeError):
                continue
        return out

    closed, signed = days(CLOSURE_SIGNATURE_KEYS), days(DECLARATION_KEYS)
    if closed and max(closed) < start:
        return Issue("workDescription", f"The permit starts on {start:%d/%m/%Y} but is signed as closed on "
                                        f"{max(closed):%d/%m/%Y}. One of these dates was read wrongly: correct it from "
                                        "the paper.", blocking=True)
    if signed:
        usual = max(sorted(set(signed)), key=signed.count)
        if abs((start - usual).days) > 1:
            return Issue("workDescription", f"The permit starts on {start:%d/%m/%Y} but is signed on {usual:%d/%m/%Y}. "
                                            "Check both dates against the paper.", "warning")
    return None


def header_date_issue(valid_from: datetime | None, doc_date: str | None, *, checked: bool = False) -> Issue | None:
    """The "Date:-" at the top right of the paper against the permit's start. They are written the
    same day (a night shift may start the next one). A gap means one of them was misread: on paper
    12546 (2026-12-15) every date on the page was read 04/12 for 14/12, so the dates agreed with each
    other and only the header showed it. Not recorded until someone has looked: the date is corrected,
    or the person ticks that they checked the dates against the paper (`checked`), which leaves a
    warning on the record. Same rule as headerDateIssue in the browser."""
    if valid_from is None or not doc_date:
        return None
    try:
        doc = date.fromisoformat(str(doc_date)[:10])
    except ValueError:
        return None
    start = (valid_from.astimezone(LOCAL_TZ) if valid_from.tzinfo else valid_from).date()
    if abs((start - doc).days) <= 1:
        return None
    if checked:
        return Issue("workDescription", f"The Date at the top of the paper is {doc:%d/%m/%Y} but the permit starts on "
                                        f"{start:%d/%m/%Y}; recorded as checked against the paper.", "warning",
                     code="HEADER_DATE")
    return Issue("workDescription", f"The Date at the top of the paper is {doc:%d/%m/%Y} but the permit starts on "
                                    f"{start:%d/%m/%Y}. One of them was read wrongly: correct it from the paper, or tick "
                                    "that you have checked the dates against the paper.", blocking=True, code="HEADER_DATE")


# ── the year of a handwritten date ─────────────────────────────────────────
# Paper 03 (PTW-JSL-HSR-00012, digitised 2026-12-16) was saved valid on 17/12/2025: the signature
# boxes say "16/12 - 9:00 AM" with no year, the reader filled in 2025, and the start date followed
# them. A paper permit is digitised within days or weeks of being written, so a date about a year
# away from the day it is read has its year misread (or made up), never a permit a year old.
YEAR_DOUBT_DAYS = 180   # further than this from the reference day, the year of a date is in doubt
YEAR_WINDOW_PAST = 180  # a corrected year must put the date at most this many days before the reference day
YEAR_WINDOW_AHEAD = 2   # ... or this many after it


def year_fixed(d: date, ref: date) -> date | None:
    """`d` in the year it was surely written, or None when its own year is believable. Only the
    year changes: the day and month are as read. An old paper keeps its date (read 10/11/2026 on
    17/12/2026 stays 10/11/2026); only a date half a year or more from `ref` whose day and month
    fit the days around `ref` in a neighbouring year is moved (17/12/2025 → 17/12/2026)."""
    if abs((d - ref).days) <= YEAR_DOUBT_DAYS:
        return None
    for y in (ref.year, ref.year - 1, ref.year + 1):
        try:
            c = d.replace(year=y)
        except ValueError:  # 29 February in a year without one
            continue
        if -YEAR_WINDOW_PAST <= (c - ref).days <= YEAR_WINDOW_AHEAD:
            return c
    return None


def year_for(day: int, month: int, ref: date) -> date | None:
    """A date written with no year ("16/12"): the year that puts it nearest `ref` (the permit's own
    date, else today), so 31/12 read on 2 January is the old year and 01/01 on 31 December the new."""
    cands = []
    for y in (ref.year - 1, ref.year, ref.year + 1):
        try:
            cands.append(date(y, month, day))
        except ValueError:
            continue
    return min(cands, key=lambda c: abs((c - ref).days)) if cands else None


def errors(issues: list[Issue]) -> list[Issue]:
    return [i for i in issues if i.severity == "error"]


# ── closure and extension rules ────────────────────────────────────────────
def closure_blocker(items: dict[str, Any] | None, *, outcome: str, has_loto: bool,
                    version: int | None = None) -> str | None:
    """The receiver's closure ticks (DONE / NA per item) before Work Completed."""
    items = items or {}
    missing, bad_na = [], []
    for c in spec(version)["closureItems"]:
        ans = str(items.get(c["code"]) or "").upper()
        if ans not in ("DONE", "NA"):
            missing.append(c["text"])
            continue
        if ans == "NA":
            ok = (c.get("naAllowed") and (c["code"] != "LOTO_REMOVED" or not has_loto)) or (
                c["code"] == "JOB_COMPLETED" and outcome != "COMPLETED")
            if not ok:
                bad_na.append(c["text"])
    if missing:
        return "Permit closure: tick " + "; ".join(missing) + "."
    if bad_na:
        return "Permit closure: these cannot be NA: " + "; ".join(bad_na) + "."
    if outcome == "COMPLETED" and str(items.get("JOB_COMPLETED")).upper() != "DONE":
        return "Permit closure: 'Job completed' must be ticked for a completed job."
    return None


# ── closing a paper permit from the closed paper ──────────────────────────
DECLARATION_KEYS = (("receiver", "Declaration: Permit Receiver"), ("issuer", "Declaration: Permit Issuer"),
                    ("areaIncharge", "Declaration: Area In-charge"))
CLOSURE_SIGNATURE_KEYS = (("closureReceiver", "Closure: Permit Receiver"), ("closureIssuer", "Closure: Permit Issuer"),
                          ("closureAreaIncharge", "Closure: Area In-charge"))
# "CHECKLIST VERIFIED BY" under the back side (paper).
CHECKLIST_SIGNATURE_KEYS = ("checklistReceiver", "checklistIssuer", "checklistAreaIncharge", "checklistGasTester")


def paper_closure_check(signatures: dict[str, Any], items: dict[str, Any] | None, *,
                        has_loto: bool, version: int | None = None) -> dict[str, Any]:
    """Is the closed paper complete enough to close the permit? Every signature on the
    permit (declaration and closure) and every closure tick (Done, or NA where the paper
    allows it). `signatures` are those already on the record merged with the scan's."""
    items = {k: (str(v).upper() if v else None) for k, v in (items or {}).items()}
    rows: list[dict[str, Any]] = []
    for key, label in (*DECLARATION_KEYS, *CLOSURE_SIGNATURE_KEYS):
        s = signatures.get(key) or {}
        rows.append({"key": key, "label": label, "ok": bool(s.get("signed")), "kind": "signature"})
    outcome = "COMPLETED" if items.get("JOB_COMPLETED") == "DONE" else "PARTIALLY_COMPLETED"
    for c in spec(version)["closureItems"]:
        ans = items.get(c["code"])
        ok = ans == "DONE" or (ans == "NA" and ((c.get("naAllowed") and (c["code"] != "LOTO_REMOVED" or not has_loto))
                                                or (c["code"] == "JOB_COMPLETED")))
        rows.append({"key": c["code"], "label": c["text"], "ok": ok, "kind": "item", "answer": ans})
    missing = [r["label"] for r in rows if not r["ok"]]
    if not missing:
        b = closure_blocker(items, outcome=outcome, has_loto=has_loto, version=version)
        if b:
            missing.append(b)
    return {"rows": rows, "missing": missing, "outcome": outcome, "complete": not missing}


def extension_blocker(*, original_valid_to: datetime, current_valid_to: datetime, new_valid_to: datetime,
                      same_workers: bool, crew_changed: bool, gas_needed: bool, gas_retested: bool) -> str | None:
    """'Allowed 4 hours only, and only if the workers are the same.' Gas re-test at every extension."""
    if not same_workers:
        return "An extension is allowed only if the workers are the same. Raise a fresh permit for a new crew."
    if crew_changed:
        return "The crew changed after the permit was issued, so it cannot be extended. Raise a fresh permit."
    total_h = (new_valid_to - original_valid_to).total_seconds() / 3600
    if total_h > EXTENSION_MAX_HOURS + 1e-6:
        left = EXTENSION_MAX_HOURS - (current_valid_to - original_valid_to).total_seconds() / 3600
        return (f"Extensions are allowed for {EXTENSION_MAX_HOURS} hours in total; "
                f"{max(0.0, left):g} h is left on this permit.")
    if gas_needed and not gas_retested:
        return "Record a fresh gas test in the permit's gas test log before extending (needed at every extension)."
    return None


# ── paper permits: where a scanned permit starts ──────────────────────────
def closure_on_paper(sig: dict[str, Any]) -> list[str]:
    """The closure boxes signed or dated on the paper, as "Permit Issuer (2026-12-08 12:50)".

    Any one means the work is finished and the permit is closed, or being closed, on paper.
    Such a paper was submitted late: it is recorded straight as closed and tagged late
    submitted (service.import_paper; client, 2026-12-11)."""
    found: list[str] = []
    for key, label in CLOSURE_SIGNATURE_KEYS:
        s = sig.get(key) if isinstance(sig, dict) else None
        if not isinstance(s, dict):
            continue
        at = str(s.get("at") or "").strip()
        if s.get("signed") or at:
            found.append(label.removeprefix("Closure: ") + (f" ({at.replace('T', ' ')[:16]})" if at else ""))
    return found


def paper_stage(sig: dict[str, Any]) -> tuple[str, list[str]]:
    """Signatures on the paper → how the digital permit starts.

    A paper permit is run on paper: issued, worked and closed by the signatures on it, so it
    never goes through the approval steps in the tool (decided with the client 2026-12-07).
    It starts ACTIVE (issued on paper) and is closed later by scanning the closed paper
    (service.close_from_paper). CLOSED means the closure is already signed or dated on the
    paper: it is recorded directly as closed, never open, and tagged late submitted."""
    def signed(k: str) -> bool:
        return bool((sig.get(k) or {}).get("signed"))

    notes: list[str] = []
    if not (signed("receiver") and signed("issuer") and signed("areaIncharge")):
        notes.append("Not every declaration signature (receiver, issuer, area in-charge) is ticked. The permit is "
                     "recorded as issued on paper; the signatures are checked again when it is closed from the paper.")
    if closure_on_paper(sig):
        return "CLOSED", notes
    return "ACTIVE", notes


STAGE_LABEL = {
    # Paper permits start ACTIVE; CLOSED (closure already signed on the paper) is recorded closed,
    # late submitted. The others are kept for records digitised before 2026-12-07.
    "ISSUER": "Waiting for the Issuer to approve in the tool",
    "AREA_INCHARGE": "Waiting for the Area In-charge to approve in the tool",
    "ACTIVE": "Active (issued on paper): closed by scanning the closed paper permit",
    "WORK_COMPLETED": "Work completed (closure signed by the receiver on paper)",
    "HANDBACK": "Handed back (closure signed by receiver and issuer on paper)",
    "CLOSED": "Closed on paper: recorded directly as closed (not opened) and tagged Late submitted",
}
