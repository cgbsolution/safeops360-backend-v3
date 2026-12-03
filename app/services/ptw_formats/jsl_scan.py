"""Read a filled-in JSL Common Work Permit (front + back) into a full JSL record.

Two model calls run in parallel on the same photos / PDF: one transcribes the
FRONT (header, work types, description, 13 checks, LOTO, gas log, persons,
declaration, closure, handover), the other the BACK (Done / NA ticks for
blocks A–I, remarks, "checklist verified by"). Splitting keeps each answer
short enough to come back inside the browser proxy's ~26 s window.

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
import re
from datetime import datetime
from typing import Any

from app.services import ptw_scan as base
from app.services.ptw_formats import jsl_cwp

LOW = base.LOW_CONFIDENCE
MAX_TOKENS_FRONT = 2600
MAX_TOKENS_BACK = 1400

_WT = ", ".join(w["code"] for w in jsl_cwp.WORK_TYPES)
_CHECKS = "\n".join(f"  {c['code']}: {c['text']}" for c in jsl_cwp.SAFETY_CHECKS)
_CLOSURE = ", ".join(f"{c['code']} ({c['text']})" for c in jsl_cwp.CLOSURE_ITEMS)
_BACK_ITEMS = "\n".join(
    f"  ({b['code']}) {b['title']}: " + " | ".join(f"{i['code']}={i['text']}" for i in b["items"])
    for b in jsl_cwp.BLOCKS
)

FRONT_SYSTEM = f"""You transcribe the FRONT side of a paper "Common Work Permit" of Jindal Stainless Limited, Hisar
(plant HRD & CRD, as per IS 17893:2023) into JSON. You may also be shown the back side; ignore it here.
Read printed text, ticks (☑ ✓ ✗ filled boxes) and handwriting.

Respond with ONLY one JSON object, no prose:
{{
  "isPermit": true,
  "serialNo": {{"v": "<PTW Serial No. as written or null>", "c": 0.0}},
  "unit": {{"v": "HRD|CRD|null", "c": 0.0}},
  "workTypes": {{"v": ["<codes ticked>"], "c": 0.0}},
  "otherWorkType": {{"v": "<text after Other: or null>", "c": 0.0}},
  "dateFrom": {{"v": "DD/MM/YYYY or null", "c": 0.0}}, "dateTo": {{"v": "DD/MM/YYYY or null", "c": 0.0}},
  "timeFrom": {{"v": "HH:MM 24h or null", "c": 0.0}}, "timeTo": {{"v": "HH:MM 24h or null", "c": 0.0}},
  "shift": {{"v": "A|B|C|null", "c": 0.0}},
  "location": {{"v": "...", "c": 0.0}},
  "workDescription": {{"v": "...", "c": 0.0}},
  "checks": {{"S1": {{"a": "Y|N|NA|null", "d": "<write-in on the line or null>", "c": 0.0}}, ...one per S1..S13}},
  "loto": {{"sheetAttached": "YES|NO|null", "rows": [{{"control": "...", "lockNo": "...", "tagged": "Y|N|null", "remarks": "...", "c": 0.0}}],
           "confirm": {{"signed": false, "name": "<or null>", "at": "DD/MM/YYYY HH:MM or null"}}}},
  "gas": [{{"time": "HH:MM", "o2": <number or null>, "lel": <number or null>, "toxicGas": "<CO|H2S|...|null>", "toxicPpm": <number or null>, "tester": "<name or null>", "c": 0.0}}],
  "persons": [{{"name": "...", "htFit": true, "c": 0.0}}],
  "declaration": {{"receiver": {{"name": "...", "signed": false, "at": "DD/MM/YYYY HH:MM or null"}}, "issuer": {{...}}, "areaIncharge": {{...}}}},
  "closure": {{"items": {{"<code>": true}}, "receiver": {{...}}, "issuer": {{...}}, "areaIncharge": {{...}}}},
  "handover": [{{"date": "DD/MM/YYYY", "timeFrom": "HH:MM", "timeTo": "HH:MM", "receiverName": "...", "issuerName": "..."}}],
  "unreadable": ["<key>", ...],
  "notes": "<one short sentence or null>"
}}

Codes:
- workTypes: any of {_WT}. "Cold / General Work" = COLD_WORK, "EOT Crane Gantry" = EOT_CRANE_GANTRY,
  "Lifting / Rigging" = LIFTING_RIGGING, "Electrical Shutdown" = ELECTRICAL_SHUTDOWN, "Confined Space Entry" = CONFINED_SPACE.
