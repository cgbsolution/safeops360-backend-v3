"""The dates and times on a JSL paper permit: what a written time means, and a second, focused
read of them (2026-12-17).

Checked against every paper permit digitised on Azure JSL (32 permits, 26 handwritten), the main
read had the validity of 23 handwritten papers wrong. The mistakes, most frequent first:
  * a time on the 12-hour clock with no AM / PM ("09 to 06", "10:30 to 2:00" with shift A ticked)
    was taken as morning, and a To earlier than From then became the next morning (night shift);
  * "3 Pm" and "1 Pm" lost their PM, or the model made a time up: "(max. 8 hrs)" is printed on the
    line, and it wrote From + 8 h instead of what was written;
  * a digit of the day misread (14 -> 04, 17 -> 01, 12 -> 08) or a year made up (2024, 2025).
So the dates and times are read again on their own, enlarged, by a stronger model that copies them
exactly as written and converts nothing (read_dates). This module then decides what a written time
means, from the dates, the ticked shift and the signature times (settle_window): "17/12/26 to
17/12/26, 09 to 06 hrs" is 09:00 to 18:00 on 17 December, never 06:00 the next day.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import math
import re
import time
from dataclasses import dataclass
from typing import Any

from app.services import ptw_scan as base

log = logging.getLogger(__name__)

# ── what a written time means ────────────────────────────────────────────────
_CLOCK = re.compile(r"^(\d{1,2})(?:\s*[:.;,'`]\s*(\d{1,2}))?\s*(a\.?\s*m\.?|p\.?\s*m\.?)?\s*(?:hrs?\.?|hours?)?$", re.I)
_CLOCK4 = re.compile(r"^(\d{2})(\d{2})\s*(?:hrs?\.?|hours?)?$", re.I)
# When each shift works (General is the plant's day shift). C runs past midnight.
SHIFT_HOURS = {"GENERAL": (9, 18), "A": (6, 14), "B": (14, 22), "C": (22, 30)}
DAY = 24 * 60
CHECK = " Check it against the paper."  # ends a note the review flags (amber) rather than only shows


@dataclass(frozen=True)
class Clock:
    """A time as written: hour, minute and the AM / PM written beside it (None: none written)."""
    h: int
    m: int
    mark: str | None = None

    def text(self) -> str:
        return f"{self.h}:{self.m:02d}" + (f" {self.mark.upper()}" if self.mark else "")


def clock(text: Any) -> Clock | None:
    """'09' / '9:00' / '6.00 hrs' / '3 Pm' / '12:30PM' / '1730' -> Clock; None when it is not a time."""
    s = re.sub(r"\s+", " ", str(text or "").strip().lower())
    if not s or s in ("null", "none", "-", "nil"):
        return None
    if m4 := _CLOCK4.match(s):
        h, mi, mark = int(m4.group(1)), int(m4.group(2)), None
    else:
        m = _CLOCK.match(s)
        if not m:
            return None
        h = int(m.group(1))
        ms = m.group(2) or "0"
        mi = int(ms) * (10 if len(ms) == 1 else 1)  # "17.0" is 17:00, "9.3" is 9:30
        mark = ("pm" if m.group(3).startswith("p") else "am") if m.group(3) else None
    if mark and h > 12:  # "15 PM": the hour says it already
        mark = None
    if not (0 <= h <= 24 and 0 <= mi < 60):
        return None
    return Clock(h, mi, mark)


def _hhmm(minutes: int) -> str:
    minutes %= DAY
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def choices(c: Clock) -> list[tuple[int, bool]]:
    """What the written time can mean, as (minutes after midnight, read as the afternoon although no
    PM is written). An hour of 1 to 11 with no AM / PM is morning or afternoon; 12 alone is noon
    (midnight only when nothing else fits); 0 and 13 to 23 say it themselves."""
    if c.mark == "am":
        return [((0 if c.h == 12 else c.h) * 60 + c.m, False)]
    if c.mark == "pm":
        return [((12 if c.h == 12 else c.h + 12) * 60 + c.m, False)]
    if c.h == 24:
        return [(DAY, False)]
    base_min = c.h * 60 + c.m
    if 1 <= c.h <= 11:
        return [(base_min, False), (base_min + 12 * 60, True)]
    if c.h == 12:
        return [(base_min, False), (c.m, True)]
    return [(base_min, False)]


def _shift_cost(start: int, shift: str | None) -> float:
    """How far (in hours, weighted) a start lies outside the ticked shift, from 2 h before it."""
    if shift not in SHIFT_HOURS:
        return 0.0
    s0, s1 = (h * 60 for h in SHIFT_HOURS[shift])
    best = min(max(0, (s0 - 120) - t, t - s1) for t in (start, start + DAY))
    return 1.5 * best / 60


def _sig_times(signed: list[Clock]) -> list[int]:
    """What signature times can mean ("12:30" alone is noon, never half past midnight)."""
    return [t for c in signed for t, _ in (choices(c)[:1] if c.h == 12 and not c.mark else choices(c))]


def _signed_cost(start: int, signed: list[Clock]) -> float:
    """A declaration is signed when the permit is issued, so near its From time."""
    times = _sig_times(signed)
    if not times:
        return 0.0
    near = min(min(abs(start - t), DAY - abs(start - t)) for t in times)
    return max(0, near - 180) / 60


def _ends_after_signed(end: int, signed: list[Clock]) -> float:
    """A permit ends within 12 hours after its declaration is signed."""
    times = _sig_times(signed)
    if not times:
        return 0.0
    return min(max(0, (end - t) % DAY - 12 * 60) for t in times) / 60


def _night(start: int, shift: str | None) -> float:
    return 1.5 if shift != "C" and (start < 5 * 60 or start >= 22 * 60) else 0.0


def settle_window(tf: Clock | None, tt: Clock | None, day_gap: int = 0, shift: str | None = None,
                  signed: list[Clock] | None = None) -> tuple[int | None, int | None, dict[str, str]]:
    """The permit's From and To as minutes after midnight of the From date (To may pass 24:00),
    plus {"validFrom" / "validTo": note} for a time not taken as written. day_gap: days between the To and From dates as
    written (0 = the same date, also when only one date is written).

    Every reading of the two times is weighed: a To after From on the same date, a window of at
    most 12 hours, a start inside the ticked shift and near the declaration signatures, and no 2 AM
    start without a night shift. "09 to 06" on one date is 09:00-18:00; "2:00 to 10:00" with shift B
    is 14:00-22:00; "22:00 to 06:00" on one date is a night shift ending the next morning."""
    signed = signed or []
    notes: dict[str, str] = {}
    if tf is None and tt is None:
        return None, None, notes
    if tf is None or tt is None:  # one time only: the reading that fits the shift / signatures
        c = tf or tt
        opts = choices(c)
        pick = min(opts, key=lambda o: (_shift_cost(o[0], shift) + _signed_cost(o[0], signed) + _night(o[0], shift)
                                        if tf else _shift_cost(o[0] - 8 * 60, shift) + _ends_after_signed(o[0], signed),
                                        opts.index(o)))
        if pick[1]:
            notes["validFrom" if tf else "validTo"] = f"Written as {c.text()}: taken as {_hhmm(pick[0])}."
        return (pick[0], None, notes) if tf else (None, pick[0] + day_gap * DAY if day_gap in (0, 1) else pick[0], notes)

    gap = day_gap if day_gap in (0, 1) else 0  # a misread date: the times are taken on one date
    best: tuple[float, int, int, bool, bool, bool] | None = None
    order = 0
    for f, f_pm in choices(tf):
        for t, t_pm in choices(tt):
            order += 1
            end, wrapped = t + gap * DAY, False
            if end <= f and gap == 0:
                end, wrapped = end + DAY, True
            dur = end - f
            if dur <= 0 or dur > DAY:
                continue
            cost = 3.0 if wrapped else 0.0
            cost += 2.0 * max(0, dur - 12 * 60) / 60 + (10.0 if dur > 16 * 60 else 0.0)
            cost += 0.5 if f_pm else 0.0
            cost += _shift_cost(f, shift) + _signed_cost(f, signed) + _night(f, shift)
            key = (cost, order)
            if best is None or key < (best[0], best[1]):
                best = (cost, order, f, end, f_pm, t_pm, wrapped)  # type: ignore[assignment]
    if best is None:
        return None, None, notes
    _, _, f, end, f_pm, t_pm, wrapped = best  # type: ignore[misc]
    why = f" with shift {shift.title() if shift == 'GENERAL' else shift} ticked" if shift else ""
    if f_pm:
        notes["validFrom"] = f"Written as {tf.text()}{why}: taken as {_hhmm(f)} (PM).{CHECK}"
    if t_pm:
        notes["validTo"] = (f"Written as {tt.text()} (From {tf.text()}" + (" on the same date" if gap == 0 else "")
                            + f"): taken as {_hhmm(end)}" + (", the same day." if gap == 0 else "."))
    if wrapped:
        notes["validTo"] = (f"Written as {tt.text()}, earlier than From ({tf.text()}) on the same date: taken as "
                            f"{_hhmm(end)} the next day (a night shift).{CHECK}")
    return f, end, notes


def nearest(c: Clock, ref: int) -> int:
    """A signature time with no AM / PM: the reading nearest the permit's time `ref`."""
    return min((t for t, _ in choices(c)), key=lambda t: min(abs(t - ref), DAY - abs(t - ref)))


