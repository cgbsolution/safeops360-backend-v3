"""How much of a scanned paper permit was entered by hand (client, 2026-12-12).

When a paper permit is digitised, the form starts as the scan read it and the person corrects
it. `compare()` sets what was read beside what was submitted, field by field:

  filled     the scan left it blank, the person entered it
  corrected  the scan read something else
  removed    the scan read something that is not on the paper

and gives the share of the permit's fields entered by hand ("12 % by hand"). It is kept on the
record (PermitFormRecord.scanMeta["manual"]); `summarise()` turns the stored results of a plant
into the OCR Accuracy tab. Pure: no database, no AI.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from app.services.ptw_formats import jsl_cwp

IST = timezone(timedelta(minutes=330))
MAX_FIELDS_KEPT = 200
MAX_VALUE = 160

SCAN, TYPED = "scan", "typed"   # read by the scan / no scan read, typed in from the paper

_SIGNATURES: tuple[tuple[str, str], ...] = (
    ("receiver", "Declaration: Permit Receiver"), ("issuer", "Declaration: Permit Issuer"),
    ("areaIncharge", "Declaration: Area In-charge"), ("closureReceiver", "Closure: Permit Receiver"),
    ("closureIssuer", "Closure: Permit Issuer"), ("closureAreaIncharge", "Closure: Area In-charge"),
    ("lotoConfirm", "LOTO confirmation"), ("checklistReceiver", "Checklist: Permit Receiver"),
    ("checklistIssuer", "Checklist: Permit Issuer"), ("checklistAreaIncharge", "Checklist: Area In-charge"),
    ("checklistGasTester", "Checklist: Gas Tester"),
)
# Row tables on the paper: (section, row word, the cells written by hand). A toxic gas's TLV and
# a gas row's phase are filled by the form, so they are not counted.
_LOTO = ("LOTO / isolation", "Isolation", (("controlType", "type"), ("control", "energy source"), ("lockNo", "lock no."),
                                           ("tagged", "tagged"), ("remarks", "remarks")))
_GAS = ("Gas test", "Gas test", (("at", "time"), ("o2", "O2"), ("lel", "LEL"), ("toxicGas", "toxic gas"),
                                 ("toxicPpm", "toxic ppm"), ("testerName", "tester")))
_PERSONS = ("Persons on the job", "Person", (("name", "name"), ("signed", "signed"), ("htFit", "fitness tick")))
_HANDOVER = ("Handover / extension", "Handover row", (
    ("date", "date"), ("timeFrom", "from"), ("timeTo", "to"), ("receiverName", "receiver"), ("receiverSigned", "receiver signed"),
    ("issuerName", "issuer"), ("issuerSigned", "issuer signed")))


def _text(v: Any) -> str | None:
    """The value as compared and shown; None for anything left blank (an unticked box is blank)."""
    if v is None or v is False or isinstance(v, (dict, list)):
        return None
    if v is True:
        return "Ticked"
    if isinstance(v, (int, float)):
        return f"{float(v):g}"
    return " ".join(str(v).split())[:MAX_VALUE] or None


def _same(a: str, b: str) -> bool:
    return a.casefold() == b.casefold()


def _dict(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _rows(v: Any) -> list[dict[str, Any]]:
    return [r for r in v if isinstance(r, dict)][:60] if isinstance(v, list) else []


def _single_fields(src: dict[str, Any], area_names: dict[str, str]) -> dict[str, tuple[str, str, str]]:
    """Every filled field that is not in a row table: key -> (section, label, value)."""
    out: dict[str, tuple[str, str, str]] = {}
    rec = _dict(src.get("record"))

    def put(key: str, section: str, label: str, v: Any) -> None:
        t = _text(v)
        if t is not None:
            out[key] = (section, label, t)

    def when(v: Any) -> str | None:
        t = _text(v)
        return t[:16].replace("T", " ") if t else None

    put("serialNo", "Header", "PTW serial no.", src.get("paperSerialNo"))
    put("docDate", "Header", "Date at the top of the paper", rec.get("docDate"))
    put("unit", "Header", "Unit", rec.get("unit"))
    put("shift", "Header", "Shift", rec.get("shift"))
    for w in rec.get("workTypes") or []:
        wt = next((t for t in jsl_cwp.WORK_TYPES if t["code"] == w), None)
        put(f"workType.{w}", "Type of work", wt["label"] if wt else str(w), True)
    put("otherWorkType", "Type of work", "Other type of work", rec.get("otherWorkType"))
    area = src.get("areaId")
    put("area", "Work description", "Area", area_names.get(str(area), "Picked") if area else None)
    put("location", "Work description", "Location", src.get("location"))
    put("workDescription", "Work description", "Description of work", src.get("workDescription"))
    put("validFrom", "Work description", "From date and time", when(src.get("validFrom")))
    put("validTo", "Work description", "To date and time", when(src.get("validTo")))
    put("department", "Work description", "Department", rec.get("department"))
    put("contractor", "Work description", "Contractor / agency", rec.get("contractorAgency"))
    for code, a in _dict(rec.get("safetyChecks")).items():
        sc = jsl_cwp.SAFETY_CHECK_BY_CODE.get(code)
        label = f"Check {sc['no']}" if sc else str(code)
        put(f"check.{code}", "Safety checks", f"{label}: Yes / No / NA", _dict(a).get("answer"))
        put(f"check.{code}.detail", "Safety checks", f"{label}: written detail", _dict(a).get("detail"))
    put("loto.sheet", "LOTO / isolation", "LOTO sheet attached", _dict(rec.get("loto")).get("sheetAttached"))
    for block, items in _dict(rec.get("backSide")).items():
        for code, a in _dict(items).items():
            put(f"back.{block}.{code}", "Back side checklist", f"Block {block}, line {str(code).removeprefix(str(block))}",
                _dict(a).get("answer"))
            put(f"back.{block}.{code}.remark", "Back side checklist",
                f"Block {block}, line {str(code).removeprefix(str(block))} remark", _dict(a).get("remark"))
    put("otherPrecautions", "Back side checklist", "Other precautions", rec.get("otherPrecautions"))
    put("allBlocks", "Back side checklist", "All applicable blocks completed", rec.get("allBlocksCompleted"))
    sigs = _dict(src.get("signatures"))
    for key, label in _SIGNATURES:
        s = _dict(sigs.get(key))
        put(f"sig.{key}.signed", "Names and signatures", f"{label}: signed", s.get("signed"))
        put(f"sig.{key}.name", "Names and signatures", f"{label}: name", s.get("writtenName"))
        put(f"sig.{key}.department", "Names and signatures", f"{label}: department", s.get("department"))
        put(f"sig.{key}.at", "Names and signatures", f"{label}: date and time", when(s.get("at")))
    for code, v in _dict(_dict(src.get("closure")).get("items")).items():
        item = next((c for c in jsl_cwp.CLOSURE_ITEMS if c["code"] == code), None)
        put(f"closure.{code}", "Permit closure", item["text"] if item else str(code), v)
    return out


def _pair_rows(read: list[dict[str, Any]], final: list[dict[str, Any]], cells: tuple[tuple[str, str], ...],
               ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Each submitted row with the row it was read as, so that removing or adding one row does
    not make every row after it look corrected. A row with no partner is paired with {}."""
    def score(a: dict[str, Any], b: dict[str, Any]) -> int:
        n = 0
        for key, _ in cells:
            x, y = _text(a.get(key)), _text(b.get(key))
            # A tick alone does not identify a row; what is written in it does.
            if x and y and _same(x, y) and not isinstance(a.get(key), bool):
                n += 1
        return n

    ranked = sorted(((score(r, f), -abs(i - j), i, j) for i, r in enumerate(read) for j, f in enumerate(final)), reverse=True)
    of_final: dict[int, int] = {}
    used: set[int] = set()
    for s, _near, i, j in ranked:
        if s > 0 and i not in used and j not in of_final:
            of_final[j] = i
            used.add(i)
    spare = [i for i in range(len(read)) if i not in used]
    for j in range(len(final)):       # misread beyond recognition: pair what is left, in order
        if j not in of_final and spare:
            of_final[j] = spare.pop(0)
    pairs = [(read[of_final[j]] if j in of_final else {}, f) for j, f in enumerate(final)]
    return pairs + [(read[i], {}) for i in spare]


