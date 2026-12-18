"""Read a filled-in JSL Common Work Permit (front + back) into a full JSL record.

Two model calls run in parallel on the same photos / PDF: one transcribes the
FRONT (header, work types, description, 13 checks, LOTO, gas log, persons,
declaration, closure, handover), the other the BACK (Done / NA ticks for
blocks A–I, remarks, "checklist verified by"). Splitting keeps each answer
short, so the whole read takes about as long as the front alone. Photos go as
overlapping horizontal strips (tile_photos) so handwriting reaches the model
at a readable size.

The model only transcribes. Everything after that is deterministic and
unit-tested (tests/test_ptw_jsl_cwp.py):
  normalise_front() / normalise_back()   compact model JSON → JSL record pieces
  build_review()                         + masters → record, people matches,
                                         signatures, per-field status for review

Nothing is saved here. The browser shows the scan beside the full form, the
user corrects it and presses "Create digital permit" (service.import_paper).
Unlike the generic scan, the checklists ARE read: the paper was filled and
signed on site, and the digital permit is the record of that paper.
"""

from __future__ import annotations

import asyncio
import io
import logging
import math
import re
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from app.services import ptw_scan as base
from app.services.ptw_formats import jsl_cwp, jsl_dates

log = logging.getLogger(__name__)
LOW = base.LOW_CONFIDENCE
# What the Control Center map calls a permit with no area of the plant.
NOT_SPECIFIED = "Location not specified"
MAX_TOKENS_FRONT = 3600
MAX_TOKENS_BACK = 1600
# A full front (7 persons, LOTO, gas, closure) is ~2,000 output tokens: 15-25 s. The scan has its
# own proxy route with a 110 s budget (safeops_360 api/ptw/formats/jsl/scan), so each call may
# take 45 s and a busy / dropped call is tried once more.
CALL_TIMEOUT_S = 45.0
CALL_ATTEMPTS = 2

_WT = ", ".join(w["code"] for w in jsl_cwp.WORK_TYPES)
_CHECKS = "\n".join(f"  {c['code']}: {c['text']}" for c in jsl_cwp.SAFETY_CHECKS)
_DETAILS = ", ".join(f"the {c['detail']} for {c['code']}" for c in jsl_cwp.SAFETY_CHECKS if c.get("detail"))
_CLOSURE = ", ".join(f"{c['code']} ({c['text']})" for c in jsl_cwp.CLOSURE_ITEMS)
_BACK_ITEMS = "\n".join(
    f"  ({b['code']}) {b['title']}: " + " | ".join(f"{i['code']}={i['text']}" for i in b["items"])
    for b in jsl_cwp.BLOCKS
)

FRONT_SYSTEM = f"""You transcribe the FRONT side of a paper "Common Work Permit" of Jindal Stainless Limited, Hisar
(plant HRD & CRD, Ref.- IS 17893:2023) into JSON. You may also be shown the back side; ignore it here.
Read printed text, ticks (☑ ✓ ✗ filled boxes) and handwriting.

Respond with ONLY one JSON object, no prose:
{{
  "isPermit": true,
  "printedCheck13": "<the first eight PRINTED words of safety check line 13>",
  "serialNo": {{"v": "<PTW Serial No. as written or null>", "c": 0.0}},
  "docDate": {{"v": "DD/MM/YYYY, DD/MM or null", "c": 0.0}},
  "unit": {{"v": "HRD|CRD|null", "c": 0.0}},
  "workTypes": {{"v": ["<codes ticked>"], "c": 0.0}},
  "otherWorkType": {{"v": "<text after Other: or null>", "c": 0.0}},
  "dateFrom": {{"v": "DD/MM/YYYY, DD/MM or null", "c": 0.0}}, "dateTo": {{"v": "DD/MM/YYYY, DD/MM or null", "c": 0.0}},
  "timeFrom": {{"v": "<as written, with any AM / PM: 9:00, 6:00, 3 PM, 17:30; or null>", "c": 0.0}}, "timeTo": {{"v": "<as written or null>", "c": 0.0}},
  "shift": {{"v": "GENERAL|A|B|C|null", "c": 0.0}},
  "location": {{"v": "...", "c": 0.0}},
  "department": {{"v": "<written after Department:- on the Location line, or null>", "c": 0.0}},
  "contractor": {{"v": "<written after Contractor / Agency (if any):-, or null>", "c": 0.0}},
  "workDescription": {{"v": "...", "c": 0.0}},
  "checks": {{"S1": {{"a": "Y|N|NA|null", "d": "<write-in on the line or null>", "c": 0.0}}, ...one per S1..S13}},
  "loto": {{"sheetAttached": "YES|NO|null", "rows": [{{"control": "...", "lockNo": "...", "tagged": "Y|N|null", "remarks": "...", "c": 0.0}}],
           "confirm": {{"signed": false, "name": "<or null>", "at": "<date then time, as written, or null>"}}}},
  "gas": [{{"time": "HH:MM", "o2": <number or null>, "lel": <number or null>, "toxicGas": "<CO|H2S|...|null>", "toxicPpm": <number or null>, "tester": "<name or null>", "c": 0.0}}],
  "persons": [{{"name": "...", "signed": false, "htFit": true, "c": 0.0}}],
  "declaration": {{"receiver": {{"name": "...", "department": "<or null>", "signed": false, "at": "<date then time, as written, or null>"}}, "issuer": {{...}}, "areaIncharge": {{...}}}},
  "closure": {{"items": {{"<code>": true}}, "receiver": {{...}}, "issuer": {{...}}, "areaIncharge": {{...}}}},
  "handover": [{{"date": "DD/MM/YYYY", "timeFrom": "HH:MM", "timeTo": "HH:MM", "receiverName": "...", "receiverSigned": false, "issuerName": "...", "issuerSigned": false}}],
  "unreadable": ["<key>", ...],
  "notes": "<one short sentence or null>"
}}

Codes:
- workTypes: any of {_WT}. "Cold / General Work" = COLD_WORK, "EOT Crane Gantry" = EOT_CRANE_GANTRY,
  "Lifting / Rigging" = LIFTING_RIGGING, "Electrical Shutdown" = ELECTRICAL_SHUTDOWN, "Confined Space Entry" = CONFINED_SPACE.
- checks, in order:
{_CHECKS}
  "a" is the ticked column (Yes = Y, No = N, NA = NA). "d" is the handwriting on the line ({_DETAILS}).
  Handwriting written just above a printed line belongs to that line.
  Lines 11 and 13 are printed on two lines, with their Yes / No / NA boxes beside the middle of the row: read
  their tick from those three boxes only. The "LOTO sheet attached: Yes / No" tick printed just below line 13 is
  loto.sheetAttached, never line 13's answer.
- shift: the ticked box among General, A, B, C ("General" = GENERAL).
- Copy reference numbers (HIRA/JSA Doc. No., lock numbers, serial no.) exactly, character by character: never add,
  drop or change a character, and never turn a number into a year (e.g. "014" stays "014").
- closure.items: the ticked boxes among {_CLOSURE}; ticked = true, blank = false.
- signed: true only when a signature (handwritten mark) is in that person's Signature box. name = the name written;
  department = what is written after Department:- on that person's row.
- persons: one entry per filled row of PERSONS ON THE JOB (rows 1-5 left, 6-10 right). signed = a mark in that row's
  Sign box. htFit = the "Yes" box under Height Fitness is ticked (the "NA" box or a blank = false).
- handover: the rows under PERMIT HANDOVER / EXTENSION; receiverSigned / issuerSigned = a mark in that Sign box.
- docDate: the date handwritten after "Date:-" in the box at the top right of the page, under Doc. No. and Rev. No.
- Dates on this form are day-first. Give a year only where one is written on the paper (a two-digit year as
  written: 16/12/26). docDate and the From / To dates are normally written with a year: read it. The Date & Time
  beside each signature is often written without a year ("16/12 - 9:00 AM"): give it as written. Never add,
  guess or change a year.
- Times exactly as written, with any AM / PM written beside them ("9:00", "6:00", "3 Pm", "17:30"): never convert
  a time, never add or drop AM / PM, never work one time out from another. "(max. 8 hrs)" is printed on the form:
  it is not a time. A row with nothing written in it is null: never copy a name, date or time from another row
  (the PERMIT CLOSURE rows are often blank while the DECLARATION rows above them are filled). Read every date from its own place on
  the paper, digit by digit, and never copy or adjust one date to agree with another: the dates are compared
  afterwards, so a date read on its own is what is wanted even when it differs. 0 and 2, 1 and 7, 3 and 8 look
  alike in handwriting. A 1 written close to the next digit, or touching a printed line or box border, is still
  a 1: 14/12 is not 04/12.
- A photo may come in horizontal strips (top / bottom half, or thirds) that overlap by a few lines. Read the strips
  of one photo together as one page: a row that shows in two strips is ONE row, so list it once.
- One more image may show the upper left part of the first page enlarged. When the Date / Time line is in it, read
  dateFrom, dateTo, timeFrom, timeTo and location from that image.
- Another image may show the top right corner of the first page enlarged. When the "Date:-" box is in it, read
  docDate from it; otherwise read docDate from the page itself.

Rules:
- Transcribe only what is on the paper. Never invent, infer or complete a value. Blank = null (and not unreadable).
- "unreadable": keys where something IS written but cannot be read reliably (e.g. "location", "checks.S4", "persons").
- "c" confidence: 0.9+ printed or clearly written; 0.6-0.9 readable handwriting with some doubt; below 0.6 a guess.
- If this is not this permit form at all, respond {{"isPermit": false}}."""

