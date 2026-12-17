"""Dates and times on a JSL paper permit (ptw_formats/jsl_dates.py, 2026-12-17): a time written on the
12-hour clock without AM / PM, a blank date, the focused dates read and how it is merged. Synthetic values."""

from __future__ import annotations

import asyncio
import io
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.services import ptw_scan as base
from app.services.ptw_formats import jsl_dates, jsl_scan
from app.services.ptw_formats.jsl_dates import Clock, clock, settle_window
from app.services.ptw_formats.service import settle_paper_window


def _hm(m: int | None) -> str | None:
    return None if m is None else f"{m // 60 % 24:02d}:{m % 60:02d}" + ("+1" if m >= 24 * 60 else "")


@pytest.mark.parametrize("text, want", [
    ("09", Clock(9, 0)), ("9:00", Clock(9, 0)), ("6.00 hrs", Clock(6, 0)), ("3 Pm", Clock(3, 0, "pm")),
    ("12:30PM", Clock(12, 30, "pm")), ("10:30 a.m.", Clock(10, 30, "am")), ("1730", Clock(17, 30)),
    ("17.0", Clock(17, 0)), ("15 PM", Clock(15, 0)), ("", None), ("null", None), ("abc", None), ("25:00", None),
])
def test_clock_keeps_what_is_written(text, want):
    assert clock(text) == want


@pytest.mark.parametrize("tf, tt, gap, shift, want", [
    ("09", "06", 0, None, ("09:00", "18:00")),          # the client's example: 6 in the evening, same day
    ("9:00", "6:00", 0, "GENERAL", ("09:00", "18:00")),
    ("12", "18", 0, None, ("12:00", "18:00")),
    ("12:30", "6", 0, None, ("12:30", "18:00")),
    ("2:00", "10:00", 0, "B", ("14:00", "22:00")),      # shift B is 14-22
    ("10:30", "2:00", 0, "A", ("10:30", "14:00")),
    ("6:00", "2:00", 0, "A", ("06:00", "14:00")),
    ("8", "4", 0, None, ("08:00", "16:00")),
    ("3 Pm", "8 Pm", 0, None, ("15:00", "20:00")),
    ("3", "8", 0, None, ("15:00", "20:00")),            # not a 3 AM start
    ("9:00", "1 Pm", 0, None, ("09:00", "13:00")),
    ("09:00", "17:00", 0, None, ("09:00", "17:00")),
    ("22:00", "06:00", 0, None, ("22:00", "06:00+1")),  # a real night shift on one date
    ("10", "6", 0, "C", ("22:00", "06:00+1")),
    ("22:00", "06:00", 1, "C", ("22:00", "06:00+1")),
])
def test_settle_window(tf, tt, gap, shift, want):
    f, t, _ = settle_window(clock(tf), clock(tt), gap, shift)
    assert (_hm(f), _hm(t)) == want


def test_settle_window_notes():
    _, _, n = settle_window(clock("09"), clock("06"))
    assert set(n) == {"validTo"} and "18:00, the same day" in n["validTo"] and not n["validTo"].endswith(jsl_dates.CHECK)
    _, _, n = settle_window(clock("22:00"), clock("06:00"))
    assert "next day" in n["validTo"] and n["validTo"].endswith(jsl_dates.CHECK)
    _, _, n = settle_window(clock("2:00"), clock("10:00"), shift="B")
    assert n["validFrom"].endswith(jsl_dates.CHECK) and "shift B" in n["validFrom"]
    assert settle_window(clock("12"), clock("18"))[2] == {}


def test_settle_window_one_time_and_signatures():
    # Only To written: after the declaration signatures, not 12 hours before them.
    f, t, n = settle_window(None, clock("6:00"), signed=[clock("12:30")])
    assert (f, _hm(t)) == (None, "18:00") and "18:00" in n["validTo"]
    # The signatures say which half of the day a bare 2 o'clock start is.
    assert _hm(settle_window(clock("2"), clock("6"), signed=[clock("14:10")])[0]) == "14:00"
    assert settle_window(None, None) == (None, None, {})


def _raw(**over) -> dict:
    raw = {
        "isPermit": True, "docDate": {"v": "17/12/26", "c": 0.9},
        "dateFrom": {"v": "17/12/26", "c": 0.9}, "dateTo": {"v": "17/12/26", "c": 0.9},
        "timeFrom": {"v": "09", "c": 0.9}, "timeTo": {"v": "06", "c": 0.9}, "shift": {"v": "GENERAL", "c": 0.9},
        "location": {"v": "Bay 4", "c": 0.9}, "workDescription": {"v": "Replace the roller guide", "c": 0.9},
        "declaration": {"receiver": {"name": "A", "signed": True, "at": "17/12/26 9:05"}},
        "closure": {"receiver": {"name": "A", "signed": True, "at": "17/12/26 6:10"}},
    }
    raw.update(over)
    return raw


