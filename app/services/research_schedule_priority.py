"""Read-only reservations for the already configured operating schedule.

A trigger remains due after its scheduled instant.  The shared lease protects a
running process; these bounded occurrences protect a process that has not taken
that lease yet.  Nothing in this module installs, starts or retries a job.
"""
from datetime import date, datetime, time, timedelta, timezone
import json
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


# run_local_scheduled's existing outer campaign timeout, including finalization.
# Legacy calendar rows get the complete envelope, not a small startup grace.
DEFAULT_RESERVATION_SECONDS = 16200
_REGULAR_TERMINALS = {
    "RENDER_VERIFIED_NO_SEND", "RENDER_VERIFIED_PARTIAL_NO_SEND",
    "FAILED_NO_SEND", "STOPPED_NO_SEND", "STOPPED", "FAILED",
}


def _aware(value):
    result = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(result, datetime) or result.utcoffset() is None:
        raise ValueError("research_schedule_timezone_required")
    return result.astimezone(timezone.utc)


def _calendar(row, starts):
    try:
        zone = ZoneInfo(row["timezone"])
        days = row["weekdays"]
        hour, minute = row["hour"], row["minute"]
        duration = row.get("reservation_seconds", DEFAULT_RESERVATION_SECONDS)
        kind, market = row.get("kind"), row.get("market")
        if (not isinstance(days, list) or not days
                or any(type(day) is not int or not 0 <= day <= 6 for day in days)
                or type(hour) is not int or not 0 <= hour < 24
                or type(minute) is not int or not 0 <= minute < 60
                or type(duration) is not int or duration <= 0
                or kind not in {None, "regular", "preopen", "stock_screener"}
                or kind in {"regular", "preopen"} and market not in {"kr", "us"}
                or "run_root" in row and (kind != "regular" or not isinstance(row["run_root"], str)
                    or not Path(row["run_root"]).is_absolute() or ".." in Path(row["run_root"]).parts)):
            raise ValueError
        span = timedelta(seconds=duration)
        if "dates" in row:
            if not isinstance(row["dates"], list):
                raise ValueError
            dates = [date.fromisoformat(day) for day in row["dates"]]
            if len(set(dates)) != len(dates):
                raise ValueError
        else:
            today = starts.astimezone(zone).date()
            # Include occurrences from yesterday (or earlier for a declared
            # longer envelope) that remain reserved across local midnight.
            dates = [today + timedelta(days=offset)
                     for offset in range(-(duration // 86400 + 1), 9)]
        triggers = [datetime.combine(day, time(hour, minute), zone).astimezone(timezone.utc)
                    for day in dates if day.weekday() in days]
        return sorted(triggers), span
    except (KeyError, TypeError, ValueError, OverflowError, ZoneInfoNotFoundError) as error:
        raise ValueError("standing_research_protected_calendar_invalid") from error


def _session(row, trigger):
    kind, market = row.get("kind"), row.get("market")
    if kind == "regular":
        from app.services.unified_market_run import target_session

        return target_session(market, trigger)
    if kind == "preopen":
        from app.services.market_session import is_exchange_session_date

        zone = ZoneInfo("Asia/Seoul" if market == "kr" else "America/New_York")
        day = trigger.astimezone(zone).date()
        return day if is_exchange_session_date("XKRX" if market == "kr" else "XNYS", day) else None
    # A Stock schedule is governed only by its supplied dates/weekdays.  Do not
    # turn a past one-shot or a short dated schedule into a recurring one.
    return trigger.date()


def _regular_finished(row, session):
    """A current-session outer terminal releases only this reservation.

    This is process completion, not research acceptance or permission to send.
    Corrupt, missing, old-session and one-shot receipts never release it early.
    An unclosed/stale intent expires with the declared reservation; a live
    worker still owns the shared lease and therefore remains exclusive.
    """
    if row.get("kind") != "regular" or not row.get("run_root"):
        return False
    from app.services.research_jobs import private_file

    directory = Path(row["run_root"]) / f"{row['market']}-{session.isoformat()}"
    try:
        intent = json.loads(private_file(directory / "intent.json"))
        terminal = json.loads(private_file(directory / "terminal.json"))
        return (intent.get("market") == row["market"] and intent.get("session") == session.isoformat()
                and "one_shot_tag" not in intent and intent.get("normal_messages_sent") is False
                and terminal.get("status") in _REGULAR_TERMINALS
                and terminal.get("normal_messages_sent") is False)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def protected_boundary(policy, *, starts, ends):
    """Return the first reserved instant in [starts, ends), or ends itself.

    Callers must hold the existing shared lease at dispatch.  This read alone
    does not establish exclusivity and never releases or replaces that lease.
    """
    starts, boundary = _aware(starts), _aware(ends)
    calendars = policy.get("protected_calendar", [])
    windows = policy.get("protected_windows", [])
    if not isinstance(calendars, list) or not isinstance(windows, list):
        raise ValueError("standing_research_protected_calendar_invalid")
    for row in calendars:
        triggers, duration = _calendar(row, starts)
        for trigger in triggers:
            finish = trigger + duration
            if finish <= starts or trigger >= boundary:
                continue
            session = _session(row, trigger)
            if session is None:
                continue
            if trigger <= starts:
                if not _regular_finished(row, session):
                    boundary = starts
            else:
                boundary = min(boundary, trigger)
    for row in windows:
        try:
            begin, finish = (_aware(row[key]) for key in ("starts_at", "ends_at"))
            if finish <= begin:
                raise ValueError
        except (KeyError, ValueError, TypeError) as error:
            raise ValueError("standing_research_protected_window_invalid") from error
        if begin <= starts < finish:
            boundary = starts
        elif starts < begin:
            boundary = min(boundary, begin)
    return boundary
