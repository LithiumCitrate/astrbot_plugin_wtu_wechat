from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

_HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def parse_hhmm(value: str, fallback: tuple[int, int]) -> tuple[int, int]:
    """Parse 'HH:MM' into (hour, minute), returning fallback if invalid."""
    m = _HHMM_RE.match((value or "").strip())
    if not m:
        return fallback
    return int(m.group(1)), int(m.group(2))


def is_in_quiet_hours(
    *,
    enabled: bool,
    start_hhmm: str = "23:30",
    end_hhmm: str = "07:00",
    tz_offset_hours: float = 8.0,
    now_utc: datetime | None = None,
) -> bool:
    """Return True when the local time falls within the quiet/lights-out window.

    Handles both overnight ranges (e.g. 23:30 -> 07:00) and same-day ranges
    (e.g. 01:00 -> 06:00). If start == end, quiet hours are treated as disabled.
    """
    if not enabled:
        return False

    sh, sm = parse_hhmm(start_hhmm, (23, 30))
    eh, em = parse_hhmm(end_hhmm, (7, 0))
    start_min = sh * 60 + sm
    end_min = eh * 60 + em
    if start_min == end_min:
        return False

    tz = timezone(timedelta(hours=float(tz_offset_hours)))
    dt = (now_utc or datetime.now(timezone.utc)).astimezone(tz)
    cur_min = dt.hour * 60 + dt.minute

    if start_min < end_min:
        return start_min <= cur_min < end_min
    # Overnight window: [start_min, 1440) U [0, end_min)
    return cur_min >= start_min or cur_min < end_min