# ── the focused read ─────────────────────────────────────────────────────────
DATES_SYSTEM = """You copy the DATES and TIMES handwritten on a paper "Common Work Permit" of Jindal Stainless Limited,
Hisar. You get enlarged parts of each page: the top part (the "Date:-" box at the top right, the WORK
DESCRIPTION "Date: From ___ To ___" and "Time: From ___ hrs To ___ hrs (max. 8 hrs)" line, the "Shift:" boxes)
and the lower part (DECLARATION OF PERMIT RECEIVER, PERMIT ISSUER & AREA IN-CHARGE and PERMIT CLOSURE rows, each
ending in "Date & Time:-"). One page may be the BACK SIDE (precautions checklist): it has none of these lines.

Copy every value EXACTLY as written, character by character. Never convert, correct, complete or calculate:
- Times: copy the digits and any AM / PM / Am / Pm / P.M. / hrs written beside them: "09", "9:00", "6:00",
  "3 Pm", "12:30", "17.00". Never turn 6 into 18, never add or drop "PM". "(max. 8 hrs)" is printed on the form:
  it is NOT a time and says nothing about To.
- Dates: copy them as written, day first: "15/12/26", "2/12/2026", "17.12.26", "15-12-26", "16/12". Never add or
  change a year, never make a date agree with another date on the page.
- A value left blank is "" (an empty string). Something written that you cannot read at all is "" with c below 0.3.
- Handwritten digits look alike: 1 and 7, 0 and 6, 2 and 7, 3 and 8, 4 and 9, 5 and 6. Look at each digit on its
  own. A 1 written close to the next digit, or touching a line or box border, is still a 1 (14/12 is not 04/12).
  When a digit is overwritten, copy the digit written last (on top).
- shift: the ticked box among General, A, B, C ("General" = GENERAL), or "".
- signatures: for each row, the "Date & Time:-" written at its end: date and time separately, as written. A row
  that shows ditto marks (" or // or ,,) repeats the row above: copy the row above. Rows with nothing written are
  "". lotoConfirm is the "Date/Time:" after "I hereby confirm that the identified energy sources ...".
- c: 0.9+ clearly written; 0.6-0.9 readable with some doubt; below 0.6 a guess.
- frontPage: the number of the page that has these lines (1 for the first page sent), or 0 when none has."""

