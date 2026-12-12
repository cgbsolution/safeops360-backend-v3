"""The plant's clock, for every date and time the backend writes into text.

Times are stored in UTC, mostly in columns that come back without a zone. Anything a person
reads (reports, statutory forms, notifications) must be on the plant's clock: an accident at
02:10 on the 11th is not "20:40 on the 10th" on Form 18. No tenant-level timezone setting
exists, and every deployment so far is in India, so IST unless REPORT_TIMEZONE says otherwise.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

PLANT_TZ_LABEL = os.environ.get("REPORT_TIMEZONE_LABEL", "IST")
try:
    PLANT_TZ = ZoneInfo(os.environ.get("REPORT_TIMEZONE", "Asia/Kolkata"))
except Exception:  # noqa: BLE001 - a bad env var must not break report generation
    PLANT_TZ, PLANT_TZ_LABEL = timezone.utc, "UTC"


def plant_time(dt: datetime) -> datetime:
    """A stored time on the plant's clock; one without a zone is UTC."""
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(PLANT_TZ)
