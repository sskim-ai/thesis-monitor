"""Read-only reservations for the already configured operating schedule.

A trigger remains due after its scheduled instant.  The shared lease protects a
running process; these bounded occurrences protect a process that has not taken
that lease yet.  Nothing in this module installs, starts or retries a job.
"""
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
import fcntl
import json
import logging
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


# run_local_scheduled's existing outer campaign timeout, including finalization.
# Legacy calendar rows get the complete envelope, not a small startup grace.
DEFAULT_RESERVATION_SECONDS = 16200
_REGULAR_TERMINALS = {
    "RENDER_VERIFIED_NO_SEND", "RENDER_VERIFIED_PARTIAL_NO_SEND",
    "FAILED_NO_SEND", "STOPPED_NO_SEND", "STOPPED", "FAILED",
}
_STOCK_READ_REASONS = {
    "BATCH_OS_LOCK_BUSY_NO_SEND", "stock_shared_lane_busy", "stock_shared_lane_not_idle",
    "stock_calendar_identity_unverified", "stock_calendar_pin_changed", "stock_calendar_session_unverified",
    "stock_ledger_identity_unverified", "stock_ledger_identity_changed", "stock_schedule_grace_changed",
    "UNRESOLVED_PRIOR_SLOT_NO_RESTART", "UNRESOLVED_FINANCIAL_SEND_NO_RESTART",
    "stock_schedule_lock_identity_unverified", "stock_schedule_lock_binding_nested",
}

# Local, scoped ownership transfer only. No policy/remote-request flag may
# designate a lock as held. The schedule lease's actual open file description
# is inherited by the read-only Stock-Python subprocess.
_OWNED_STOCK_SCHEDULE_LOCK = ContextVar("owned_stock_schedule_lock", default=None)


def _stock_lock_identity(lock, fd):
    """Check the borrowed descriptor against the named lock, not a PID or string."""
    try:
        path = Path(lock)
        if (not path.is_absolute() or ".." in path.parts or type(fd) is not int
                or fd < 3 or any(part.is_symlink() for part in (path, *path.parents))):
            raise ValueError
        named, held = path.lstat(), os.fstat(fd)
        if (not stat.S_ISREG(named.st_mode) or not stat.S_ISREG(held.st_mode)
                or named.st_uid != os.getuid() or held.st_uid != os.getuid()
                or named.st_nlink != 1 or held.st_nlink != 1
                or (named.st_dev, named.st_ino) != (held.st_dev, held.st_ino)):
            raise ValueError
        return (str(path), held.st_dev, held.st_ino)
    except (OSError, TypeError, ValueError) as error:
        raise ValueError("stock_schedule_lock_identity_unverified") from error