BACK_SYSTEM = f"""You transcribe the BACK side ("BACK SIDE: PRECAUTIONS CHECKLIST") of a paper Jindal Stainless
"Common Work Permit" into JSON. You may also be shown the front side; ignore it here.

Each line has two boxes, Done and NA. The lines, by code:
{_BACK_ITEMS}

Respond with ONLY one JSON object:
{{
  "isBackSide": true,
  "serialNo": "<PTW Serial No. on the back, or null>",
  "answers": {{"A1": "D|NA|null", ...}},
  "remarks": {{"<code>": "<handwriting beside that line>"}},
  "blockConfidence": {{"A": 0.0, ...}},
  "otherPrecautions": "<OTHER PRECAUTIONS / REMARKS text or null>",
  "allBlocksCompleted": true,
  "verified": {{"receiver": {{"name": "...", "signed": false}}, "issuer": {{...}}, "areaIncharge": {{...}}, "gasTester": {{...}}}},
  "unreadable": ["<code>", ...]
}}

Rules:
- "D" = the Done box is ticked; "NA" = the NA box is ticked; null = neither (blank). Include only lines that carry a tick.
- Lines are listed above in printed order, top to bottom within each block; a long line wraps over two or three
  printed lines and has ONE pair of boxes.
- allBlocksCompleted: the "All applicable blocks completed" box under CHECKLIST VERIFIED BY is ticked.
- verified: the names written (and a signature mark = signed) under CHECKLIST VERIFIED BY.
- Transcribe only; never infer. blockConfidence: how sure you are of the ticks in that block (0..1).
- Most blocks are left completely blank on a permit (their type of work was not ticked): leave every line of such a
  block out. "NA" only where the NA box itself carries a tick mark.
- A photo may come in horizontal strips (top / bottom half, or thirds) that overlap by a few lines. Read the strips
  of one photo together as one page: a line that shows in two strips is ONE line.
- If the back side is not among the images, respond {{"isBackSide": false}}."""


# ── normalisation (pure) ───────────────────────────────────────────────────
def _tok(v: Any, n: int = 4) -> str:
    """A tick-box answer, upper-cased. Unlike base._clean_str this keeps "NA"
    and "N/A": on this form they are answers, not blanks."""
    if v is None or isinstance(v, (dict, list, bool)):
        return ""
    s = re.sub(r"\s+", "", str(v)).upper()[:n]
    return "" if s in ("NULL", "NONE", "-") else s


def _fv(d: Any) -> tuple[Any, float]:
    if isinstance(d, dict):
        return d.get("v"), base._conf(d.get("c"), 0.5)
    return d, 0.5 if d not in (None, "") else 0.0


_NO_YEAR = re.compile(r"^(\d{1,2})\s*[/.\-|]\s*(\d{1,2})$")


def _date(s: Any) -> str | None:
    """'05/12/2026' / '5-12-26' → '2026-12-05'. Written with no year, '16/12' → '--12-16' (ISO 8601's
    date without a year): build_review gives it its year from the permit's other dates."""
    s = base._clean_str(s, 20)
    if not s:
        return None
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y", "%d-%m-%y", "%d.%m.%y", "%Y-%m-%d"):
        try:
            d = datetime.strptime(s, fmt)
        except ValueError:
            continue
        return d.strftime("%Y-%m-%d") if 2000 <= d.year <= 2100 else None
    m = _NO_YEAR.match(s)
    if m:
        day, month = int(m.group(1)), int(m.group(2))
        try:
            date(2000, month, day)  # a leap year: 29/02 is a date
        except ValueError:
            return None
        return f"--{month:02d}-{day:02d}"
    return None


def _no_year(s: Any) -> tuple[int, int] | None:
    """(day, month) of a date kept without a year ('--12-16...'), else None."""
    m = re.match(r"^--(\d{2})-(\d{2})", str(s or ""))
    return (int(m.group(2)), int(m.group(1))) if m else None


def _time(s: Any) -> str | None:
    s = (base._clean_str(s, 16) or "").lower().replace("hrs", "").replace("hr", "").replace(".", ":").strip()
    m = re.match(r"^(\d{1,2}):?(\d{2})?\s*(am|pm)?$", s)
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    if m.group(3) == "pm" and h < 12:
        h += 12
    if m.group(3) == "am" and h == 12:
        h = 0
    if not (0 <= h <= 24 and 0 <= mi < 60):
        return None
    return f"{h % 24:02d}:{mi:02d}"


def _dt_local(date: str | None, time: str | None) -> str | None:
    return f"{date}T{time}" if date and time else None


def _signed_dt(s: Any) -> str | None:
    """'16/12/2026 09:00' → '2026-12-16T09:00'; '16/12 - 4:00 PM' → '--12-16T16:00' (no year written)."""
    s = base._clean_str(s, 40)
    if not s:
        return None
    parts = [p for p in s.replace(",", " ").split() if p not in ("-", "–", "@", "at")]
    d = _date(parts[0]) if parts else None
    t = (_time(" ".join(parts[1:3])) or _time(parts[1])) if len(parts) > 1 else None
    return _dt_local(d, t) if d and t else (f"{d}T00:00" if d else None)


def _person(d: Any) -> dict[str, Any]:
    d = d if isinstance(d, dict) else {}
    return {"name": base._clean_str(d.get("name"), 120), "signed": bool(d.get("signed")), "at": _signed_dt(d.get("at")),
            "department": _plain_dashes(base._clean_str(d.get("department"), 120))}


# The client's draft form (version 1) has safety check 13 "Checklist on the BACK side completed
# ..." where the final form has "All applicable energy sources ... (LOTO)". Its checks 11-13
# mean other things and its back side has other lines, so it is not read as the final form.
_DRAFT_CHECK13 = re.compile(r"check ?list|back ?side", re.I)
DRAFT_FORM_MESSAGE = ("This paper is the older draft of the Common Work Permit (its safety check 13 is about the back-side "
                      "checklist; on the current form it is about LOTO, and checks 11 and 12 differ too). Its ticks "
                      "would be recorded against the wrong checks, so it is not read. Use the current printed form, or "
                      "fill the permit in the tool.")


def draft_layout(printed_check13: Any) -> bool:
    return bool(_DRAFT_CHECK13.search(str(printed_check13 or "")))


def _unique(rows: list[dict[str, Any]], key) -> list[dict[str, Any]]:
    """Drop repeats (a row read twice where two photo halves overlap). Keeps the first."""
    seen, out = set(), []
    for r in rows:
        k = key(r)
        if k in seen:
            continue
        seen.add(k)
        out.append(r)
    return out


# Only lines 1, 7 and 11 have a write-in. The model sometimes puts that handwriting on the
# neighbouring line (e.g. the PPE list on line 6); there the form has no field, so it would be
# saved unseen. Move it to the line it belongs to when that one is empty, else drop it.
_PPE_WORDS = re.compile(r"helmet|harness|glove|shoe|boot|goggle|glass|mask|respirator|apron|ear ?(plug|muff)|"
                        r"face ?shield|visor|coverall|ppe|suit|jacket|belt|lanyard", re.I)
_DOC_NO = re.compile(r"hira|jsa|\b[a-z]{2,6}\s*/\s*[a-z0-9]{2,6}\s*/\s*\d", re.I)


def _rehome_details(checks: dict[str, dict[str, Any]]) -> None:
    homes = [c["code"] for c in jsl_cwp.SAFETY_CHECKS if c.get("detail")]
    nos = {c["code"]: c["no"] for c in jsl_cwp.SAFETY_CHECKS}
    for c in jsl_cwp.SAFETY_CHECKS:
        a = checks[c["code"]]
        if c.get("detail") or not a.get("detail"):
            continue
        text = a["detail"]
        a["detail"] = None
        if _PPE_WORDS.search(text):
            home = "S7"
        elif _DOC_NO.search(text):
            home = "S1"
        else:
            home = min(homes, key=lambda h: abs(nos[h] - c["no"]))
        if home in checks and not checks[home].get("detail"):
            checks[home]["detail"] = text


_DASHES = str.maketrans({chr(0x2013): "-", chr(0x2014): "-", chr(0x2212): "-"})  # en dash, em dash, minus sign


def _plain_dashes(v: str | None) -> str | None:
    """Handwriting has one dash; the reader sometimes types an en/em dash for it.
    A plain hyphen keeps locations searchable and the same as typed ones."""
    return v.translate(_DASHES) if v else v


# Letters a handwritten digit is misread as.
_DIGIT_LOOKALIKE = str.maketrans({"O": "0", "o": "0", "S": "5", "s": "5", "I": "1", "l": "1", "B": "8", "Z": "2", "z": "2"})


def clean_serial(v: Any) -> str | None:
    """The paper number. One digit misread as a letter ("0S08" for 0508) blocks closing the permit
    from its closed paper and slips past the duplicate check, so a lookalike letter standing
    between digits becomes the digit when that makes the whole number digits. A number that
    really has letters ("HRD/1042", "T-901", "12B") is left as it is."""
    t = base._clean_str(v, 60)
    if t and re.fullmatch(r"[0-9Oo]*[0-9][0-9Oo]*", t):  # only digits and the letter O: "O5OO" is 0500
        return t.translate(_DIGIT_LOOKALIKE)
    if t and t[0] in "0123456789Oo" and t[-1] in "0123456789Oo" and sum(c.isdigit() for c in t) * 2 >= len(t):
        fixed = t.translate(_DIGIT_LOOKALIKE)
        if fixed.isdigit():
            return fixed
    return t


def _at_clock(raw: Any) -> jsl_dates.Clock | None:
    """The time written in a signature's Date & Time ('16/12 - 9:00 AM' -> 9:00 AM), as written."""
    s = base._clean_str(raw, 40)
    if not s:
        return None
    parts = [p for p in s.replace(",", " ").split() if p not in ("-", "–", "@", "at")]
    if parts and _date(parts[0]):
        parts = parts[1:]
    return jsl_dates.clock(" ".join(parts)) if parts else None


def _plus(day: str, minutes: int) -> str:
    """'2026-12-17' + 1080 minutes -> '2026-12-17T18:00' (a date without a year stays without one)."""
    yearless = day.startswith("--")
    d = date(2000, int(day[2:4]), int(day[5:7])) if yearless else date.fromisoformat(day[:10])
    at = datetime(d.year, d.month, d.day) + timedelta(minutes=minutes)
    return at.strftime("--%m-%dT%H:%M" if yearless else "%Y-%m-%dT%H:%M")


def _gap(a: str, b: str) -> int:
    """Days from date a to date b as written; a date without a year is taken in the other's year."""
    def md(s: str) -> date:
        return date(2000, int(s[2:4]), int(s[5:7])) if s.startswith("--") else date(2000, int(s[5:7]), int(s[8:10]))

    try:
        if a.startswith("--") or b.startswith("--"):
            g = (md(b) - md(a)).days
            return g + 366 if g < -300 else g  # 31/12 to 01/01
        return (date.fromisoformat(b[:10]) - date.fromisoformat(a[:10])).days
    except ValueError:
        return 0


