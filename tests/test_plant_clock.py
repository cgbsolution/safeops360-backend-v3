"""Dates and times the backend writes into text are on the plant's clock (2026-12-12)."""
from datetime import datetime, timezone

from app.services import scr_register
from app.services.plant_clock import PLANT_TZ_LABEL, plant_time


def test_stored_utc_is_shown_on_the_plant_clock():
    # 02:10 IST on 11 Dec is stored as 20:40 on 10 Dec, with or without a zone.
    for stored in (datetime(2026, 12, 10, 20, 40), datetime(2026, 12, 10, 20, 40, tzinfo=timezone.utc)):
        assert plant_time(stored).strftime("%d %b %Y %H:%M") == "11 Dec 2026 02:10"
    assert PLANT_TZ_LABEL == "IST"


def test_register_dates_are_the_plants_day():
    assert scr_register._d(datetime(2026, 12, 10, 20, 40)) == "2026-12-11"
    assert scr_register._d(datetime(2026, 12, 11, 0, 0)) == "2026-12-11"  # a date-only value stays put
    assert scr_register._d(None) is None