@contextmanager
def owned_stock_schedule_lock(lock, fd):
    """Bind an actual flock already acquired by the existing local lease owner.

    Call inside the successful ScheduleLeases.acquire scope, while its original
    descriptor is still open. Duplicate the *same* open file description to
    prevent descriptor-number reuse. Reaffirm the exclusive nonblocking flock;
    external ownership still blocks. Never unlock, close the caller's fd, open
    a replacement lock, or grant a new Source/financial authority here.
    """
    if _OWNED_STOCK_SCHEDULE_LOCK.get() is not None:
        raise ValueError("stock_schedule_lock_binding_nested")
    identity = _stock_lock_identity(lock, fd)
    borrowed = os.dup(fd)
    try:
        if _stock_lock_identity(lock, borrowed) != identity:
            raise ValueError("stock_schedule_lock_identity_unverified")
        fcntl.flock(borrowed, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if _stock_lock_identity(lock, borrowed) != identity:
            raise ValueError("stock_schedule_lock_identity_unverified")
        token = _OWNED_STOCK_SCHEDULE_LOCK.set((borrowed, identity))
        try:
            yield
        finally:
            _OWNED_STOCK_SCHEDULE_LOCK.reset(token)
    finally:
        os.close(borrowed)


def _owned_stock_fd():
    held = _OWNED_STOCK_SCHEDULE_LOCK.get()
    if held is None:
        return None
    fd, identity = held
    if _stock_lock_identity(identity[0], fd) != identity:
        raise ValueError("stock_schedule_lock_identity_unverified")
    return fd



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
        lead = row.get("reservation_lead_seconds", 0)
        kind, market = row.get("kind"), row.get("market")
        if (not isinstance(days, list) or not days
                or any(type(day) is not int or not 0 <= day <= 6 for day in days)
                or type(hour) is not int or not 0 <= hour < 24
                or type(minute) is not int or not 0 <= minute < 60
                or type(duration) is not int or duration <= 0
                or kind not in {None, "regular", "preopen", "stock_screener", *_MASTER_ROWS}
                or ("reservation_lead_seconds" in row
                    and (kind != "preopen" or type(lead) is not int or not 0 <= lead < 86400))
                or kind in {"regular", "preopen"} and market not in {"kr", "us"}
                or "run_root" in row and (kind != "regular" or not isinstance(row["run_root"], str)
                    or not Path(row["run_root"]).is_absolute() or ".." in Path(row["run_root"]).parts)):
            raise ValueError
        if kind in _MASTER_ROWS and row != _MASTER_ROWS[kind]:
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


US_LISTING_MASTER_RESERVATION = dict(kind='us_listing_master', timezone='Asia/Seoul',
    weekdays=list(range(7)), hour=4, minute=0, reservation_seconds=665)
US_PROVIDER_MASTER_RESERVATION = dict(kind='us_provider_master', timezone='Asia/Seoul',
    weekdays=list(range(5)), hour=0, minute=10, reservation_seconds=665)
_MASTER_ROWS = {r['kind']: r for r in (US_LISTING_MASTER_RESERVATION, US_PROVIDER_MASTER_RESERVATION)}


def with_us_listing_master_reservation(policy):
    """Operator migration of existing policy; not an authority or a write."""
    from copy import deepcopy
    result = deepcopy(policy)
    rows = result.get('protected_calendar')
    if not isinstance(rows, list) or not rows:
        raise ValueError('standing_research_protected_calendar_invalid')
    existing = [row for row in rows if row.get('kind') in _MASTER_ROWS]
    legacy = dict(US_LISTING_MASTER_RESERVATION, hour=20, weekdays=list(range(5)))
    if existing == [legacy]:
        rows[rows.index(legacy):rows.index(legacy)+1] = deepcopy(list(_MASTER_ROWS.values()))
    elif not existing:
        rows.extend(deepcopy(list(_MASTER_ROWS.values())))
    elif len(existing) != len(_MASTER_ROWS) or any(existing.count(r) != 1 for r in _MASTER_ROWS.values()):
        raise ValueError('us_listing_master_reservation_conflict')
    return result


def with_monitoring_schedule_reservations(policy):
    """Change the two existing recurring rows; preserve all other policy fields."""
    from copy import deepcopy
    result = deepcopy(policy)
    rows = result.get("protected_calendar")
    if not isinstance(rows, list):
        raise ValueError("standing_research_protected_calendar_invalid")
    for kind, market, before, after in (
        ("regular", "us",
         dict(timezone="Asia/Seoul", weekdays=[1, 2, 3, 4, 5], hour=8, minute=10),
         dict(timezone="America/New_York", weekdays=[0, 1, 2, 3, 4], hour=16, minute=0)),
        ("preopen", "kr",
         dict(timezone="Asia/Seoul", weekdays=[0, 1, 2, 3, 4], hour=7, minute=30),
         dict(timezone="Asia/Seoul", weekdays=[0, 1, 2, 3, 4], hour=8, minute=0)),
    ):
        matches = [row for row in rows if row.get("kind") == kind and row.get("market") == market]
        if len(matches) != 1 or "dates" in matches[0]:
            raise ValueError("monitoring_schedule_reservation_conflict")
        row = matches[0]
        current = {key: row.get(key) for key in before}
        if current == after:
            continue
        if current != before:
            raise ValueError("monitoring_schedule_reservation_conflict")
        row.update(after)
    return result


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


@contextmanager
def _stock_resources(lane, lock, *, held_stock_fd=None):
    from app.services.kiwoom_global_lane import _read
    from stock_screener.kiwoom.batch_lock import check_batch_lock

    # The usual probe owns a new descriptor. The bound route reuses the exact
    # inherited open file description and must not acquire a separate flock.
    borrowed = held_stock_fd is not None
    stock_fd = held_stock_fd if borrowed else os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if borrowed:
            _stock_lock_identity(lock, stock_fd)
        # Keep the installed Stock helper and nonblocking exclusive lock
        # contract in both routes. Re-locking the same inherited descriptor
        # does not contend with the parent's own flock.
        check_batch_lock(lock, stock_fd)
        if borrowed:
            _stock_lock_identity(lock, stock_fd)
        lane_fd = lane._open()
        try:
            if not lane._try_lock(lane_fd):
                raise BlockingIOError("stock_shared_lane_busy")
            info = _read(lane.root / "state.json")
            # Do not invoke _state(): it can record STOP on boot mismatch.
            if (_read(lane.root / "activation.json") != lane.activation
                    or any(info[key] != lane.activation[key] for key in ("protocol", "generation", "boot_identity"))
                    or info["halted"] is not False or info["in_flight"] is not False):
                raise ValueError("stock_shared_lane_not_idle")
            yield
        finally:
            os.close(lane_fd)
    finally:
        # A borrowed descriptor belongs to the enclosing caller. Its own
        # scope (or subprocess exit) releases it; never issue LOCK_UN here.
        if not borrowed:
            os.close(stock_fd)


def _stock_read(row, start, end, *, held_stock_fd=None):
    """Run under installed Stock Python, which owns the calendar and flock contract."""
    from app.services.kiwoom_global_lane import DEFAULT_ROOT, GlobalKiwoomLane
    from stock_screener.kiwoom.batch_budget import BatchAbort, BatchLedger, _private, kst
    from stock_screener.kiwoom.scheduled_batch import LEASE
    from stock_screener.kiwoom.trading_calendar import _unique, plan

    cfg = row["stock_runtime"]
    path = Path(cfg["calendar"]["path"])
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise ValueError("stock_calendar_identity_unverified")
    with path.open("rb") as file:
        raw = file.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024 or sha256(raw).hexdigest() != cfg["calendar"]["sha256"]:
        raise ValueError("stock_calendar_pin_changed")
    calendar = json.loads(raw, object_pairs_hook=_unique)
    now = kst(start)
    today = now.date().isoformat()
    db_path = Path(cfg["ledger"])
    if db_path.is_symlink() or not db_path.is_file():
        raise ValueError("stock_ledger_identity_unverified")
    _private(db_path)
    lane = GlobalKiwoomLane(DEFAULT_ROOT)
    resources = (_stock_resources(lane, LEASE) if held_stock_fd is None
                 else _stock_resources(lane, LEASE, held_stock_fd=held_stock_fd))
    with resources, closing(sqlite3.connect(
            db_path.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as db:
        db.execute("BEGIN")
        scope, grant, config = db.execute("SELECT scope,grant_id,config FROM grant_state WHERE id=1").fetchone()
        if (scope, grant) != (cfg["scope"], cfg["grant"]):
            raise ValueError("stock_ledger_identity_changed")
        # Terminal failures and a local batch STOP do not hold the shared resource.
        if (db.execute("SELECT 1 FROM slots WHERE state='RUNNING' LIMIT 1").fetchone()
                or db.execute("SELECT 1 FROM chains WHERE day>=? AND top_state IN "
                              "('WAITING_DAILY','ADMITTED') LIMIT 1", (today,)).fetchone()):
            return start
        try:
            BatchLedger(db_path, scope, grant)._check_unresolved(db, today)
        except BatchAbort as error:
            if str(error) not in _STOCK_READ_REASONS:
                raise
            return start
        grace = json.loads(config)["start_lag_seconds"]
        if type(grace) is not int or grace != row["reservation_seconds"]:
            raise ValueError("stock_schedule_grace_changed")
        day = now.date()
        # Look only as far as the caller's existing budget can reach.
        while day <= kst(end).date():
            if day.weekday() in row["weekdays"]:
                day_at = now if day == now.date() else datetime.combine(day, time.min, now.tzinfo)
                session = plan(calendar, day_at.timestamp(), digest=cfg["calendar"]["sha256"],
                               daily_trigger=time(row["hour"], row["minute"]))
                if session.status == "UNVERIFIED":
                    raise ValueError("stock_calendar_session_unverified")
                if session.status == "OPEN":
                    due = session.due
                    if start < due < end:
                        return due
                    if due <= start < due + grace and not db.execute(
                            "SELECT 1 FROM slots WHERE id=?", (session.daily_id,)).fetchone():
                        return start
            day += timedelta(days=1)
    return end


def _stock_boundary(row, start, end):
    if end <= start:
        return end
    try:
        config = row["stock_runtime"]
        required = {"python", "stock_source", "ohlcv_source", "calendar", "ledger", "scope", "grant"}
        if (set(config) != required or row["timezone"] != "Asia/Seoul" or "dates" in row
                or any(not Path(config[key]).is_absolute() for key in ("python", "stock_source", "ohlcv_source", "ledger"))):
            raise ValueError("stock_runtime_invalid")
        command = [config["python"], "-IB", str(Path(__file__).resolve()), "--stock-window-read"]
        inherited = {}
        if (fd := _owned_stock_fd()) is not None:
            command.extend(["--held-stock-fd", str(fd)])
            inherited = {"pass_fds": (fd,)}
        result = subprocess.run(command, input=json.dumps([row, start.timestamp(), end.timestamp()]),
            text=True, capture_output=True, timeout=3, check=True,
            env={"PATH": "/usr/bin:/bin", "HOME": str(Path.home())}, **inherited)
        reply = json.loads(result.stdout)
        if "deny" in reply:
            raise ValueError(reply["deny"] if reply["deny"] in _STOCK_READ_REASONS else "stock_state_unverified")
        bound = datetime.fromtimestamp(reply["boundary"], timezone.utc)
        return bound if start <= bound <= end else start
    except (OSError, ValueError, OverflowError, KeyError, TypeError, subprocess.SubprocessError) as error:
        # Unknown state is not permission to dispatch. Stored queries do not call this guard.
        reason = str(error)
        logging.getLogger(__name__).warning("stock_protection_deferred: %s",
            reason if reason in _STOCK_READ_REASONS else "stock_state_unverified")
        return start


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
        if row.get("kind") == "stock_screener" and "stock_runtime" in row:
            boundary = min(boundary, _stock_boundary(row, starts, boundary))
            continue
        lead = timedelta(seconds=row.get("reservation_lead_seconds", 0))
        for trigger in triggers:
            begin = trigger - lead
            finish = trigger + duration
            if finish <= starts or begin >= boundary:
                continue
            session = _session(row, trigger)
            if session is None:
                continue
            if begin <= starts:
                if not _regular_finished(row, session):
                    boundary = starts
            else:
                boundary = min(boundary, begin)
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


if __name__ == "__main__" and sys.argv[1:2] == ["--stock-window-read"]:
    row, start, end = json.load(sys.stdin)
    config = row["stock_runtime"]
    sys.path[:0] = [config["stock_source"], config["ohlcv_source"]]
    from stock_screener.kiwoom.batch_budget import BatchAbort

    try:
        arguments = sys.argv[2:]
        fd = None
        if arguments:
            if (len(arguments) != 2 or arguments[0] != "--held-stock-fd"
                    or not arguments[1].isascii() or not arguments[1].isdigit()):
                raise ValueError("stock_schedule_lock_identity_unverified")
            fd = int(arguments[1])
            if fd < 3:
                raise ValueError("stock_schedule_lock_identity_unverified")
        print(json.dumps({"boundary": _stock_read(row, start, end, held_stock_fd=fd)}))
    except (BatchAbort, OSError, ValueError, KeyError, RuntimeError, sqlite3.Error) as error:
        reason = str(error)
        print(json.dumps({"deny": reason if reason in _STOCK_READ_REASONS else "stock_state_unverified"}))