- checks, in order:
{_CHECKS}
  "a" is the ticked column (Yes = Y, No = N, NA = NA). "d" is the handwriting on the line (HIRA/JSA Doc. No. for S1,
  the PPE list for S7, the specification for S11).
- closure.items: the ticked boxes among {_CLOSURE}; ticked = true, blank = false.
- signed: true only when a signature (handwritten mark) is in that person's Signature box. name = the name written.
- persons htFit: the "Ht fit" box is ticked.
- Dates on this form are day-first. Times as written, converted to 24 h.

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
- Transcribe only; never infer. blockConfidence: how sure you are of the ticks in that block (0..1).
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


def _date(s: Any) -> str | None:
    """'05/12/2026' / '5-12-26' → '2026-12-05'."""
    s = base._clean_str(s, 20)
    if not s:
        return None
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y", "%d-%m-%y", "%Y-%m-%d"):
        try:
            d = datetime.strptime(s, fmt)
        except ValueError:
            continue
        return d.strftime("%Y-%m-%d") if 2000 <= d.year <= 2100 else None
    return None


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
    s = base._clean_str(s, 40)
    if not s:
        return None
    parts = s.replace(",", " ").split()
    d = _date(parts[0]) if parts else None
    t = _time(parts[1]) if len(parts) > 1 else None
    return _dt_local(d, t) if d and t else (f"{d}T00:00" if d else None)


def _person(d: Any) -> dict[str, Any]:
    d = d if isinstance(d, dict) else {}
    return {"name": base._clean_str(d.get("name"), 120), "signed": bool(d.get("signed")), "at": _signed_dt(d.get("at"))}


def normalise_front(data: dict[str, Any]) -> dict[str, Any]:
    if data.get("isPermit") is False:
        return {"isPermit": False}
    out: dict[str, Any] = {"isPermit": True, "conf": {}, "unreadable": [], "notes": base._clean_str(data.get("notes"), 300)}
    conf = out["conf"]

    def take(key: str, clean=lambda v: base._clean_str(v, 2000)):
        v, c = _fv(data.get(key))
        v = clean(v)
        conf[key] = c if v is not None else 0.0
        return v

    out["serialNo"] = take("serialNo", lambda v: base._clean_str(v, 60))
    out["unit"] = take("unit", lambda v: (base._clean_str(v, 4) or "").upper() or None)
    wt_raw, conf["workTypes"] = _fv(data.get("workTypes"))
    out["workTypes"] = jsl_cwp.clean_work_types(wt_raw)
    out["otherWorkType"] = take("otherWorkType", lambda v: base._clean_str(v, 120))
    df, dt = take("dateFrom", _date), take("dateTo", _date)
    tf, tt = take("timeFrom", _time), take("timeTo", _time)
    if df and not dt:
        dt = df  # one date written for a same-day permit
    if df and dt and tf and tt and dt == df and tt <= tf:
        warn = "The 'To' time is earlier than 'From' on the same date; check whether the permit runs past midnight."
        out.setdefault("warnings", []).append(warn)
    out["validFrom"], out["validTo"] = _dt_local(df, tf), _dt_local(dt, tt)
    conf["validFrom"] = min(conf.get("dateFrom", 0), conf.get("timeFrom", 0))
    conf["validTo"] = min(conf.get("dateTo", 0) or conf.get("dateFrom", 0), conf.get("timeTo", 0))
    out["shift"] = take("shift", lambda v: (base._clean_str(v, 2) or "").upper() or None)
    out["location"] = take("location", lambda v: base._clean_str(v, 300))
    out["workDescription"] = take("workDescription", lambda v: base._clean_str(v, 2000))

    checks, cconf = {}, {}
    raw_checks = data.get("checks") if isinstance(data.get("checks"), dict) else {}
    for c in jsl_cwp.SAFETY_CHECKS:
        x = raw_checks.get(c["code"]) if isinstance(raw_checks.get(c["code"]), dict) else {}
        a = _tok(x.get("a"))
        ans = {"Y": "YES", "YES": "YES", "N": "NO", "NO": "NO", "NA": "NA", "N/A": "NA"}.get(a)
        checks[c["code"]] = {"answer": ans, "detail": base._clean_str(x.get("d"), 300)}
        cconf[c["code"]] = base._conf(x.get("c"), 0.5) if ans else 0.0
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
                   "rows": [r for r in rows if r["control"] or r["lockNo"]]}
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
    out["gas"] = [g for g in gas if g["o2"] is not None or g["lel"] is not None or g["toxicPpm"] is not None]

    persons = []
    for p in (data.get("persons") or [])[: jsl_cwp.MAX_PERSONS]:
        if isinstance(p, dict) and base._clean_str(p.get("name"), 120):
            persons.append({"name": base._clean_str(p.get("name"), 120), "htFit": bool(p.get("htFit")),
                            "c": base._conf(p.get("c"), 0.5)})
    out["persons"] = persons

    decl = data.get("declaration") if isinstance(data.get("declaration"), dict) else {}
    out["declaration"] = {k: _person(decl.get(k)) for k in ("receiver", "issuer", "areaIncharge")}
    clo = data.get("closure") if isinstance(data.get("closure"), dict) else {}
    items = clo.get("items") if isinstance(clo.get("items"), dict) else {}
    out["closureItems"] = {c: bool(items.get(c)) for c in jsl_cwp.CLOSURE_ITEM_CODES}
    out["closure"] = {k: _person(clo.get(k)) for k in ("receiver", "issuer", "areaIncharge")}
    hand = []
    for h in (data.get("handover") or [])[: jsl_cwp.MAX_HANDOVER_ROWS]:
        if isinstance(h, dict) and any(h.get(k) for k in ("date", "timeFrom", "timeTo")):
            hand.append({"date": base._clean_str(h.get("date"), 20), "timeFrom": _time(h.get("timeFrom")),
                         "timeTo": _time(h.get("timeTo")), "receiverName": base._clean_str(h.get("receiverName"), 120),
                         "issuerName": base._clean_str(h.get("issuerName"), 120)})
    out["handover"] = hand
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
        "serialNo": base._clean_str(data.get("serialNo"), 60),
        "otherPrecautions": base._clean_str(data.get("otherPrecautions"), 2000),
        "allBlocksCompleted": bool(data.get("allBlocksCompleted")),
        "verified": {k: _person(ver.get(k)) for k in ("receiver", "issuer", "areaIncharge", "gasTester")},
        "unreadable": [str(k)[:12] for k in (data.get("unreadable") or []) if isinstance(k, str)][:80],
    }


