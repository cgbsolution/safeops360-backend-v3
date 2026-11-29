"""Rule activity schedules: plant-local days + time windows.

`activeSchedule` (contract): `{"days": [1..7], "windows": [{"start": "06:00", "end": "22:00"}]}`
or null (= always active). Days are ISO weekdays (1 = Monday ... 7 = Sunday) in the plant's
timezone (config `timezone`). A window whose end is earlier than (or equal to) its start wraps past
midnight and belongs to the day it **starts** on: `{"days": [5], "windows": [{"start": "22:00",
"end": "06:00"}]}` is active Friday 22:00 -> Saturday 06:00, and not Saturday night.
An empty `windows` list means the whole of each listed day. `"end": "24:00"` is allowed.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


def _minutes(hhmm: str) -> int:
    hh, mm = str(hhmm).strip().split(":")[:2]
    m = int(hh) * 60 + int(mm)
    if not 0 <= m <= 24 * 60:
        raise ValueError(f"bad time {hhmm!r}")
    return m


@dataclass(frozen=True)
class Window:
    start: int  # minutes after local midnight
    end: int

    @property
    def wraps(self) -> bool:
        return self.end <= self.start


@dataclass(frozen=True)
class Schedule:
    days: frozenset[int]
    windows: tuple[Window, ...]

    @classmethod
    def from_json(cls, obj: dict | None) -> "Schedule | None":
        if not obj:
            return None
        days = frozenset(int(d) for d in (obj.get("days") or [1, 2, 3, 4, 5, 6, 7]))
        if any(d < 1 or d > 7 for d in days):
            raise ValueError(f"schedule days must be 1..7 (ISO weekday): {sorted(days)}")
        wins = tuple(Window(_minutes(w["start"]), _minutes(w["end"])) for w in (obj.get("windows") or []))
        return cls(days=days, windows=wins)

    def is_active(self, at_utc: datetime, tz: str | ZoneInfo) -> bool:
        zi = tz if isinstance(tz, ZoneInfo) else ZoneInfo(tz)
        local = at_utc.astimezone(zi)
        dow = local.isoweekday()
        minute = local.hour * 60 + local.minute + local.second / 60.0
        if not self.windows:
            return dow in self.days
        prev_dow = (local - timedelta(days=1)).isoweekday()
        for w in self.windows:
            if not w.wraps:
                if dow in self.days and w.start <= minute < w.end:
                    return True
            else:
                # evening part (today, started today) or early-morning part (started yesterday)
                if dow in self.days and minute >= w.start:
                    return True
                if prev_dow in self.days and minute < w.end:
                    return True
        return False


def always_active(schedule: Schedule | None, at_utc: datetime, tz: str) -> bool:
    return True if schedule is None else schedule.is_active(at_utc, tz)