def _shown(day: str) -> str:
    return f"{day[5:7]}/{day[2:4]}" if day.startswith("--") else _dmy(date.fromisoformat(day[:10]))


def _window(out: dict[str, Any], data: dict[str, Any], take) -> None:  # noqa: ANN001
    """validFrom / validTo from the Date and Time line as written (jsl_dates.settle_window decides what a
    time with no AM / PM means: "17/12/26 to 17/12/26, 09 to 06 hrs" is 09:00-18:00 that day). A date
    left blank takes the other one, else the Date at the top. Notes in out["timeNotes"]; a note ending in
    jsl_dates.CHECK is a doubt the review flags."""
    conf = out["conf"]
    df, dt = take("dateFrom", _date), take("dateTo", _date)
    tf, tt = take("timeFrom", jsl_dates.clock), take("timeTo", jsl_dates.clock)
    notes: dict[str, str] = {}
    if df and not dt:
        dt, conf["dateTo"] = df, conf.get("dateFrom", 0)  # one date written for a same-day permit
    elif dt and not df:
        df, conf["dateFrom"] = dt, conf.get("dateTo", 0)
    elif not df and not dt and out.get("docDate") and (tf or tt):
        df = dt = out["docDate"]
        conf["dateFrom"] = conf["dateTo"] = min(conf.get("docDate", 0), LOW - 0.05)
        note = f"No date is written on the Date / Time line: the Date at the top ({_shown(df)}) is taken.{jsl_dates.CHECK}"
        notes = {"validFrom": note, "validTo": note}
    decl = data.get("declaration") if isinstance(data.get("declaration"), dict) else {}
    signed = [c for who in ("receiver", "issuer", "areaIncharge")
              if (c := _at_clock((decl.get(who) or {}).get("at") if isinstance(decl.get(who), dict) else None))]
    gap = _gap(df, dt) if df and dt else 0
    start, end, tnotes = jsl_dates.settle_window(tf, tt, gap if gap in (0, 1) else 0, out.get("shift"), signed)
    for k, n in tnotes.items():
        notes[k] = f"{notes[k]} {n}" if k in notes else n
    out["validFrom"] = _plus(df, start) if df and start is not None else None
    out["validTo"] = (_plus(df, end) if gap in (0, 1) else _plus(dt, end % jsl_dates.DAY)) if dt and end is not None else None
    out["timeNotes"] = notes
    out["timeWritten"] = {"validFrom": tf.text() if tf else None, "validTo": tt.text() if tt else None}
    out["_window"] = (start, end)
    conf["validFrom"] = min(conf.get("dateFrom", 0), conf.get("timeFrom", 0))
    conf["validTo"] = min(conf.get("dateTo", 0) or conf.get("dateFrom", 0), conf.get("timeTo", 0))


def _signed_clock(out: dict[str, Any], decl: dict[str, Any], clo: dict[str, Any], loto_confirm: Any) -> None:
    """A signature time written without AM / PM ('6:00') is read as the hour nearest the permit's From
    (declaration, LOTO) or To (closure): a closure signed "6:00" on a 09:00-18:00 permit is 18:00."""
    start, end = out.pop("_window", (None, None))
    rows = [(out["declaration"], decl, start), (out["closure"], clo, None if end is None else end % jsl_dates.DAY)]
    for parsed, raw, ref in rows:
        for who, person in parsed.items():
            r = raw.get(who) if isinstance(raw.get(who), dict) else {}
            _nearest_at(person, r.get("at"), ref)
    if isinstance(loto_confirm, dict):
        _nearest_at(out["lotoConfirm"], loto_confirm.get("at"), start)


def _nearest_at(person: dict[str, Any], raw: Any, ref: int | None) -> None:
    c = _at_clock(raw)
    at = person.get("at")
    if ref is None or c is None or c.mark or not 1 <= c.h <= 11 or not at or len(at) < 16:
        return
    best = jsl_dates.nearest(c, ref)
    if best != c.h * 60 + c.m:
        person["at"] = f"{at[:-5]}{best // 60:02d}:{best % 60:02d}"


def normalise_front(data: dict[str, Any]) -> dict[str, Any]:
    if data.get("isPermit") is False:
        return {"isPermit": False}
    out: dict[str, Any] = {"isPermit": True, "conf": {}, "unreadable": [], "notes": base._clean_str(data.get("notes"), 300),
                           "draftForm": draft_layout(data.get("printedCheck13"))}
    conf = out["conf"]

    def take(key: str, clean=lambda v: base._clean_str(v, 2000)):
        v, c = _fv(data.get(key))
        v = clean(v)
        conf[key] = c if v is not None else 0.0
        return v

    out["serialNo"] = take("serialNo", clean_serial)
    out["docDate"] = take("docDate", _date)
    out["unit"] = take("unit", lambda v: (base._clean_str(v, 4) or "").upper() or None)
    wt_raw, conf["workTypes"] = _fv(data.get("workTypes"))
    out["workTypes"] = jsl_cwp.clean_work_types(wt_raw)
    out["otherWorkType"] = take("otherWorkType", lambda v: base._clean_str(v, 120))
    out["shift"] = take("shift", jsl_cwp.clean_shift)
    _window(out, data, take)
    out["location"] = take("location", lambda v: _plain_dashes(base._clean_str(v, 300)))
    out["department"] = take("department", lambda v: _plain_dashes(base._clean_str(v, 120)))
    out["contractor"] = take("contractor", lambda v: _plain_dashes(base._clean_str(v, 160)))
    out["workDescription"] = take("workDescription", lambda v: _plain_dashes(base._clean_str(v, 2000)))

    checks, cconf = {}, {}
    raw_checks = data.get("checks") if isinstance(data.get("checks"), dict) else {}
    for c in jsl_cwp.SAFETY_CHECKS:
        x = raw_checks.get(c["code"]) if isinstance(raw_checks.get(c["code"]), dict) else {}
        a = _tok(x.get("a"))
        ans = {"Y": "YES", "YES": "YES", "N": "NO", "NO": "NO", "NA": "NA", "N/A": "NA"}.get(a)
        checks[c["code"]] = {"answer": ans, "detail": base._clean_str(x.get("d"), 300)}
        cconf[c["code"]] = base._conf(x.get("c"), 0.5) if ans else 0.0
    _rehome_details(checks)
    out["safetyChecks"], conf["checks"] = checks, cconf

    loto = data.get("loto") if isinstance(data.get("loto"), dict) else {}
    rows = []
    for r in (loto.get("rows") or [])[: jsl_cwp.MAX_LOTO_ROWS]:
        if isinstance(r, dict):
            control = base._clean_str(r.get("control"), 200)
            rows.append({"control": control, "controlType": base.guess_isolation_type(control) if control else None,
                         "lockNo": base._clean_str(r.get("lockNo"), 60), "tagged": base._clean_str(r.get("tagged"), 3),
                         "remarks": base._clean_str(r.get("remarks"), 300), "c": base._conf(r.get("c"), 0.5)})
    out["loto"] = {"sheetAttached": (base._clean_str(loto.get("sheetAttached"), 4) or "").upper() or None,
                   "rows": _unique([r for r in rows if r["control"] or r["lockNo"]],
                                   lambda r: (base.norm_name(r["control"] or ""), base.norm_name(r["lockNo"] or "")))}
    confirm = loto.get("confirm") if isinstance(loto.get("confirm"), dict) else {}
    out["lotoConfirm"] = {"signed": bool(confirm.get("signed")), "writtenName": base._clean_str(confirm.get("name"), 120),
                          "at": _signed_dt(confirm.get("at"))}

    gas = []
    for g in (data.get("gas") or [])[: jsl_cwp.MAX_GAS_ROWS]:
        if not isinstance(g, dict):
            continue
        t = _time(g.get("time"))
        gas.append({"time": t, "o2": jsl_cwp._num(g.get("o2")), "lel": jsl_cwp._num(g.get("lel")),
                    "toxicGas": base._clean_str(g.get("toxicGas"), 24), "toxicPpm": jsl_cwp._num(g.get("toxicPpm")),
                    "testerName": base._clean_str(g.get("tester"), 120), "c": base._conf(g.get("c"), 0.5)})
    out["gas"] = _unique([g for g in gas if g["o2"] is not None or g["lel"] is not None or g["toxicPpm"] is not None],
                         lambda g: g["time"] or (g["o2"], g["lel"], g["toxicPpm"]))

    persons = []
    for p in (data.get("persons") or [])[: jsl_cwp.MAX_PERSONS]:
        if isinstance(p, dict) and base._clean_str(p.get("name"), 120):
            persons.append({"name": base._clean_str(p.get("name"), 120), "htFit": bool(p.get("htFit")),
                            "signed": bool(p.get("signed")), "c": base._conf(p.get("c"), 0.5)})
    out["persons"] = _unique(persons, lambda p: base.norm_name(p["name"]))

    decl = data.get("declaration") if isinstance(data.get("declaration"), dict) else {}
    out["declaration"] = {k: _person(decl.get(k)) for k in ("receiver", "issuer", "areaIncharge")}
    clo = data.get("closure") if isinstance(data.get("closure"), dict) else {}
    items = clo.get("items") if isinstance(clo.get("items"), dict) else {}
    out["closureItems"] = {c: bool(items.get(c)) for c in jsl_cwp.CLOSURE_ITEM_CODES}
    out["closure"] = {k: _person(clo.get(k)) for k in ("receiver", "issuer", "areaIncharge")}
    _signed_clock(out, decl, clo, (data.get("loto") or {}).get("confirm") if isinstance(data.get("loto"), dict) else None)
    hand = []
    for h in (data.get("handover") or [])[: jsl_cwp.MAX_HANDOVER_ROWS]:
        if isinstance(h, dict) and any(h.get(k) for k in ("date", "timeFrom", "timeTo")):
            hand.append({"date": base._clean_str(h.get("date"), 20), "timeFrom": _time(h.get("timeFrom")),
                         "timeTo": _time(h.get("timeTo")), "receiverName": base._clean_str(h.get("receiverName"), 120),
                         "receiverSigned": bool(h.get("receiverSigned")),
                         "issuerName": base._clean_str(h.get("issuerName"), 120),
                         "issuerSigned": bool(h.get("issuerSigned"))})
    out["handover"] = _unique(hand, lambda h: (h["date"], h["timeFrom"], h["timeTo"]))
    out["unreadable"] = [str(k)[:40] for k in (data.get("unreadable") or []) if isinstance(k, str)][:40]
    return out