def test_normalise_front_same_date_09_to_06_is_the_same_day():
    f = jsl_scan.normalise_front(_raw())
    assert (f["validFrom"], f["validTo"]) == ("2026-12-17T09:00", "2026-12-17T18:00")
    assert "18:00, the same day" in f["timeNotes"]["validTo"]
    assert f["timeWritten"] == {"validFrom": "9:00", "validTo": "6:00"}
    # A closure signed at "6:10" on a permit to 18:00 is 18:10; the declaration at 9:05 stays.
    assert f["closure"]["receiver"]["at"] == "2026-12-17T18:10"
    assert f["declaration"]["receiver"]["at"] == "2026-12-17T09:05"


def test_normalise_front_blank_dates():
    # One date written: both are that date.
    f = jsl_scan.normalise_front(_raw(dateTo={"v": None, "c": 0}))
    assert f["validTo"] == "2026-12-17T18:00"
    f = jsl_scan.normalise_front(_raw(dateFrom={"v": None, "c": 0}))
    assert f["validFrom"] == "2026-12-17T09:00"
    # No date on the line: the Date at the top, flagged.
    f = jsl_scan.normalise_front(_raw(dateFrom={"v": None, "c": 0}, dateTo={"v": None, "c": 0}))
    assert (f["validFrom"], f["validTo"]) == ("2026-12-17T09:00", "2026-12-17T18:00")
    assert "Date at the top (17/12/2026)" in f["timeNotes"]["validFrom"]
    assert f["conf"]["validFrom"] < jsl_scan.LOW


def test_normalise_front_year_less_dates_keep_their_form():
    f = jsl_scan.normalise_front(_raw(docDate={"v": None, "c": 0}, dateFrom={"v": "31/12", "c": 0.9},
                                      dateTo={"v": "01/01", "c": 0.9}, timeFrom={"v": "22:00", "c": 0.9},
                                      timeTo={"v": "06:00", "c": 0.9}, shift={"v": "C", "c": 0.9}))
    assert (f["validFrom"], f["validTo"]) == ("--12-31T22:00", "--01-01T06:00")


def test_build_review_shows_what_the_time_was_taken_as():
    m = base.Masters(plant_id="p", plant_name="JSL", areas=[], departments=[], contractors=[], users=[], current_user_id="u")
    front = jsl_scan.normalise_front(_raw())
    r = jsl_scan.build_review(front, jsl_scan.normalise_back({}), m, today="2026-12-17")
    to = r["fields"]["validTo"]
    assert to["value"] == "2026-12-17T18:00" and to["status"] == "ok" and "18:00, the same day" in to["note"]
    assert to["text"] == "17/12/2026 6:00"
    night = jsl_scan.normalise_front(_raw(timeFrom={"v": "22:00", "c": 0.9}, shift={"v": "C", "c": 0.9},
                                          declaration={}, closure={}))
    r = jsl_scan.build_review(night, jsl_scan.normalise_back({}), m, today="2026-12-17")
    assert r["fields"]["validTo"]["value"] == "2026-12-18T06:00" and r["fields"]["validTo"]["status"] == "low"


def test_merge_puts_the_dates_read_over_the_main_read():
    front = _raw(timeTo={"v": "17:00", "c": 0.95})  # the main read made To up from "(max. 8 hrs)"
    dates = {"frontPage": 1, "docDate": {"v": "17/12/26", "c": 0.95}, "dateFrom": {"v": "17/12/26", "c": 0.95},
             "dateTo": {"v": None, "c": 0.0}, "timeFrom": {"v": "9:00", "c": 0.9}, "timeTo": {"v": "6:00", "c": 0.9},
             "shift": {"v": "GENERAL", "c": 0.9},
             "signatures": {"receiver": {"date": "17/12/26", "time": "9:10"}, "issuer": {"date": None, "time": None},
                            "areaIncharge": {"date": None, "time": None}, "closureReceiver": {"date": None, "time": None},
                            "closureIssuer": {"date": "17/12", "time": "6:15 PM"},
                            "closureAreaIncharge": {"date": None, "time": None},
                            "lotoConfirm": {"date": None, "time": None}}}
    assert jsl_dates.merge(front, dates) is True
    assert front["timeTo"] == {"v": "6:00", "c": 0.9} and front["dateTo"] == {"v": None, "c": 0.0}
    assert front["declaration"]["receiver"]["at"] == "17/12/26 9:10"
    assert front["closure"]["issuer"]["at"] == "17/12 6:15 PM"
    f = jsl_scan.normalise_front(front)
    assert (f["validFrom"], f["validTo"]) == ("2026-12-17T09:00", "2026-12-17T18:00")
    assert f["closure"]["issuer"]["at"] == "--12-17T18:15"
    # Nothing found, refused or not a permit: the main read stands.
    keep = _raw()
    assert jsl_dates.merge(keep, None) is False and jsl_dates.merge(keep, {"frontPage": None}) is False
    assert keep == _raw()
    assert jsl_dates.merge({"isPermit": False}, dates) is False