# Blank = "" (not null): the API allows few nullable fields in a schema.
_V = {"type": "object", "properties": {"v": {"type": "string"}, "c": {"type": "number"}},
      "required": ["v", "c"], "additionalProperties": False}
_SIG = {"type": "object", "properties": {"date": {"type": "string"}, "time": {"type": "string"}},
        "required": ["date", "time"], "additionalProperties": False}
SIGNATURE_KEYS = ("receiver", "issuer", "areaIncharge", "closureReceiver", "closureIssuer", "closureAreaIncharge",
                  "lotoConfirm")
DATES_SCHEMA = {
    "type": "object",
    "properties": {
        "frontPage": {"type": "integer"},
        **{k: _V for k in ("docDate", "dateFrom", "dateTo", "timeFrom", "timeTo", "shift")},
        "signatures": {"type": "object", "properties": {k: _SIG for k in SIGNATURE_KEYS},
                       "required": list(SIGNATURE_KEYS), "additionalProperties": False},
    },
    "required": ["frontPage", "docDate", "dateFrom", "dateTo", "timeFrom", "timeTo", "shift", "signatures"],
    "additionalProperties": False,
}
# Parts of a page sent enlarged (left, top, right, bottom). Wide, so a photo not cut to the sheet still
# has the lines in them.
TOP_BOX = (0.0, 0.0, 1.0, 0.36)
SIGN_BOX = (0.0, 0.48, 1.0, 0.90)
PART_PIXELS = 1_150_000
MAX_PAGES = 2
DATES_TIMEOUT_S = 55.0
MAX_TOKENS = 16000