def normalise_back(data: dict[str, Any]) -> dict[str, Any]:
    if not data or data.get("isBackSide") is False:
        return {"present": False, "backSide": {}, "blockConf": {}, "unreadable": []}
    answers = data.get("answers") if isinstance(data.get("answers"), dict) else {}
    remarks = data.get("remarks") if isinstance(data.get("remarks"), dict) else {}
    back: dict[str, dict[str, Any]] = {}
    for code, v in answers.items():
        if code not in jsl_cwp.ITEM_BY_CODE:
            continue
        a = _tok(v)
        ans = {"D": "DONE", "DONE": "DONE", "Y": "DONE", "NA": "NA", "N/A": "NA"}.get(a)
        if not ans:
            continue
        bcode = jsl_cwp.ITEM_BY_CODE[code][0]
        back.setdefault(bcode, {})[code] = {"answer": ans, "remark": base._clean_str(remarks.get(code), 300)}
    bconf = {k: base._conf(v, 0.5) for k, v in (data.get("blockConfidence") or {}).items() if k in jsl_cwp.BLOCK_BY_CODE} \
        if isinstance(data.get("blockConfidence"), dict) else {}
    ver = data.get("verified") if isinstance(data.get("verified"), dict) else {}
    return {
        "present": True, "backSide": back, "blockConf": bconf,
        "serialNo": clean_serial(data.get("serialNo")),
        "otherPrecautions": base._clean_str(data.get("otherPrecautions"), 2000),
        "allBlocksCompleted": bool(data.get("allBlocksCompleted")),
        "verified": {k: _person(ver.get(k)) for k in ("receiver", "issuer", "areaIncharge", "gasTester")},
        "unreadable": [str(k)[:12] for k in (data.get("unreadable") or []) if isinstance(k, str)][:80],
    }


_GENERIC = {"mill", "line", "section", "area", "bay", "plant", "unit", "shop", "the", "of", "and", "no", "near",
            "at", "side", "floor", "building", "dept", "department", "zone"}


def _words(s: str) -> set[str]:
    return {w for w in re.split(r"[^a-z0-9]+", (s or "").lower()) if w}


def suggest_area(location: str, unit: str | None, areas: list[tuple[str, str]]) -> tuple[str | None, str | None, float]:
    """The area whose name's words show up in the written location ("HRD Finishing Bay - EOT
    Crane 4" → "HRD - Finishing Mill"). Needs one distinctive word in common (not the unit, not
    "mill" / "line"...) and a clear lead over the next area; else (None, None, 0)."""
    loc = _words(location)
    unit_w = (unit or "").lower()
    scored = []
    for aid, name in areas:
        words = _words(name)
        if not words:
            continue
        special = words - _GENERIC - {"hrd", "crd", unit_w}
        hit = special & loc
        if not hit:
            continue
        score = (2 * len(hit) + len((words - special) & loc)) / (2 * len(special) + len(words - special))
        if unit_w and unit_w in words:
            score += 0.15  # same unit as ticked on the paper
        elif unit_w and ({"hrd", "crd"} & words):
            score -= 0.3   # the other unit
        scored.append((score, aid, name))
    scored.sort(key=lambda x: -x[0])
    if not scored or scored[0][0] < 0.4 or (len(scored) > 1 and scored[1][0] > scored[0][0] - 0.1):
        return None, None, 0.0
    return scored[0][1], scored[0][2], min(scored[0][0], 0.69)


def _status(conf: float, unreadable: bool, has_value: bool) -> str:
    if unreadable:
        return "unreadable"
    if not has_value:
        return "blank"
    return "low" if conf < LOW else "ok"


def _day(s: Any) -> date | None:
    try:
        return date.fromisoformat(str(s)[:10]) if s else None
    except ValueError:
        return None


def _dmy(d: date) -> str:
    return d.strftime("%d/%m/%Y")


# Handwritten digits that are read for one another.
_LOOK_ALIKE = {frozenset(p) for p in ("12", "17", "27", "02", "06", "38", "35", "58", "56", "49", "14", "01")}
_SIGNED_BOXES = (("declaration", "receiver", "Permit Receiver"), ("declaration", "issuer", "Permit Issuer"),
                 ("declaration", "areaIncharge", "Area In-charge"), ("closure", "receiver", "closure: Permit Receiver"),
                 ("closure", "issuer", "closure: Permit Issuer"), ("closure", "areaIncharge", "closure: Area In-charge"))


def _misread_digit(read: date, true: date) -> bool:
    """Could `true` have been read as `read`? One digit of the day or month differs, and it is a
    look-alike or it moves the date by ten days or more (11 -> 21), which no permit of 8 hours
    does. Never the year: settle_years decides that (paper 03: a From of 2026 was "corrected" to
    the year 2025 the reader had made up for the signatures)."""
    if read.year != true.year:
        return False
    diff = [(a, b) for a, b in zip(_dmy(read), _dmy(true)) if a != b]
    return len(diff) == 1 and (abs((read - true).days) >= 10 or frozenset(diff[0]) in _LOOK_ALIKE)


def _at(s: Any) -> datetime | None:
    """'2026-12-16T09:00' → datetime; None for blank, a date without a year or junk."""
    try:
        return datetime.fromisoformat(str(s)[:16]) if s and len(str(s)) >= 16 else None
    except ValueError:
        return None


def settle_years(front: dict[str, Any], today: str | None) -> tuple[dict[str, str], str | None]:
    """Give every date on the paper its year, before any other date check.

    1. A year read about a year away from today is a misread (or made up): paper 03 (PTW-JSL-HSR-00012,
       2026-12-16) has "16/12 - 9:00 AM" in its signature boxes, the reader wrote 16/12/2025, and the
       permit was saved valid on 17/12/2025. Only the year changes (jsl_cwp.year_fixed); an old paper
       keeps its date.
    2. A date written with no year ('--12-16' from _date) takes the year that puts it nearest the
       permit's From date (else the header Date, else today). That is how the form is filled in, so it
       is not pointed out.
    Returns ({field: note} for corrected years, one warning for the review or None). The date as first
    read is kept in front["readAs"] for the notes settle_dates writes."""
    now = _day(today)
    read_as: dict[str, str] = front.setdefault("readAs", {})
    labels = {"docDate": "the Date at the top", "validFrom": "From", "validTo": "To"}
    boxes = [(front[part][who], label) for part, who, label in _SIGNED_BOXES] + [(front["lotoConfirm"], "LOTO")]
    notes: dict[str, str] = {}
    changed: list[str] = []

    def misread_year(value: Any) -> tuple[str, date, date] | None:
        d = _day(value)
        c = jsl_cwp.year_fixed(d, now) if d and now else None
        return (c.isoformat() + str(value)[10:], d, c) if c else None

    for key, label in labels.items():
        if fixed := misread_year(front.get(key)):
            front[key], old, new = fixed
            read_as[key] = _dmy(old)
            notes[key] = (f"Read as {_dmy(old)}, a year away from today: taken as {_dmy(new)}, the same day in "
                          f"{new.year}. Check it against the paper.")
            changed.append(f"{label} was read as {_dmy(old)}, taken as {_dmy(new)}")
    for box, label in boxes:
        if fixed := misread_year(box.get("at")):
            box["at"], old, new = fixed
            changed.append(f"the {label} signature was read as {_dmy(old)}, taken as {_dmy(new)}")

    def with_year(value: Any, ref: date) -> Any:
        dm = _no_year(value)
        if not dm:
            return value
        d = jsl_cwp.year_for(dm[0], dm[1], ref)
        return d.isoformat() + str(value)[7:] if d else None  # 29/02 with no leap year near: left blank

    ref = _day(front.get("validFrom")) or _day(front.get("docDate")) or now or date.today()
    front["validFrom"] = with_year(front.get("validFrom"), ref)
    ref = _day(front.get("validFrom")) or ref
    for key in ("docDate", "validTo"):
        front[key] = with_year(front.get(key), ref)
    for box, _ in boxes:
        if box.get("at"):
            box["at"] = with_year(box["at"], ref)
    if not changed:
        return notes, None
    return notes, ("Year corrected (a paper permit is digitised days after it is written, not a year): "
                   + "; ".join(changed) + ". Check it against the paper.")


# A declaration is signed when the permit is issued, so it is signed on the day the permit starts at
# about its From time, or the evening before an early start. A From a whole day away from the
# signatures at the same clock time is the day misread (paper 03: From read as 17/12, the receiver,
# issuer and area in-charge signed 16/12 at 9:00, 9:10 and 9:00 for 9:00 to 16:00).
SLIP_GAP = timedelta(hours=16)  # From this far from every declaration signature ...
SLIP_FIT = timedelta(hours=3)   # ... and this close to one of them on the signature day: the day is misread


def _slipped_from(front: dict[str, Any], usual: date) -> datetime | None:
    """The From date and time on the signature day `usual` when From was read a day off it, else None."""
    vf = _at(front.get("validFrom"))
    if vf is None or abs((vf.date() - usual).days) != 1:
        return None
    signed = [t for who in ("receiver", "issuer", "areaIncharge")
              if (t := _at((front["declaration"].get(who) or {}).get("at")))
              and t.date() == usual and (t.hour, t.minute) != (0, 0)]  # 00:00 = only a date was written
    if not signed:
        return None
    moved = vf + (usual - vf.date())
    if min(abs(vf - t) for t in signed) >= SLIP_GAP and min(abs(moved - t) for t in signed) <= SLIP_FIT:
        return moved
    return None