def test_settle_paper_window_takes_the_same_day_on_the_12_hour_clock():
    utc = timezone.utc
    now = datetime(2026, 12, 17, 13, 0, tzinfo=utc)
    # 09:00-06:00 IST on 17/12 (03:30 and 00:30 UTC): 18:00 IST the same day.
    vf, vt, notes = settle_paper_window(datetime(2026, 12, 17, 3, 30, tzinfo=utc), datetime(2026, 12, 17, 0, 30, tzinfo=utc),
                                        {}, now)
    assert vt == datetime(2026, 12, 17, 12, 30, tzinfo=utc) and "same day" in notes[0]
    # 22:00-06:00 IST on one date (16:30 and 00:30 UTC): a night shift, the next day.
    vf, vt, notes = settle_paper_window(datetime(2026, 12, 17, 16, 30, tzinfo=utc), datetime(2026, 12, 17, 0, 30, tzinfo=utc),
                                        {}, now)
    assert vt == datetime(2026, 12, 18, 0, 30, tzinfo=utc) and "next day" in notes[0]


def _jpeg(w: int, h: int) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (w, h), "white").save(buf, "JPEG")
    return buf.getvalue()


def test_date_parts():
    pytest.importorskip("PIL")
    from PIL import Image

    page = base.ScanFile("p.jpg", "image/jpeg", _jpeg(1697, 2400))
    parts = jsl_dates.date_parts([page, page, page])
    assert len(parts) == 4  # two pages at most, top and lower part of each
    assert "top part" in parts[0][0] and "lower part" in parts[1][0]
    for _, f in parts:
        w, h = Image.open(io.BytesIO(f.data)).size
        assert max(w, h) <= 1568
    wide = jsl_dates.date_parts([base.ScanFile("w.jpg", "image/jpeg", _jpeg(2400, 1697))])
    assert len(wide) == 1 and "whole" in wide[0][0]
    assert jsl_dates.date_parts([base.ScanFile("x.jpg", "image/jpeg", b"not an image")]) == []


class _FakeClient:
    def __init__(self, reply):
        self.reply, self.calls = reply, []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def with_options(self, **_):
        return self

    def _create(self, **kw):
        self.calls.append(kw)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def _msg(text: str, stop: str = "end_turn"):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop, model="m",
                           usage=SimpleNamespace(input_tokens=1, output_tokens=1))


def test_read_dates(monkeypatch):
    pytest.importorskip("PIL")
    from app.services.ai import anthropic_client

    page = base.ScanFile("p.jpg", "image/jpeg", _jpeg(1697, 2400))
    monkeypatch.setattr(jsl_dates, "_settings", lambda: ("claude-opus-5-5", "medium"))
    ok = _FakeClient(_msg('{"frontPage": 1, "timeFrom": {"v": "9:00", "c": 0.9}}'))
    monkeypatch.setattr(anthropic_client, "_get_client", lambda: ok)
    assert asyncio.run(jsl_dates.read_dates([page], today="2026-12-17"))["frontPage"] == 1
    kw = ok.calls[0]
    assert kw["model"] == "claude-opus-5-5" and "thinking" not in kw and "temperature" not in kw
    assert kw["output_config"]["format"]["type"] == "json_schema" and kw["output_config"]["effort"] == "medium"
    assert kw["extra_body"] == {"fallbacks": "default"} and "server-side-fallback-2026-07-01" in kw["betas"]
    # Refused, failed or switched off: None, never an error.
    for reply in (_msg("", "refusal"), RuntimeError("boom"), _msg("not json")):
        monkeypatch.setattr(anthropic_client, "_get_client", lambda r=reply: _FakeClient(r))
        assert asyncio.run(jsl_dates.read_dates([page], today="2026-12-17")) is None
    monkeypatch.setattr(jsl_dates, "_settings", lambda: ("", "medium"))
    assert asyncio.run(jsl_dates.read_dates([page], today="2026-12-17")) is None
