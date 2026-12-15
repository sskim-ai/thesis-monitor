from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3

import pytest

import app.services
from app.services import research_schedule_priority as priority


def kst(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone(timedelta(hours=9)))


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    from contextlib import nullcontext

    monkeypatch.setattr(app.services, "__path__", [*app.services.__path__, os.environ["STOCK_FIXTURE_OHLCV_SERVICES"]])
    from app.services import kiwoom_global_lane
    from stock_screener.kiwoom.batch_budget import SCHEMA

    monkeypatch.setattr(kiwoom_global_lane, "GlobalKiwoomLane", lambda _: None)
    monkeypatch.setattr(priority, "_stock_resources", lambda *_: nullcontext())
    original = Path(os.environ["STOCK_FIXTURE_CALENDAR"])
    calendar = original.read_bytes()
    db = tmp_path.resolve() / "batch.sqlite"
    db.touch(mode=0o600)
    with sqlite3.connect(db) as conn:
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO grant_state VALUES (1, 'scope','grant',?,0,0)",
                     (json.dumps({"start_lag_seconds": 300}),))
    row = dict(kind="stock_screener", hour=17, minute=0, reservation_seconds=300, timezone="Asia/Seoul",
        weekdays=list(range(5)), stock_runtime=dict(calendar=dict(path=str(original), sha256=sha256(calendar).hexdigest()),
                                                  ledger=str(db), grant="grant", scope="scope"))
    return row, db


def read(row, start, end):
    return datetime.fromtimestamp(priority._stock_read(row, start.timestamp(), end.timestamp()), timezone.utc)


def slot(db, day, state):
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO slots(id,day,fingerprint,owner,deadline,state) VALUES(?,?,?,?,?,?)",
                     (f"daily:2026-12-{day:02}:1600", f"2026-12-{day:02}", "fp", 1, 0, state))


@pytest.mark.parametrize(("start", "end", "expected"), [
    (kst(7, 17, 4), kst(7, 18), kst(7, 17, 4)),
    (kst(7, 17, 5), kst(7, 18), kst(7, 18)),
    (kst(8, 16), kst(8, 18), kst(8, 17)),
    (kst(8, 15), kst(8, 16), kst(8, 16)),
    (kst(25, 16), kst(25, 18), kst(25, 18)),
])
def test_due_and_grace(runtime, start, end, expected):
    assert read(runtime[0], start, end) == expected


def test_finished_daily_releases_at_1804(runtime):
    row, db = runtime
    slot(db, 8, "COMPLETE")
    assert read(row, kst(8, 18, 4), kst(8, 20)) == kst(8, 20)


def test_45_minute_grace_requires_matching_ledger_and_idle(runtime):
    row, db = runtime
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE grant_state SET config=?", (json.dumps({"start_lag_seconds": 2700}),))
    with pytest.raises(ValueError, match="stock_schedule_grace_changed"):
        read(row, kst(15, 17, 44), kst(15, 19))
    row["reservation_seconds"] = 2700
    assert read(row, kst(15, 17, 44), kst(15, 19)) == kst(15, 17, 44)
    assert read(row, kst(15, 17, 45), kst(15, 19)) == kst(15, 19)
    slot(db, 15, "RUNNING")
    assert read(row, kst(15, 18), kst(15, 19)) == kst(15, 18)


def test_last_trading_day_pending_and_terminal(runtime):
    row, db = runtime
    slot(db, 11, "COMPLETE")
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO chains VALUES ('2026-12-11', '2026-12-07', 0, 0, 'LAST',"
                     " '{}','a','b','WAITING_DAILY',NULL,NULL)")
    for state in ("WAITING_DAILY", "ADMITTED", "COMPLETE"):
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE chains SET top_state=?", (state,))
        assert read(row, kst(11, 19, 47), kst(11, 21)) == (
            kst(11, 21) if state == "COMPLETE" else kst(11, 19, 47))


def test_unresolved_send_after_deadline_and_old_stop(runtime):
    row, db = runtime
    slot(db, 7, "STOP")
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE grant_state SET stopped=1")
        conn.execute("INSERT INTO charges VALUES(1,'daily:2026-12-07:1600','2026-12-07',1,'rest','test',0,1,NULL)")
    assert read(row, kst(8, 21), kst(8, 22)) == kst(8, 21)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE charges SET outcome='HTTP_200'")
    assert read(row, kst(8, 21), kst(8, 22)) == kst(8, 22)


def test_busy_or_unproven_defers_without_writes(runtime, monkeypatch):
    row, db = runtime
    row["stock_runtime"].update(python="/usr/bin/false", stock_source="/stock", ohlcv_source="/ohlcv")
    before = db.read_bytes()
    monkeypatch.setattr(priority.subprocess, "run", lambda *a, **kw: type("Reply", (), {
        "stdout": '{"deny":"BATCH_OS_LOCK_BUSY_NO_SEND"}',
    })())
    assert priority.protected_boundary({"protected_calendar":[row]}, starts=kst(7, 21), ends=kst(7, 22)) == kst(7, 21)
    assert db.read_bytes() == before


@pytest.mark.parametrize("hour,minute", [(21, 30), (22, 30)])
def test_existing_us_preopen_still_caps_gap(runtime, monkeypatch, hour, minute):
    row, _ = runtime
    preopen = dict(kind="preopen", market="us", hour=hour, minute=minute, reservation_seconds=1800,
                   timezone="Asia/Seoul", weekdays=list(range(5)))
    monkeypatch.setattr(priority, "_session", lambda row, trigger: trigger.date())
    monkeypatch.setattr(priority, "_stock_boundary", lambda row, starts, ends: read(row, starts, ends))
    end = priority.protected_boundary({"protected_calendar":[row, preopen]}, starts=kst(7, 21), ends=kst(7, 23))
    assert end == kst(7, hour, minute)