def settle_dates(front: dict[str, Any]) -> tuple[dict[str, str], str | None]:
    """Correct a date whose one digit was misread, from the other dates on the same paper.

    The permit is valid for 8 hours at most and is signed the day the work starts, so the dates on
    one paper are the same day, or the next one on a night shift. The reader takes each date on its
    own and can read 11/12 as 21/12 with full confidence (paper 0507, 2026-12-12: saved as
    21 Dec although every signature said 11 Dec). When at least two signatures agree on a day and
    another date is one misread digit away from it, that day is filled in. The header Date counts as
    one more date here but is never changed (build_review compares it). A From a day away from the
    signatures at the same clock time is the day misread too (_slipped_from). Nothing is changed
    silently: returns ({field: note} for validFrom / validTo, one warning for the review or None)."""
    boxes = [(front[part][who], label) for part, who, label in _SIGNED_BOXES]
    boxes.append((front["lotoConfirm"], "LOTO"))
    days = [d for box, _ in boxes if (d := _day(box.get("at")))]
    if doc := _day(front.get("docDate")):
        days.append(doc)
    if not days:
        return {}, None
    usual = max(sorted(set(days)), key=days.count)
    if days.count(usual) < 2 or days.count(usual) * 2 <= len([d for d in days if d != usual + timedelta(days=1)]):
        return {}, None
    read_as = front.get("readAs") or {}

    def settled(d: date | None) -> date | None:
        if d is None or abs((d - usual).days) <= 1:
            return None
        return next((t for t in (usual, usual + timedelta(days=1)) if _misread_digit(d, t)), None)

    notes: dict[str, str] = {}
    changed: list[str] = []
    if moved := _slipped_from(front, usual):
        read_from = _at(front["validFrom"])
        shift = moved - read_from
        first = min(t for who in ("receiver", "issuer", "areaIncharge")
                    if (t := _at((front["declaration"].get(who) or {}).get("at"))) and t.date() == usual
                    and (t.hour, t.minute) != (0, 0))
        why = f"The declaration on the paper is signed on {_dmy(usual)} at {first:%H:%M}"
        for key, label in (("validFrom", "From"), ("validTo", "To")):
            at = _at(front.get(key))
            # To moves with From when it was read on From's day or the next one (a night shift keeps its shape).
            if at is None or not 0 <= (at.date() - read_from.date()).days <= 1:
                continue
            was = read_as.get(key) or _dmy(at.date())
            front[key] = (at + shift).strftime("%Y-%m-%dT%H:%M")
            notes[key] = f"Read as {was}. {why}, so {_dmy((at + shift).date())} is filled in. Check it against the paper."
            changed.append(f"{label} was read as {was}")
    for key, label in (("validFrom", "From"), ("validTo", "To")):
        read = _day(front.get(key))
        true = settled(read)
        if read and true:
            was = read_as.get(key) or _dmy(read)
            front[key] = true.isoformat() + front[key][10:]
            notes[key] = (f"Read as {was}. The signatures on the paper say {_dmy(usual)}, so {_dmy(true)} is "
                          "filled in. Check it against the paper.")
            changed.append(f"{label} was read as {was}")
    for box, label in boxes:
        read = _day(box.get("at"))
        true = settled(read)
        if read and true:
            box["at"] = true.isoformat() + box["at"][10:]
            changed.append(f"the {label} signature was read as {_dmy(read)}")
    if not changed:
        return {}, None
    return notes, (f"Date corrected to match the other dates on the paper ({_dmy(usual)}): " + "; ".join(changed)
                   + ". Check it against the paper.")


def date_doubts(front: dict[str, Any], today: str | None) -> tuple[dict[str, str], list[str]]:
    """Handwritten digits are the commonest misread (04 → 24, 12 → 17). The model reads
    them confidently, so check the dates against each other and against today.
    Returns ({field: note} for validFrom / validTo, [warnings])."""
    notes: dict[str, str] = {}
    warnings: list[str] = []
    now = _day(today)
    vf, vt = _day(front.get("validFrom")), _day(front.get("validTo"))
    signed = [d for d in (_day((front["declaration"].get(k) or {}).get("at"))
                          for k in ("receiver", "issuer", "areaIncharge")) if d]
    if vf:
        if signed:
            usual = max(set(signed), key=signed.count)
            if abs((vf - usual).days) > 1:
                notes["validFrom"] = f"Check the date: the declaration is signed on {_dmy(usual)}."
        if "validFrom" not in notes and now and (vf - now).days > 1:
            notes["validFrom"] = f"Check the date: {_dmy(vf)} is in the future."
        if "validFrom" not in notes and now and (now - vf).days > 60:
            notes["validFrom"] = f"Check the date: {_dmy(vf)} is more than two months ago."
        if "validFrom" not in notes and now and (now - vf).days > 3:
            notes["validFrom"] = f"Check the date: {_dmy(vf)} is {(now - vf).days} days before today."
    if vt and vf and (vt - vf).days > 1:
        notes["validTo"] = f"Check the date: the permit would end {(vt - vf).days} days after it starts."
    elif vt and "validFrom" in notes and vt == vf:
        notes["validTo"] = notes["validFrom"]
    future = sorted({d for d in signed if now and (d - now).days > 1})
    if future:
        warnings.append("A signature on the paper is dated in the future (" + ", ".join(_dmy(d) for d in future)
                        + "). Check the dates against the paper.")
    return notes, warnings