def _status(conf: float, unreadable: bool, has_value: bool) -> str:
    if unreadable:
        return "unreadable"
    if not has_value:
        return "blank"
    return "low" if conf < LOW else "ok"


def build_review(front: dict[str, Any], back: dict[str, Any], m: base.Masters) -> dict[str, Any]:
    """Front + back + masters → what the review screen edits and import_paper takes."""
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
    fields["workTypes"] = field("workTypes", front.get("workTypes"))

    # Area: best match of the written location against the plant's areas.
    area_id = None
    if front.get("location"):
        mt = base.match_name(front["location"], m.areas, threshold=0.8)
        area_id = mt.id
        fields["area"] = {"value": mt.id, "text": front["location"], "confidence": round(mt.score, 2),
                          "status": "ok" if mt.id else "unresolved",
                          "note": f"Matched to {mt.name}" if mt.id else "Pick the area on the form.",
                          "candidates": mt.candidates}
    else:
        fields["area"] = {"value": None, "text": None, "confidence": 0, "status": "blank", "note": None}

    # People: the three signatories as user accounts.
    people: dict[str, Any] = {}
    for key, src in (("receiver", "receiver"), ("issuer", "issuer"), ("areaIncharge", "areaIncharge")):
        name = (front["declaration"].get(src) or {}).get("name") or (front["closure"].get(src) or {}).get("name") \
            or ((back.get("verified") or {}).get(src) or {}).get("name")
        mt = base.match_name(name, m.users) if name else base.Match(None, None, 0.0, reason="blank")
        people[key] = {"text": name, "userId": mt.id, "name": mt.name, "score": round(mt.score, 2),
                       "status": "ok" if mt.id else ("blank" if not name else "unresolved"),
                       "reason": mt.reason, "candidates": mt.candidates}

    # Persons on the job → users where a name matches.
    persons = []
    for p in front.get("persons") or []:
        mt = base.match_name(p["name"], m.users)
        persons.append({"name": p["name"], "userId": mt.id, "matchedName": mt.name, "htFit": p["htFit"],
                        "confidence": round(p["c"], 2)})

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

    loto_rows = [{"controlType": r["controlType"], "control": r["control"], "lockNo": r["lockNo"],
                  "tagged": {"Y": "Y", "YES": "Y", "N": "N", "NO": "N"}.get((r["tagged"] or "").upper()),
                  "remarks": r["remarks"], "confidence": round(r["c"], 2)} for r in front["loto"]["rows"]]

    record = {
        "workTypes": front.get("workTypes") or [],
        "otherWorkType": front.get("otherWorkType"),
        "unit": (front.get("unit") or "") if (front.get("unit") or "") in jsl_cwp.UNITS else None,
        "shift": (front.get("shift") or "") if (front.get("shift") or "") in jsl_cwp.SHIFTS else None,
        "safetyChecks": front["safetyChecks"],
        "loto": {"sheetAttached": front["loto"]["sheetAttached"] if front["loto"]["sheetAttached"] in ("YES", "NO") else None,
                 "rows": loto_rows},
        "gasLog": gas,
        "persons": [{"name": p["name"], "userId": p["userId"], "htFit": p["htFit"]} for p in persons],
        "backSide": back.get("backSide") or {},
        "otherPrecautions": back.get("otherPrecautions"),
    }

    signatures = {
        "receiver": {**front["declaration"]["receiver"], "writtenName": front["declaration"]["receiver"]["name"]},
        "issuer": {**front["declaration"]["issuer"], "writtenName": front["declaration"]["issuer"]["name"]},
        "areaIncharge": {**front["declaration"]["areaIncharge"], "writtenName": front["declaration"]["areaIncharge"]["name"]},
        "closureReceiver": {**front["closure"]["receiver"], "writtenName": front["closure"]["receiver"]["name"]},
        "closureIssuer": {**front["closure"]["issuer"], "writtenName": front["closure"]["issuer"]["name"]},
        "closureAreaIncharge": {**front["closure"]["areaIncharge"], "writtenName": front["closure"]["areaIncharge"]["name"]},
        "lotoConfirm": front["lotoConfirm"],
        "checklistGasTester": {**((back.get("verified") or {}).get("gasTester") or {}),
                               "writtenName": ((back.get("verified") or {}).get("gasTester") or {}).get("name")},
    }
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
    if any(p["status"] != "ok" for p in people.values()):
        warnings.append("Pick the Receiver, Issuer and Area In-charge as users before creating the permit.")

    closure_items = {k: ("DONE" if v else None) for k, v in front["closureItems"].items()}
    flagged = sum(1 for f in fields.values() if f["status"] in ("low", "unreadable", "unresolved"))
    flagged += sum(1 for c, v in front["conf"].get("checks", {}).items() if record["safetyChecks"][c]["answer"] and v < LOW)
    flagged += sum(1 for v in (back.get("blockConf") or {}).values() if v < LOW)
    return {
        "record": record,
        "validFrom": front.get("validFrom"), "validTo": front.get("validTo"),
        "location": front.get("location"), "workDescription": front.get("workDescription"),
        "areaId": area_id, "paperSerialNo": serial,
        "fields": fields,
        "checkConfidence": {k: round(v, 2) for k, v in front["conf"].get("checks", {}).items()},
        "blockConfidence": {k: round(v, 2) for k, v in (back.get("blockConf") or {}).items()},
        "backUnreadable": back.get("unreadable") or [],
        "people": people,
        "persons": persons,
        "signatures": signatures,
        "closure": {"items": closure_items},
        "handover": front.get("handover") or [],
        "stage": jsl_cwp.paper_stage(signatures)[0],
        "stageLabel": jsl_cwp.STAGE_LABEL[jsl_cwp.paper_stage(signatures)[0]],
        "unreadable": sorted(unread),
        "flagged": flagged,
        "warnings": warnings,
        "notes": front.get("notes"),
    }


async def read_permit(files: list[base.ScanFile], *, today: str, plant_name: str | None) -> tuple[dict, dict, str]:
    """Both calls in parallel. The front is required; a failed back read
    degrades to 'back side not read' rather than failing the scan."""
    front_task = base.extract(files, today=today, plant_name=plant_name, system=FRONT_SYSTEM,
                              max_tokens=MAX_TOKENS_FRONT, label="jsl scan front")
    back_task = base.extract(files, today=today, plant_name=plant_name, system=BACK_SYSTEM,
                             max_tokens=MAX_TOKENS_BACK, label="jsl scan back")
    front_res, back_res = await asyncio.gather(front_task, back_task, return_exceptions=True)
    if isinstance(front_res, BaseException):
        raise front_res
    back_raw = back_res[0] if not isinstance(back_res, BaseException) else {}
    return front_res[0], back_raw, front_res[1]