def compare(as_read: dict[str, Any] | None, submitted: dict[str, Any], *,
            area_names: dict[str, str] | None = None) -> dict[str, Any]:
    """What was entered by hand. `as_read` is the form as the scan filled it (same shape as
    `submitted`, the import body); None when nothing was scanned, so everything was typed."""
    names = area_names or {}
    before = _dict(as_read)
    was, now = _single_fields(before, names), _single_fields(submitted, names)
    fields: list[dict[str, Any]] = []
    total = 0

    def judge(section: str, label: str, read: str | None, entered: str | None) -> None:
        nonlocal total
        if read is None and entered is None:
            return
        total += 1
        if read is not None and entered is not None and _same(read, entered):
            return
        kind = "filled" if read is None else "removed" if entered is None else "corrected"
        fields.append({"section": section, "label": label, "kind": kind, "read": read, "entered": entered})

    for key in [*now, *(k for k in was if k not in now)]:
        section, label, _v = now.get(key) or was[key]
        judge(section, label, was[key][2] if key in was else None, now[key][2] if key in now else None)
    rec_was, rec_now = _dict(before.get("record")), _dict(submitted.get("record"))
    for (section, word, cells), old, new in (
        (_LOTO, _dict(rec_was.get("loto")).get("rows"), _dict(rec_now.get("loto")).get("rows")),
        (_GAS, rec_was.get("gasLog"), rec_now.get("gasLog")),
        (_PERSONS, rec_was.get("persons"), rec_now.get("persons")),
        (_HANDOVER, before.get("handover"), submitted.get("handover")),
    ):
        for n, (r, f) in enumerate(_pair_rows(_rows(old), _rows(new), cells), start=1):
            for key, label in cells:
                clip = (lambda v: v[:16].replace("T", " ") if v else v) if key == "at" else (lambda v: v)
                judge(section, f"{word} {n}: {label}", clip(_text(r.get(key))), clip(_text(f.get(key))))
    counts = {k: sum(1 for f in fields if f["kind"] == k) for k in ("filled", "corrected", "removed")}
    by_hand = len(fields)
    return {"mode": SCAN if as_read is not None else TYPED, "total": total, "byHand": by_hand, **counts,
            "pct": round(100 * by_hand / total, 1) if total else 0.0, "fields": fields[:MAX_FIELDS_KEPT]}