def _part(im: Any, box: tuple[float, float, float, float]) -> bytes:
    from PIL import Image  # noqa: PLC0415

    w, h = im.size
    t = im.crop((int(w * box[0]), int(h * box[1]), int(w * box[2]), int(h * box[3])))
    sc = min(2.0, math.sqrt(PART_PIXELS / max(1, t.width * t.height)), 1568 / max(t.size))
    t = t.resize((max(1, round(t.width * sc)), max(1, round(t.height * sc))), Image.LANCZOS)
    buf = io.BytesIO()
    t.save(buf, "JPEG", quality=90)
    return buf.getvalue()


def date_parts(pages: list[base.ScanFile]) -> list[tuple[str, base.ScanFile]]:
    """(label, image) of the parts of each page that carry dates and times. A landscape or small page
    goes whole. Empty when no page opens as an image."""
    try:
        from PIL import Image, ImageOps  # noqa: PLC0415
    except ImportError:  # pragma: no cover
        return []
    out = []
    for i, p in enumerate(pages[:MAX_PAGES], 1):
        try:
            im = ImageOps.exif_transpose(Image.open(io.BytesIO(p.data))).convert("RGB")
        except Exception:  # noqa: BLE001
            continue
        w, h = im.size
        if h < 1.2 * w or h < 900:
            out.append((f"Page {i}, whole:", base.ScanFile(f"{p.name} (whole)", "image/jpeg", _part(im, (0, 0, 1, 1)))))
            continue
        out.append((f"Page {i}, top part enlarged (Date box, Date / Time line, Shift):",
                    base.ScanFile(f"{p.name} (top)", "image/jpeg", _part(im, TOP_BOX))))
        out.append((f"Page {i}, lower part enlarged (declaration and closure rows):",
                    base.ScanFile(f"{p.name} (signatures)", "image/jpeg", _part(im, SIGN_BOX))))
    return out


def _settings() -> tuple[str, str]:
    from app.core.config import get_settings  # noqa: PLC0415

    s = get_settings()
    return (s.ptw_scan_dates_model or "").strip(), (s.ptw_scan_dates_effort or "medium").strip()


def _call(client: Any, model: str, effort: str, content: list[dict[str, Any]], timeout: float) -> Any:
    # Opus 5.5: thinking is always on (no `thinking` field); effort sets its depth. A refused request is
    # re-run on another model (server-side fallback; the installed SDK has no named parameter for it).
    return client.with_options(timeout=timeout, max_retries=0).beta.messages.create(
        model=model, max_tokens=MAX_TOKENS, system=DATES_SYSTEM,
        messages=[{"role": "user", "content": content}],
        output_config={"effort": effort, "format": {"type": "json_schema", "schema": DATES_SCHEMA}},
        betas=["server-side-fallback-2026-07-01"], extra_body={"fallbacks": "default"},
    )