def build_review(front: dict[str, Any], back: dict[str, Any], m: base.Masters, today: str | None = None) -> dict[str, Any]:
    """Front + back + masters → what the review screen edits and import_paper takes.
    `today` (plant-local YYYY-MM-DD) lets the dates be sanity-checked."""
    # Before anything takes a date from the form: every date gets its year, then a misread day is settled.
    year_notes, year_fix = settle_years(front, today)
    date_notes, date_fix = settle_dates(front)
    date_notes = {**year_notes, **date_notes}
    warnings: list[str] = list(front.get("warnings") or [])
    conf = front["conf"]
    unread = set(front.get("unreadable") or [])

    def field(key: str, value: Any, text: Any = None, note: str | None = None, status: str | None = None) -> dict[str, Any]:
        c = conf.get(key, 0.0)
        return {"value": value, "text": text if text is not None else value, "confidence": round(c, 2),
                "status": status or _status(c, key in unread, value not in (None, "", [])), "note": note}

    fields: dict[str, Any] = {}
    for k in ("serialNo", "unit", "shift", "location", "workDescription", "validFrom", "validTo", "otherWorkType"):
        fields[k] = field(k, front.get(k))
    doc_day = _day(front.get("docDate"))
    fields["docDate"] = field("docDate", front.get("docDate"), text=_dmy(doc_day) if doc_day else None)
    # A JSL paper number is digits; letters in it are a misread ("2 Sug" for 12546, 2026-12-15).
    if front.get("serialNo") and re.search(r"[A-Za-z]", front["serialNo"]) and fields["serialNo"]["status"] in ("ok", "low"):
        fields["serialNo"] = {**fields["serialNo"], "status": "low",
                              "note": "The paper number was read with letters in it. Check it against the paper."}

    # Department and contractor / agency: as written, linked to the plant's masters on a near-exact name.
    def linked(key: str, options: list[tuple[str, str]], threshold: float, what: str) -> str | None:
        text = front.get(key)
        if not text:
            fields[key] = field(key, None)
            return None
        mt = base.match_name(text, options, threshold=threshold)
        f = field(key, text)
        if mt.id:
            f["note"] = f"Matched to {mt.name}"
        else:
            f["note"] = f"Kept as written: no {what} has this name."
        fields[key] = {**f, "linkedId": mt.id, "candidates": mt.candidates}
        return mt.id

    department_id = linked("department", m.departments, 0.8, "department of this plant")
    contractor_id = linked("contractor", m.contractors, 0.85, "registered contractor")
    fields["workTypes"] = field("workTypes", front.get("workTypes"))
    doubts, date_warnings = date_doubts(front, today)
    warnings += date_warnings
    doubts.update(date_notes)
    written = front.get("timeWritten") or {}
    for k in ("validFrom", "validTo"):  # shown as "On the paper: ..." beside the box: day first, like the paper
        d, value = _day(fields[k]["value"]), fields[k]["value"]
        fields[k]["text"] = None if k in date_notes or d is None else f"{_dmy(d)} {written.get(k) or value[11:]}"
    for fix in (date_fix, year_fix):
        if fix:
            warnings.insert(0, fix)
    # The header Date is never corrected from the other dates: when every date on the page was
    # misread the same way, it is the one that shows it (paper 12546: 14/12 read as 04/12 throughout).
    start = _day(front.get("validFrom"))
    if doc_day and start and abs((start - doc_day).days) > 1:
        msg = (f"The Date at the top of the paper was read as {_dmy(doc_day)}, but the permit's From date as "
               f"{_dmy(start)}. One of them is misread: check both against the paper.")
        warnings.insert(0, msg)
        doubts["validFrom"] = msg
        doubts["docDate"] = msg
    for k, note in doubts.items():
        if k in fields and fields[k]["status"] in ("ok", "low"):
            fields[k] = {**fields[k], "status": "low", "note": note}
    # What a time written without AM / PM was taken as (jsl_dates.settle_window): shown beside the box,
    # and flagged when it is a doubt (a night shift, a date taken from the top of the page).
    for k, note in (front.get("timeNotes") or {}).items():
        f = fields.get(k)
        if not f or f["status"] not in ("ok", "low"):
            continue
        low = f["status"] == "low" or note.endswith(jsl_dates.CHECK)
        fields[k] = {**f, "status": "low" if low else "ok",
                     "note": f"{f['note']} {note}" if f.get("note") and k in doubts else note}

    # Area: the written location against the plant's areas. A near-exact name is a match; else the
    # area whose distinctive words appear in the location is suggested (and flagged for a check).
    area_id = None
    if front.get("location"):
        mt = base.match_name(front["location"], m.areas, threshold=0.8)
        if mt.id:
            area_id = mt.id
            fields["area"] = {"value": mt.id, "text": front["location"], "confidence": round(mt.score, 2),
                              "status": "ok", "note": f"Matched to {mt.name}", "candidates": mt.candidates}
        else:
            sid, sname, sscore = suggest_area(front["location"], front.get("unit"), m.areas)
            area_id = sid
            # No area matches: the permit is filed under "Location not specified" (no area),
            # still flagged so someone who knows the area can pick it.
            fields["area"] = {"value": sid, "text": front["location"], "confidence": round(sscore, 2),
                              "status": "low",
                              "note": (f"Suggested from the location: {sname}. Check it." if sid
                                       else f"No area of this plant matches the location, so it goes under "
                                            f"{NOT_SPECIFIED}. Pick an area if you know it."),
                              "candidates": mt.candidates}
    else:
        fields["area"] = {"value": None, "text": None, "confidence": 0, "status": "blank", "note": None}

    # People: the three signatories as written, with the user account when there is one.
    people: dict[str, Any] = {}
    for key, src in (("receiver", "receiver"), ("issuer", "issuer"), ("areaIncharge", "areaIncharge")):
        name = (front["declaration"].get(src) or {}).get("name") or (front["closure"].get(src) or {}).get("name") \
            or ((back.get("verified") or {}).get(src) or {}).get("name")
        mt = base.match_person(name, m.users) if name else base.Match(None, None, 0.0, reason="blank")
        people[key] = {"text": name, "userId": mt.id, "name": mt.name, "score": round(mt.score, 2),
                       "status": "ok" if mt.id else ("blank" if not name else "unresolved"),
                       "reason": mt.reason, "candidates": mt.candidates}

    # Persons on the job → users where a name matches.
    persons = []
    for p in front.get("persons") or []:
        mt = base.match_person(p["name"], m.users)
        persons.append({"name": p["name"], "userId": mt.id, "matchedName": mt.name, "htFit": p["htFit"],
                        "signed": p.get("signed", False),
                        "confidence": round(p["c"], 2), "candidates": [] if mt.id else mt.candidates})

    # Gas rows: the time on the paper + the permit's start date.
    day = (front.get("validFrom") or "")[:10] or None
    gas = []
    for g in front.get("gas") or []:
        at = f"{day}T{g['time']}" if day and g.get("time") else None
        tlv = jsl_cwp.TOXIC_GAS_DEFAULT_TLV_PPM.get((g.get("toxicGas") or "").upper().replace(" ", ""))
        gas.append({"at": at, "o2": g["o2"], "lel": g["lel"], "toxicGas": g["toxicGas"], "toxicPpm": g["toxicPpm"],
                    "toxicTlv": tlv if g.get("toxicPpm") is not None else None, "testerName": g["testerName"],
                    "phase": "BEFORE_ISSUE", "confidence": round(g["c"], 2)})
    for g in gas[1:]:
        g["phase"] = "EXTENSION" if front.get("handover") else "RETEST"

    # Back side: only the blocks of the work types ticked on the front. The form shows no others,
    # so anything kept there would be saved unseen. A block the reader marked all-NA is noise
    # (blank on the paper); a block with Done ticks may mean a work type was missed: say so.
    applicable = set(jsl_cwp.applicable_blocks(front.get("workTypes") or []))
    back_side = {}
    for bcode, items in (back.get("backSide") or {}).items():
        if bcode in applicable:
            back_side[bcode] = items
        elif any(v.get("answer") == "DONE" for v in items.values()):
            title = jsl_cwp.BLOCK_BY_CODE[bcode]["title"]
            warnings.append(f"Block {bcode} ({title}) on the back side has ticks, but that type of work is not ticked on "
                            "the front. If it was missed, tick the type of work and fill the block.")

    loto_rows = [{"controlType": r["controlType"], "control": r["control"], "lockNo": r["lockNo"],
                  "tagged": {"Y": "Y", "YES": "Y", "N": "N", "NO": "N"}.get((r["tagged"] or "").upper()),
                  "remarks": r["remarks"], "confidence": round(r["c"], 2)} for r in front["loto"]["rows"]]

    record = {
        "workTypes": front.get("workTypes") or [],
        "otherWorkType": front.get("otherWorkType"),
        "unit": (front.get("unit") or "") if (front.get("unit") or "") in jsl_cwp.UNITS else None,
        "shift": (front.get("shift") or "") if (front.get("shift") or "") in jsl_cwp.SHIFTS else None,
        "department": front.get("department"),
        "contractorAgency": front.get("contractor"),
        "safetyChecks": front["safetyChecks"],
        "loto": {"sheetAttached": front["loto"]["sheetAttached"] if front["loto"]["sheetAttached"] in ("YES", "NO") else None,
                 "rows": loto_rows},
        "gasLog": gas,
        "persons": [{"name": p["name"], "userId": p["userId"], "htFit": p["htFit"], "signed": p["signed"]} for p in persons],
        "backSide": back_side,
        "otherPrecautions": back.get("otherPrecautions"),
        "allBlocksCompleted": bool(back.get("allBlocksCompleted")) if back.get("present") else None,
        "docDate": front.get("docDate"),
    }

    signatures = {
        "receiver": {**front["declaration"]["receiver"], "writtenName": front["declaration"]["receiver"]["name"]},
        "issuer": {**front["declaration"]["issuer"], "writtenName": front["declaration"]["issuer"]["name"]},
        "areaIncharge": {**front["declaration"]["areaIncharge"], "writtenName": front["declaration"]["areaIncharge"]["name"]},
        "closureReceiver": {**front["closure"]["receiver"], "writtenName": front["closure"]["receiver"]["name"]},
        "closureIssuer": {**front["closure"]["issuer"], "writtenName": front["closure"]["issuer"]["name"]},
        "closureAreaIncharge": {**front["closure"]["areaIncharge"], "writtenName": front["closure"]["areaIncharge"]["name"]},
        "lotoConfirm": front["lotoConfirm"],
    }
    verified = back.get("verified") or {}
    for key, src in (("checklistReceiver", "receiver"), ("checklistIssuer", "issuer"),
                     ("checklistAreaIncharge", "areaIncharge"), ("checklistGasTester", "gasTester")):
        v = verified.get(src) or {}
        signatures[key] = {"signed": bool(v.get("signed")), "at": None, "writtenName": v.get("name")}
    for s in signatures.values():
        if "writtenName" in s:
            s.pop("name", None)

    # Paper serial number: front, else back; flag if they disagree.
    serial = front.get("serialNo") or back.get("serialNo")
    if front.get("serialNo") and back.get("serialNo") and base.norm_name(front["serialNo"]) != base.norm_name(back["serialNo"]):
        warnings.append(f"The serial number differs between the front ({front['serialNo']}) and back ({back['serialNo']}).")
    if not back.get("present"):
        warnings.append("The back side (precautions checklist) was not found in the scan. Photograph it too, or tick it on the form.")
    if front.get("workTypes") and back.get("present"):
        missing = [b for b in jsl_cwp.applicable_blocks(front["workTypes"]) if b not in (back.get("backSide") or {})]
        if missing:
            warnings.append("No ticks were read on the back side for block(s) " + ", ".join(missing) + ".")
    unnamed = [label for key, label in (("receiver", "Permit Receiver"), ("issuer", "Permit Issuer"),
                                        ("areaIncharge", "Area In-charge")) if not people[key]["text"]]
    if unnamed:
        warnings.append("No name was read for the " + " and the ".join(unnamed) + ". Type it as written on the paper.")

    closure_items = {k: ("DONE" if v else None) for k, v in front["closureItems"].items()}
    # A closure signed or dated shows as stage CLOSED: recorded directly as closed, late
    # submitted (live, from the boxes as corrected); ticks without one are only a prompt.
    if not jsl_cwp.closure_on_paper(signatures) and any(closure_items.values()):
        warnings.append("Closure ticks were read on the paper, but no closure signature or date. Check the paper: "
                        "if it is closed, tick the closure signatures and it is recorded as closed.")
    flagged = sum(1 for f in fields.values() if f["status"] in ("low", "unreadable", "unresolved"))
    flagged += sum(1 for c, v in front["conf"].get("checks", {}).items() if record["safetyChecks"][c]["answer"] and v < LOW)
    block_conf = {k: v for k, v in (back.get("blockConf") or {}).items() if k in back_side}
    flagged += sum(1 for v in block_conf.values() if v < LOW)
    return {
        "record": record,
        "validFrom": front.get("validFrom"), "validTo": front.get("validTo"),
        "location": front.get("location"), "workDescription": front.get("workDescription"),
        "areaId": area_id, "paperSerialNo": serial,
        "departmentId": department_id, "contractorCompanyId": contractor_id,
        "fields": fields,
        "checkConfidence": {k: round(v, 2) for k, v in front["conf"].get("checks", {}).items()},
        "blockConfidence": {k: round(v, 2) for k, v in block_conf.items()},
        "backUnreadable": back.get("unreadable") or [],
        "people": people,
        "persons": persons,
        "signatures": signatures,
        "closure": {"items": closure_items},
        "handover": front.get("handover") or [],
        "stage": (stage := jsl_cwp.paper_stage(signatures)[0]),
        "stageLabel": jsl_cwp.STAGE_LABEL[stage],
        "unreadable": sorted(unread),
        "flagged": flagged,
        "warnings": warnings,
        "dateCorrection": " ".join(f for f in (year_fix, date_fix) if f) or None,
        "notes": front.get("notes"),
    }


# ── photo tiling ───────────────────────────────────────────────────────────
# The model sees at most ~1568 visual tokens per image (28 px patches), so a whole A4 photo
# reaches it at about 920 x 1300 px: too small for handwritten digits (04 read as 24, L-118
# as L-318). Each portrait page goes as TILE_ROWS overlapping horizontal strips instead, each
# just under the token cap, so the handwriting reaches the model 1.3-1.6x larger.
TILE_IMAGES = True
TILE_ROWS = 3
TILE_PIXELS = 1_140_000   # ≈1450 visual tokens
TILE_OVERLAP = 0.05       # of the page height, added above and below every cut
_PARTS = {2: ("top half", "bottom half"), 3: ("top third", "middle third", "bottom third")}


@dataclass(frozen=True)
class TileSize:
    edge: int        # longest side of a strip sent
    pixels: int      # pixels in a strip at most
    upscale: float   # how much a strip may be enlarged


TILES = TileSize(1568, TILE_PIXELS, 1.0)  # the old read (anthropic_model): never enlarged
# Paper 6869 (2026-12-17) was photographed at 960 x 1280. Its back side's Done / NA boxes, sent at that
# size, were read 7-8 of 12 right by Opus 5.5 (NA ticks taken for Done); the same strips enlarged 2x,
# 12 of 12 by Opus 5.5 and Sonnet 5.5, twice each. A model that sees 2576 px gets them up to that size.
TILES_ENLARGED = TileSize(2576, 2_600_000, 2.0)
TILES_ENLARGED_1568 = TileSize(1568, TILE_PIXELS, 2.0)  # a reader model that sees at most 1568 px


