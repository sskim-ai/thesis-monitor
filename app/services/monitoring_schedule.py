"""Monitoring calendar shared by regular execution, readback and opening.

Dates before the change retain their original clock for historical artifacts.
US regular is keyed to 16:00 New York time rather than a fixed KST hour.
"""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
NY = ZoneInfo("America/New_York")
EFFECTIVE_KST_DATE = date(2026, 12, 18)


def regular_slots(market: str, day: date, *, kr_start: time) -> tuple[datetime, ...]:
    if market == "us":
        if day < EFFECTIVE_KST_DATE:
            start = datetime.combine(day, time(8, 10), KST)
        else:
            start = datetime.combine(day - timedelta(days=1), time(16), NY).astimezone(KST)
            if start.date() != day:
                raise ValueError("us_regular_schedule_day_mismatch")
    elif market == "kr":
        start = datetime.combine(day, kr_start, KST)
    else:
        raise KeyError(market)
    return tuple(start + timedelta(minutes=5 * offset) for offset in range(3))


def opening_times(market: str, day: date) -> tuple[time, time, time]:
    if market == "kr":
        if day >= EFFECTIVE_KST_DATE:
            return time(8), time(8, 15), time(8, 20)
        return time(7, 30), time(7, 45), time(7, 50)
    if market == "us":
        return time(8, 30), time(8, 55), time(9)
    raise KeyError(market)


def natural_us_regular_window(now: datetime) -> bool:
    """Ignore the other DST launchd slot, before acquiring shared resources."""
    if now.utcoffset() is None:
        raise ValueError("local_schedule_timezone_required")
    day = now.astimezone(KST).date()
    if day < EFFECTIVE_KST_DATE:
        return True
    slots = regular_slots("us", day, kr_start=time(16))
    # Only the intended launchd hour, not a new 15-minute execution deadline.
    return slots[0] <= now < slots[0] + timedelta(hours=1)


def us_regular_launch_calendar():
    """KST launchd candidates; runtime skips the other DST hour."""
    return [{"Hour": hour, "Minute": 0, "Weekday": weekday}
            for hour in (5, 6) for weekday in range(2, 7)]


def migrate_existing_launch_calendar(plist, *, role):
    """Pure change to an existing recurring plist, never install or start it."""
    from copy import deepcopy
    result = deepcopy(plist)
    value = result["StartCalendarInterval"]
    rows = value if isinstance(value, list) else [value]
    if not rows or any(not isinstance(row, dict) or
                       set(row) not in ({"Hour", "Minute"}, {"Hour", "Minute", "Weekday"})
                       for row in rows):
        raise ValueError("monitoring_launch_calendar_not_recurring")
    if role == "us_regular":
        target = us_regular_launch_calendar()
        if len(rows) == len(target) and all(row in rows for row in target):
            return result
        candidate_hour, candidate_minute = 8, 10
        weekdays = set(range(2, 7))
    elif role == "kr_preopen":
        target = None
        candidate_hour, candidate_minute = 7, 30
        weekdays = set(range(1, 6))
        if all((row["Hour"], row["Minute"]) == (8, 0) for row in rows):
            candidate_hour, candidate_minute = 8, 0
    else:
        raise ValueError("monitoring_launch_calendar_role")
    if not all((row["Hour"], row["Minute"]) == (candidate_hour, candidate_minute) for row in rows):
        raise ValueError("monitoring_launch_calendar_unexpected_old_time")
    if not (len(rows) == 1 and "Weekday" not in rows[0]) and not (
            len(rows) == len(weekdays) and {row.get("Weekday") for row in rows} == weekdays):
        raise ValueError("monitoring_launch_calendar_unexpected_weekdays")
    if target is not None:
        result["StartCalendarInterval"] = target
    else:
        moved = [dict(row, Hour=8, Minute=0) for row in rows]
        result["StartCalendarInterval"] = moved if isinstance(value, list) else moved[0]
    return result