def stored(scan_meta: Any) -> dict[str, Any] | None:
    """The result kept on a record, or None for a permit digitised before this was tracked."""
    m = _dict(_dict(scan_meta).get("manual"))
    return m if m.get("mode") in (SCAN, TYPED) and isinstance(m.get("total"), int) else None


def _field_group(label: str) -> str:
    """'Person 3: name' -> 'Person: name', so the same box counts together across rows."""
    head, sep, tail = label.partition(": ")
    word, _, no = head.rpartition(" ")
    return f"{word}: {tail}" if sep and no.isdigit() and word in ("Isolation", "Gas test", "Person", "Handover row") else label


def summarise(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The OCR Accuracy tab from stored permits. Each row: id, number, paperSerialNo, status,
    createdAt (aware), digitisedBy, manual (stored()). The rates are over scanned permits only:
    one typed in with no scan says nothing about the reading, so it is counted apart."""
    scans = [r for r in rows if r["manual"] and r["manual"]["mode"] == SCAN]
    total = sum(r["manual"]["total"] for r in scans)
    by_hand = sum(r["manual"]["byHand"] for r in scans)

    weeks: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in scans:
        day = r["createdAt"].astimezone(IST).date()
        weeks[(day - timedelta(days=day.weekday())).isoformat()].append(r["manual"])
    trend = []
    for wk in sorted(weeks):
        t, h = sum(m["total"] for m in weeks[wk]), sum(m["byHand"] for m in weeks[wk])
        trend.append({"week": wk, "permits": len(weeks[wk]), "pct": round(100 * h / t, 1) if t else 0.0})

    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for r in scans:
        for f in r["manual"].get("fields") or []:
            key = (f["section"], _field_group(f["label"]))
            g = groups.setdefault(key, {"section": key[0], "label": key[1], "count": 0, "filled": 0, "corrected": 0,
                                        "removed": 0, "permits": set()})
            g["count"] += 1
            g[f["kind"]] += 1
            g["permits"].add(r["id"])
    top = sorted(groups.values(), key=lambda g: (-g["count"], g["section"], g["label"]))[:12]

    permits = []
    for r in sorted(rows, key=lambda r: r["createdAt"], reverse=True):
        m = r["manual"]
        permits.append({
            **{k: r.get(k) for k in ("id", "number", "paperSerialNo", "status", "digitisedBy")},
            "createdAt": r["createdAt"].isoformat(), "mode": m["mode"] if m else None,
            **({k: m[k] for k in ("total", "byHand", "filled", "corrected", "removed", "pct")} if m else
               {"total": None, "byHand": None, "filled": None, "corrected": None, "removed": None, "pct": None}),
            "fields": (m or {}).get("fields") or [],
        })
    return {
        "summary": {
            "permits": len(rows), "scanned": len(scans),
            "typed": sum(1 for r in rows if r["manual"] and r["manual"]["mode"] == TYPED),
            "notTracked": sum(1 for r in rows if not r["manual"]),
            "fields": total, "byHand": by_hand,
            "filled": sum(r["manual"]["filled"] for r in scans),
            "corrected": sum(r["manual"]["corrected"] for r in scans),
            "removed": sum(r["manual"]["removed"] for r in scans),
            "pct": round(100 * by_hand / total, 1) if total else None,
            "untouched": sum(1 for r in scans if r["manual"]["byHand"] == 0),
        },
        "trend": trend,
        "topFields": [{**g, "permits": len(g["permits"])} for g in top],
        "permits": permits,
        "generatedAt": datetime.now(timezone.utc).isoformat(),
    }