def _strips(f: base.ScanFile, rows: int, size: TileSize = TILES) -> list[tuple[str, base.ScanFile]] | None:
    try:
        from PIL import Image, ImageOps  # noqa: PLC0415

        im = Image.open(io.BytesIO(f.data))
        im = ImageOps.exif_transpose(im).convert("RGB")
    except Exception:  # noqa: BLE001  (unreadable here: the model gets the photo as it is)
        return None
    w, h = im.size
    if h < 1.2 * w or h < 900:  # landscape or small: one page at full detail anyway
        return None
    ov = int(h * TILE_OVERLAP)
    out = []
    for i, part in enumerate(_PARTS[rows]):
        box = (0, max(0, h * i // rows - ov), w, min(h, h * (i + 1) // rows + ov))
        t = im.crop(box)
        sc = min(size.upscale, math.sqrt(size.pixels / (t.width * t.height)), size.edge / max(t.size))
        if sc != 1.0:
            t = t.resize((max(1, round(t.width * sc)), max(1, round(t.height * sc))), Image.LANCZOS)
        buf = io.BytesIO()
        t.save(buf, "JPEG", quality=88)
        out.append((part, base.ScanFile(f"{f.name} ({part})", "image/jpeg", buf.getvalue())))
    return out


def tile_photos(files: list[base.ScanFile], noun: str = "Photo",
                size: TileSize = TILES) -> tuple[list[base.ScanFile], list[str]]:
    """Photos → (images to send, a label for each). A PDF goes as it is."""
    if not TILE_IMAGES or not files or files[0].media_type == "application/pdf":
        return files, []
    out, labels = [], []
    n = len(files)
    for i, f in enumerate(files, 1):
        strips = _strips(f, TILE_ROWS, size)
        if not strips:
            out.append(f)
            labels.append(f"{noun} {i} of {n}:")
            continue
        for part, tf in strips:
            out.append(tf)
            labels.append(f"{noun} {i} of {n}, {part}:")
    return out, labels


# The Date / Time line is the smallest handwriting on the form. In the strips its digits are so
# small that 11/12/2026 on a PDF came back as 21/12/2026 on 6 of 7 papers (2026-12-12), and every
# one was read right once this part of the page also went enlarged. Share of the page: left, top,
# right, bottom; wide enough for a photo that is not cut exactly to the sheet.
HEADER_BOX = (0.0, 0.06, 0.68, 0.32)
# The "Date:-" box at the top right, enlarged on its own: it is the one date written apart from the
# others, so it is read as an independent check on them.
DOC_DATE_BOX = (0.52, 0.0, 1.0, 0.11)


def header_zoom(page: base.ScanFile, box: tuple[float, float, float, float] = HEADER_BOX,
                name: str = "date line") -> base.ScanFile | None:
    """The date, time and location lines of the first page (or `box`), enlarged. None for a
    page that is not sent in strips (landscape, small or unreadable)."""
    if not TILE_IMAGES:
        return None
    try:
        from PIL import Image, ImageOps  # noqa: PLC0415

        im = ImageOps.exif_transpose(Image.open(io.BytesIO(page.data))).convert("RGB")
    except Exception:  # noqa: BLE001
        return None
    w, h = im.size
    if h < 1.2 * w or h < 900:
        return None
    left, top, right, bottom = box
    t = im.crop((int(w * left), int(h * top), int(w * right), int(h * bottom)))
    sc = min(2.0, math.sqrt(TILE_PIXELS / (t.width * t.height)), 1568 / max(t.size))
    t = t.resize((max(1, round(t.width * sc)), max(1, round(t.height * sc))), Image.LANCZOS)
    buf = io.BytesIO()
    t.save(buf, "JPEG", quality=90)
    return base.ScanFile(f"{page.name} ({name})", "image/jpeg", buf.getvalue())


def doc_date_zoom(page: base.ScanFile) -> base.ScanFile | None:
    return header_zoom(page, DOC_DATE_BOX, "header date")


# ── PDF → page images ──────────────────────────────────────────────────────
# Sent as a document, a PDF page reaches the model as one small image (and a typed
# text layer, if any, that carries no ticks): S12 "NA" came back "NO", signatories
# landed among the persons. Rendered and tiled, a PDF reads like photographed pages.
PDF_RENDER_EDGE = 2400
PDF_MAX_PAGES = base.MAX_IMAGES
# PDFium is not thread-safe: two scans rendering at once in to_thread workers crash the
# process. One render at a time per process (a page takes ~0.2 s).
_PDFIUM_LOCK = threading.Lock()


def render_pdf(f: base.ScanFile) -> list[base.ScanFile] | None:
    """PDF pages → JPEG page images. None when the renderer is missing or cannot open the
    file: the PDF then goes to the model as a document, as before."""
    try:
        import pypdfium2 as pdfium  # noqa: PLC0415
    except ImportError:
        return None
    with _PDFIUM_LOCK:
        return _render(pdfium, f)


def _render(pdfium, f: base.ScanFile) -> list[base.ScanFile] | None:  # noqa: ANN001
    try:
        pdf = pdfium.PdfDocument(f.data)
    except Exception:  # noqa: BLE001  (encrypted / damaged: let the document path report it)
        return None
    try:
        n = len(pdf)
        if n > PDF_MAX_PAGES:
            raise base.ScanError(f"This PDF has {n} pages. Send only the permit's front and back "
                                 f"(at most {PDF_MAX_PAGES} pages), or photograph them.")
        out = []
        for i in range(n):
            page = pdf[i]
            try:
                w, h = page.get_size()
                im = page.render(scale=PDF_RENDER_EDGE / max(w, h, 1)).to_pil().convert("RGB")
            finally:
                page.close()
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=85)
            out.append(base.ScanFile(f"{f.name} page {i + 1}", "image/jpeg", buf.getvalue()))
        return out or None
    except base.ScanError:
        raise
    except Exception:  # noqa: BLE001
        return None
    finally:
        pdf.close()


Zooms = list[tuple[str, base.ScanFile]]


def _zooms(page: base.ScanFile) -> Zooms:
    out = []
    for label, z in (("First page, its upper left part enlarged:", header_zoom(page)),
                     ("First page, its top right corner enlarged:", doc_date_zoom(page))):
        if z is not None:
            out.append((label, z))
    return out


def prepare(files: list[base.ScanFile]) -> tuple[list[base.ScanFile], list[str], bool, Zooms]:
    """→ (images or the PDF to send, labels, rendered-from-PDF, enlarged parts of the first page)."""
    return _prepare(files)[:4]  # type: ignore[return-value]


def _page_images(files: list[base.ScanFile]) -> tuple[list[base.ScanFile], bool]:
    """The pages as images: a PDF rendered (rendered = True), or the photos. Empty for a PDF that
    does not render: it then goes to the model as a document."""
    if files and files[0].media_type == "application/pdf":
        pages = render_pdf(files[0]) if TILE_IMAGES else None
        return (pages, True) if pages else ([], False)
    return [f for f in files if f.media_type.startswith("image/")], False


def _prepare(files: list[base.ScanFile]) -> tuple[list[base.ScanFile], list[str], bool, Zooms, list[base.ScanFile]]:
    """prepare, plus the whole pages as images (for the dates read; empty when none opens as one)."""
    pages, rendered = _page_images(files)
    if rendered:
        out, labels = tile_photos(pages, noun="Page")
        return out, labels, True, _zooms(pages[0]), pages
    if files and files[0].media_type == "application/pdf":
        return files, [], False, [], []
    out, labels = tile_photos(files)
    return out, labels, False, _zooms(files[0]) if files and labels else [], pages


def _with_zoom(files: list[base.ScanFile], labels: list[str], zooms: Zooms) -> tuple[list[base.ScanFile], list[str]]:
    """What the front is read from: the page strips, then the enlarged parts."""
    return [*files, *(z for _, z in zooms)], [*labels, *(label for label, _ in zooms)]


# ── the reading model ──────────────────────────────────────────────────────
# Paper 6869 (2026-12-17; the back photographed first, then the front sideways, 960 x 1280): read by
# anthropic_model (Haiku 4.5) the front was "not a permit"; with the front first, 1 of 30 tick boxes was
# right, and 16 of 30 with the front turned upright: it put Yes / Done nearly everywhere. Opus 5.5 read
# the upright front right in every box. So the JSL form is read by settings.ptw_scan_jsl_model, from
# photos sorted and turned upright (sort_pages) and enlarged (TILES_ENLARGED). An empty setting is
# the old read.
READ_TIMEOUT_S = 75.0  # the stronger model thinks first: ~10-30 s a side. The portal waits 110 s in all.
_SEES_2576 = ("claude-opus-5", "claude-sonnet-5", "claude-fable-5", "claude-mythos-5", "claude-opus-4-7",
              "claude-opus-4-8")


def reader() -> tuple[str | None, str | None]:
    """(model, effort) of the JSL reads; (None, None) = the old read on settings.anthropic_model."""
    from app.core.config import get_settings  # noqa: PLC0415

    s = get_settings()
    model = (s.ptw_scan_jsl_model or "").strip()
    return (model, (s.ptw_scan_jsl_effort or "medium").strip()) if model else (None, None)


def tile_size(model: str | None) -> TileSize:
    if model is None:
        return TILES
    return TILES_ENLARGED if model.startswith(_SEES_2576) else TILES_ENLARGED_1568


# ── sorting the photos ─────────────────────────────────────────────────────
# Read as sent, a sideways page goes whole and turned (no strips, no enlarged date line), and the date
# crops are cut from whichever photo came first. Asked where the top of each page is, the models were
# right 2-3 times in 4 (paper 6869 in four turns); shown each photo turned four ways and asked which copy
# reads upright, 4 in 4 (Opus 5.5 and Sonnet 5.5 at low effort, 2-4 s, ~4,000 tokens for two photos).
# The sides found also send each read only its own page, which halves what each read is sent.
SORT_EDGE = 640
SORT_TIMEOUT_S = 20.0
_TURNS = {"A": 0, "B": 90, "C": 180, "D": 270}  # copy -> degrees the photo is turned anticlockwise
SORT_SYSTEM = """You sort photos of a two-sided paper "Common Work Permit" form of Jindal Stainless before it is read.
The FRONT side starts with the heading "Jindal Stainless Limited, Hisar ... COMMON WORK PERMIT" and has Safety Checks,
PERSONS ON THE JOB and DECLARATION. The BACK side starts with "BACK SIDE: PRECAUTIONS CHECKLIST".
Each photo is shown four times, turned four ways, as copies A, B, C and D. For each photo say which side it is
("front", "back", or "other" for anything else) and which copy shows the page upright: its printed text reads
normally, left to right, with the heading at the top."""
SORT_SCHEMA = {
    "type": "object",
    "properties": {"photos": {"type": "array", "items": {
        "type": "object",
        "properties": {"photo": {"type": "integer"}, "side": {"type": "string", "enum": ["front", "back", "other"]},
                       "upright": {"type": "string", "enum": list(_TURNS)}},
        "required": ["photo", "side", "upright"], "additionalProperties": False}}},
    "required": ["photos"], "additionalProperties": False,
}


@dataclass
class Sorted:
    fronts: list[base.ScanFile]
    backs: list[base.ScanFile]
    others: list[base.ScanFile]
    turned: list[int]  # degrees each page was turned anticlockwise, in the order sent


def _open(page: base.ScanFile) -> Any:
    from PIL import Image, ImageOps  # noqa: PLC0415

    return ImageOps.exif_transpose(Image.open(io.BytesIO(page.data))).convert("RGB")


def _sort_content(pages: list[base.ScanFile]) -> list[dict[str, Any]] | None:
    """Each page as four small copies, turned 0 / 90 / 180 / 270 degrees anticlockwise. None when a
    page does not open as an image."""
    from PIL import Image  # noqa: PLC0415

    content: list[dict[str, Any]] = []
    for i, p in enumerate(pages, 1):
        try:
            im = _open(p)
        except Exception:  # noqa: BLE001
            return None
        sc = min(1.0, SORT_EDGE / max(im.size))
        im = im.resize((max(1, round(im.width * sc)), max(1, round(im.height * sc))), Image.LANCZOS)
        for letter, deg in _TURNS.items():
            buf = io.BytesIO()
            im.rotate(deg, expand=True).save(buf, "JPEG", quality=80)
            content += [{"type": "text", "text": f"Photo {i}, copy {letter}:"},
                        base.image_block(base.ScanFile(f"{p.name} ({letter})", "image/jpeg", buf.getvalue()))]
    content.append({"type": "text", "text": "Return the JSON object."})
    return content


def _turn(page: base.ScanFile, degrees: int) -> base.ScanFile:
    """The page turned upright (degrees anticlockwise)."""
    if not degrees:
        return page
    from PIL import Image  # noqa: PLC0415

    turn = {90: Image.Transpose.ROTATE_90, 180: Image.Transpose.ROTATE_180, 270: Image.Transpose.ROTATE_270}[degrees]
    buf = io.BytesIO()
    _open(page).transpose(turn).save(buf, "JPEG", quality=92)
    return base.ScanFile(f"{page.name} (turned upright)", "image/jpeg", buf.getvalue())


def _sorted(pages: list[base.ScanFile], reply: dict[str, Any]) -> Sorted:
    by_no = {p.get("photo"): p for p in (reply.get("photos") or []) if isinstance(p, dict)}
    out = Sorted([], [], [], [])
    for i, page in enumerate(pages, 1):
        r = by_no.get(i) or {}
        deg = _TURNS.get(r.get("upright"), 0)
        out.turned.append(deg)
        side = r.get("side")
        {"front": out.fronts, "back": out.backs}.get(side, out.others).append(_turn(page, deg))
    return out


async def sort_pages(pages: list[base.ScanFile], model: str) -> Sorted | None:
    """Which page is the front and which the back, each turned upright. None when it cannot be told
    (the pages are then read as sent). Never raises."""
    if not pages:
        return None
    try:
        content = await asyncio.to_thread(_sort_content, pages)
        if content is None:
            return None
        from app.services.ai.anthropic_client import _get_client  # noqa: PLC0415

        client = _get_client()
        if client is None:
            return None
        extra = ({"betas": ["server-side-fallback-2026-07-01"], "extra_body": {"fallbacks": "default"}}
                 if model.startswith(base._FALLBACK_MODELS) else {})
        started = time.monotonic()
        msg = await asyncio.to_thread(
            client.with_options(timeout=SORT_TIMEOUT_S, max_retries=0).beta.messages.create,
            model=model, max_tokens=base.THINKING_MAX_TOKENS, system=SORT_SYSTEM,
            messages=[{"role": "user", "content": content}],
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": SORT_SCHEMA}}, **extra)
        reply = base.parse_model_json(base._response_text(msg)) if msg.stop_reason not in ("refusal", "max_tokens") else None
        usage = getattr(msg, "usage", None)
        if not isinstance(reply, dict):
            log.warning("jsl sort pages: no answer (stop=%s)", msg.stop_reason)
            return None
        out = await asyncio.to_thread(_sorted, pages, reply)
        log.info("jsl sort pages: model=%s pages=%d fronts=%d backs=%d others=%d turned=%s latency_ms=%d "
                 "tokens_in=%s tokens_out=%s", getattr(msg, "model", model), len(pages), len(out.fronts),
                 len(out.backs), len(out.others), out.turned, int((time.monotonic() - started) * 1000),
                 getattr(usage, "input_tokens", None), getattr(usage, "output_tokens", None))
        return out
    except Exception as e:  # noqa: BLE001  (the pages are read as sent)
        log.warning("jsl sort pages failed: %s: %s", type(e).__name__, str(e)[:300])
        return None


@dataclass
class Plan:
    """What each read is sent."""
    front: tuple[list[base.ScanFile], list[str]]
    back: tuple[list[base.ScanFile], list[str]] | None  # None: the photos have no back side, it is not read
    dates: list[base.ScanFile]                          # whole pages for the dates read, front first
    rendered: bool
    model: str | None = None
    effort: str | None = None
    timeout_s: float = CALL_TIMEOUT_S


async def plan(files: list[base.ScanFile]) -> Plan:
    model, effort = reader()
    if model is None:  # the old read: the photos as sent, every page to both reads
        out, labels, rendered, zoom, pages = await asyncio.to_thread(_prepare, files)
        return Plan(_with_zoom(out, labels, zoom), (out, labels), pages, rendered)
    pages, rendered = await asyncio.to_thread(_page_images, files)
    if not pages:  # a PDF that does not render: the document goes as it is
        return Plan((files, []), (files, []), [], False, model, effort, READ_TIMEOUT_S)
    srt = await sort_pages(pages, model)
    noun = "Page" if rendered else "Photo"
    size = tile_size(model)
    if srt is None:
        fronts = backs = everything = pages
        front_noun = back_noun = noun
    else:
        everything = [*srt.fronts, *srt.others, *srt.backs]
        fronts = srt.fronts or everything
        # No back among them: the others may be it; only front pages: there is none to read.
        backs = srt.backs or (srt.others if srt.fronts else everything)
        front_noun = f"Front side {noun.lower()}" if srt.fronts else noun
        back_noun = f"Back side {noun.lower()}" if srt.backs else noun

    def tiles(group: list[base.ScanFile], label: str) -> tuple[list[base.ScanFile], list[str]]:
        return tile_photos(group, noun=label, size=size)

    front_files, front_labels = await asyncio.to_thread(tiles, fronts, front_noun)
    zoom = await asyncio.to_thread(_zooms, fronts[0])
    back = await asyncio.to_thread(tiles, backs, back_noun) if backs else None
    return Plan(_with_zoom(front_files, front_labels, zoom), back, everything, rendered, model, effort, READ_TIMEOUT_S)


def _read(p: Plan, part: tuple[list[base.ScanFile], list[str]], *, today: str, plant_name: str | None, system: str,
          max_tokens: int, label: str):  # noqa: ANN202
    files, labels = part
    return base.extract(files, today=today, plant_name=plant_name, system=system, max_tokens=max_tokens, label=label,
                        labels=labels, timeout_s=p.timeout_s, attempts=CALL_ATTEMPTS, model=p.model, effort=p.effort)


async def read_front(files: list[base.ScanFile], *, today: str, plant_name: str | None) -> tuple[dict, str]:
    """The front only (declaration and closure): enough to close a paper permit from the
    closed paper, at half the cost of reading both sides. The dates read runs beside it."""
    p = await plan(files)
    front_task = _read(p, p.front, today=today, plant_name=plant_name, system=FRONT_SYSTEM,
                       max_tokens=MAX_TOKENS_FRONT, label="jsl closure scan")
    (raw, method), dates = await asyncio.gather(front_task, jsl_dates.read_dates(p.dates, today=today))
    jsl_dates.merge(raw, dates)
    return raw, ("pdf_pages" if p.rendered else method)


async def _no_back() -> tuple[dict, str]:
    return {"isBackSide": False}, "none"


async def read_permit(files: list[base.ScanFile], *, today: str, plant_name: str | None) -> tuple[dict, dict, str]:
    """The front, the back and the dates (jsl_dates) read in parallel. The front is required; a failed
    back read degrades to 'back side not read', a failed dates read to the front's own dates."""
    p = await plan(files)
    front_task = _read(p, p.front, today=today, plant_name=plant_name, system=FRONT_SYSTEM,
                       max_tokens=MAX_TOKENS_FRONT, label="jsl scan front")
    back_task = (_read(p, p.back, today=today, plant_name=plant_name, system=BACK_SYSTEM, max_tokens=MAX_TOKENS_BACK,
                       label="jsl scan back") if p.back else _no_back())
    front_res, back_res, dates = await asyncio.gather(front_task, back_task, jsl_dates.read_dates(p.dates, today=today),
                                                      return_exceptions=True)
    if isinstance(front_res, BaseException):
        raise front_res
    back_raw = back_res[0] if not isinstance(back_res, BaseException) else {}
    jsl_dates.merge(front_res[0], None if isinstance(dates, BaseException) else dates)
    return front_res[0], back_raw, ("pdf_pages" if p.rendered else front_res[1])