async def read_dates(pages: list[base.ScanFile], *, today: str) -> dict[str, Any] | None:
    """The focused read: what is written in the date and time boxes, as written. None when it is
    switched off, fails or is refused: the main read's values are used then. Never raises."""
    model, effort = _settings()
    if not model or not pages:
        return None
    try:
        parts = await asyncio.to_thread(date_parts, pages)
        if not parts:
            return None
        from app.services.ai.anthropic_client import _get_client  # noqa: PLC0415

        client = _get_client()
        if client is None:
            return None
        content: list[dict[str, Any]] = []
        for label, f in parts:
            content += [{"type": "text", "text": label}, base.image_block(f)]
        content.append({"type": "text", "text": f"Today is {today} (India). Return the JSON object."})
        started = time.monotonic()
        msg = await asyncio.to_thread(_call, client, model, effort, content, DATES_TIMEOUT_S)
        usage = getattr(msg, "usage", None)
        log.info("jsl dates read: model=%s effort=%s parts=%d latency_ms=%d tokens_in=%s tokens_out=%s stop=%s",
                 getattr(msg, "model", model), effort, len(parts), int((time.monotonic() - started) * 1000),
                 getattr(usage, "input_tokens", None), getattr(usage, "output_tokens", None),
                 getattr(msg, "stop_reason", None))
        if getattr(msg, "stop_reason", None) in ("refusal", "max_tokens"):
            return None
        text = "".join(getattr(b, "text", "") or "" for b in msg.content if getattr(b, "type", "") == "text")
        data = base.parse_model_json(text)
        return data if isinstance(data, dict) else None
    except Exception as e:  # noqa: BLE001  (the main read still stands)
        log.warning("jsl dates read failed: %s: %s", type(e).__name__, str(e)[:300])
        return None


def _value(d: Any) -> tuple[str | None, float]:
    if not isinstance(d, dict):
        return None, 0.0
    v = d.get("v")
    v = str(v).strip() if v is not None else None
    v = v if v and v.lower() not in ("null", "none") else None
    try:
        c = float(d.get("c") if d.get("c") is not None else 0.8)
    except (TypeError, ValueError):
        c = 0.8
    return v, c


_SIG_PLACE = {"receiver": ("declaration", "receiver"), "issuer": ("declaration", "issuer"),
              "areaIncharge": ("declaration", "areaIncharge"), "closureReceiver": ("closure", "receiver"),
              "closureIssuer": ("closure", "issuer"), "closureAreaIncharge": ("closure", "areaIncharge")}


def merge(front_raw: dict[str, Any], dates: dict[str, Any] | None) -> bool:
    """Put the focused read's dates and times over the main read's (in place). Returns whether it was
    used. A box the focused read saw blank is blanked too (the main read makes values up), but only when
    it found the date line at all."""
    if not isinstance(dates, dict) or not isinstance(front_raw, dict) or front_raw.get("isPermit") is False:
        return False
    line = ("dateFrom", "dateTo", "timeFrom", "timeTo")
    found = bool(dates.get("frontPage")) and any(_value(dates.get(k))[0] for k in (*line, "docDate"))
    if not found:
        return False
    for key in (*line, "docDate", "shift"):
        v, c = _value(dates.get(key))
        if v is not None:
            front_raw[key] = {"v": v, "c": c}
        elif key in line:
            front_raw[key] = {"v": None, "c": 0.0}
    sigs = dates.get("signatures") if isinstance(dates.get("signatures"), dict) else {}
    for key, s in sigs.items():
        if not isinstance(s, dict):
            continue
        d, t = ((str(s.get(k)).strip(" /-|,") or None) if s.get(k) not in (None, "") else None for k in ("date", "time"))
        if not d and not t:
            continue
        at = " ".join(x for x in (d, t) if x)
        if key == "lotoConfirm":
            loto = front_raw.setdefault("loto", {}) if isinstance(front_raw.get("loto"), dict) else None
            if loto is not None:
                conf = loto.setdefault("confirm", {}) if isinstance(loto.get("confirm"), dict) else None
                if conf is not None:
                    conf["at"] = at
            continue
        part, who = _SIG_PLACE.get(key, (None, None))
        if part is None:
            continue
        box = front_raw.get(part) if isinstance(front_raw.get(part), dict) else None
        if box is None:
            box = front_raw[part] = {}
        row = box.get(who) if isinstance(box.get(who), dict) else None
        if row is None:
            row = box[who] = {}
        row["at"] = at
    front_raw["datesRead"] = True
    return True


__all__ = ["CHECK", "DAY", "Clock", "clock", "choices", "settle_window", "nearest", "read_dates", "merge", "date_parts",
           "DATES_SYSTEM", "DATES_SCHEMA", "SHIFT_HOURS"]


if __name__ == "__main__":  # pragma: no cover
    print(json.dumps(DATES_SCHEMA, indent=1))
