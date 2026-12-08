"""Portable regression of the exact schedule reader's OS flock handoff.

The child runs research_schedule_priority.py itself in a real subprocess.
Stock calendar/ledger/Lane modules are small local fixtures because their full
installed sources are not part of the Chat source handoff. They do not prove
Mac's installed Stock helper, authority or production Consumer wiring.
"""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from app.services import research_schedule_priority as priority


KST = timezone(timedelta(hours=9))


def at(hour, minute=0):
    return datetime(2026, 12, 8, hour, minute, tzinfo=KST)


@contextmanager
def acquired(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def available(path):
    try:
        with acquired(path):
            return True
    except BlockingIOError:
        return False


@pytest.fixture
def fixture(tmp_path):
    root = tmp_path.resolve()
    stock, ohlcv = root / 'stock', root / 'ohlcv'
    modules = {
        'stock_screener/__init__.py': '', 'stock_screener/kiwoom/__init__.py': '',
        'stock_screener/kiwoom/batch_lock.py': '''import fcntl,os
from .batch_budget import BatchAbort

def check_batch_lock(path, fd):
    a,b=os.stat(path,follow_symlinks=False),os.fstat(fd)
    if (a.st_dev,a.st_ino)!=(b.st_dev,b.st_ino): raise ValueError('fixture_wrong_inode')
    try: fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError as e: raise BatchAbort('BATCH_OS_LOCK_BUSY_NO_SEND') from e
''',
        'stock_screener/kiwoom/batch_budget.py': '''from datetime import datetime,timedelta,timezone
class BatchAbort(ValueError): pass

def kst(ts): return datetime.fromtimestamp(ts,timezone(timedelta(hours=9)))
def _private(path):
    if path.stat().st_mode & 0o077: raise ValueError('fixture_permissions')
class BatchLedger:
    def __init__(self,*args): pass
    def _check_unresolved(self,db,today):
        if db.execute('SELECT 1 FROM charges WHERE outcome IS NULL').fetchone():
            raise BatchAbort('UNRESOLVED_FINANCIAL_SEND_NO_RESTART')
''',
        'stock_screener/kiwoom/trading_calendar.py': '''from datetime import datetime
from types import SimpleNamespace

def _unique(pairs):
    out=dict(pairs)
    if len(out)!=len(pairs): raise ValueError('fixture_duplicate')
    return out

def plan(calendar,at,digest,daily_trigger):
    day=at.date()
    return SimpleNamespace(status='CLOSED' if day.isoformat() in calendar['closed'] else 'OPEN',
        due=datetime.combine(day,daily_trigger,at.tzinfo).timestamp(),daily_id='daily:'+day.isoformat()+':1600')
'''.replace('day=at.date()', 'from .batch_budget import kst\n    at=kst(at)\n    day=at.date()'),
        'stock_screener/kiwoom/scheduled_batch.py': 'from pathlib import Path\nLEASE=Path('+repr(str(root/'stock.lock'))+')\n',
    }
    for name, body in modules.items():
        path=stock/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text(body)
    for name, body in {
        'app/__init__.py':'', 'app/services/__init__.py':'',
        'app/services/kiwoom_global_lane.py':'''import fcntl,json,os
from pathlib import Path
DEFAULT_ROOT=Path(ROOT)
def _read(path): return json.loads(path.read_text())
class GlobalKiwoomLane:
    def __init__(self,root):
        self.root=root
        self.activation=_read(root/'loaded_activation.json')
    def _open(self):return os.open(self.root/'lane.lock',os.O_RDONLY)
    def _try_lock(self,fd):
        try: fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);return True
        except BlockingIOError:return False
    def _state(self):raise AssertionError('read-only probe must not write STOP')
'''.replace('Path(ROOT)','Path('+repr(str(root))+')'),
    }.items():
        path=ohlcv/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text(body)
    lock=root/'stock.lock';lock.touch(mode=0o600)
    lane=root/'lane.lock';lane.touch(mode=0o600)
    activation=dict(protocol='fixture',generation='one',boot_identity='boot')
    for name,value in [('loaded_activation.json',activation),('activation.json',activation),
                       ('state.json',dict(activation,halted=False,in_flight=False))]:
        (root/name).write_text(json.dumps(value))
    calendar=root/'calendar.json';calendar.write_text(json.dumps({'closed':[]}))
    db=root/'batch.sqlite';db.touch(mode=0o600)
    with sqlite3.connect(db) as conn:
        conn.executescript('''CREATE TABLE grant_state(id,scope,grant_id,config);
            CREATE TABLE slots(id,state);CREATE TABLE chains(day,top_state);CREATE TABLE charges(outcome);''')
        conn.execute('INSERT INTO grant_state VALUES(1,?,?,?)',('scope','grant',json.dumps({'start_lag_seconds':300})))
    row=dict(kind='stock_screener',hour=17,minute=0,reservation_seconds=300,
        timezone='Asia/Seoul',weekdays=list(range(5)),stock_runtime=dict(
        python=sys.executable,stock_source=str(stock),ohlcv_source=str(ohlcv),
        calendar=dict(path=str(calendar),sha256=sha256(calendar.read_bytes()).hexdigest()),
        ledger=str(db),scope='scope',grant='grant'))
    return root,lock,lane,db,row


def boundary(fixture,start=None,end=None):
    return priority.protected_boundary({'protected_calendar':[fixture[-1]]},
        starts=start or at(10),ends=end or at(11))


def test_reproduces_self_collision_then_inherits_same_flock(fixture):
    _,lock,_,db,_=fixture
    before=db.read_bytes()
    assert boundary(fixture)==at(11)
    with acquired(lock) as fd:
        # A new OFD in the child conflicts even though this is the same job.
        assert boundary(fixture)==at(10)
        with priority.owned_stock_schedule_lock(lock,fd):
            assert boundary(fixture)==at(11)
            assert not available(lock)
            assert boundary(fixture)==at(11)  # repeated final dispatch checks
        os.fstat(fd)
        assert not available(lock)  # child and binding did not unlock parent
        assert priority._owned_stock_fd() is None
    assert available(lock)
    assert db.read_bytes()==before


def test_external_lock_cannot_be_claimed_through_different_description(fixture):
    _,lock,_,_,_=fixture
    with acquired(lock):
        other=os.open(lock,os.O_RDONLY)
        try:
            with pytest.raises(BlockingIOError):
                with priority.owned_stock_schedule_lock(lock,other):
                    pytest.fail('external flock must remain exclusive')
            assert boundary(fixture)==at(10)
        finally:
            os.close(other)
    assert boundary(fixture)==at(11)


def test_wrong_named_file_is_denied_by_child(fixture):
    root,lock,_,_,_=fixture
    other=root/'other.lock';other.touch(mode=0o600)
    with acquired(other) as fd:
        with pytest.raises(ValueError,match='stock_schedule_lock_identity_unverified'):
            with priority.owned_stock_schedule_lock(lock,fd):pass
        with priority.owned_stock_schedule_lock(other,fd):
            assert boundary(fixture)==at(10)
            assert available(lock)
            assert not available(other)


def test_replaced_inode_does_not_fall_back_to_new_lock(fixture):
    root,lock,_,_,_=fixture
    with acquired(lock) as fd:
        with priority.owned_stock_schedule_lock(lock,fd):
            old=root/'old.lock';lock.rename(old);lock.touch(mode=0o600)
            assert boundary(fixture)==at(10)
            assert available(lock)
            assert not available(old)
        assert not available(old)
    assert available(old)


def test_invalid_fd_symlink_and_nested_scope_are_rejected(fixture):
    root,lock,_,_,_=fixture
    fd=os.open(lock,os.O_RDONLY);os.close(fd)
    with pytest.raises(ValueError,match='identity_unverified'):
        with priority.owned_stock_schedule_lock(lock,fd):pass
    alias=root/'alias';alias.symlink_to(lock)
    with acquired(lock) as fd:
        with pytest.raises(ValueError,match='identity_unverified'):
            with priority.owned_stock_schedule_lock(alias,fd):pass
        with priority.owned_stock_schedule_lock(lock,fd):
            with pytest.raises(ValueError,match='binding_nested'):
                with priority.owned_stock_schedule_lock(lock,fd):pass
            assert boundary(fixture)==at(11)
    assert priority._owned_stock_fd() is None


def test_exception_unbinds_without_releasing_callers_flock(fixture):
    _,lock,_,_,_=fixture
    with acquired(lock) as fd:
        with pytest.raises(RuntimeError,match='fixture'):
            with priority.owned_stock_schedule_lock(lock,fd):
                raise RuntimeError('fixture')
        assert priority._owned_stock_fd() is None
        assert not available(lock)
    assert available(lock)


def test_duplicate_keeps_description_until_bound_scope_ends(fixture):
    # Proves descriptor-number reuse cannot make the child borrow another file.
    _,lock,_,_,_=fixture
    fd=os.open(lock,os.O_RDONLY)
    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    with priority.owned_stock_schedule_lock(lock,fd):
        os.close(fd)
        assert boundary(fixture)==at(11)
        assert not available(lock)
    assert available(lock)


@pytest.mark.parametrize('change',[{'halted':True},{'in_flight':True},{'generation':'stale'},{'boot_identity':'other'}])
def test_owned_flock_does_not_skip_lane_checks(fixture,change):
    root,lock,lane,db,_=fixture
    path=root/'state.json';state=json.loads(path.read_text());state.update(change);path.write_text(json.dumps(state))
    before=path.read_bytes()
    with acquired(lock) as fd:
        with priority.owned_stock_schedule_lock(lock,fd):
            assert boundary(fixture)==at(10)
            assert available(lane)  # child closed only its lane probe
    assert path.read_bytes()==before and available(lock)


def test_activation_change_and_external_lane_busy_still_defer(fixture):
    root,lock,lane,_,_=fixture
    path=root/'activation.json';original=path.read_bytes();path.write_text(json.dumps({'generation':'other'}))
    with acquired(lock) as fd:
        with priority.owned_stock_schedule_lock(lock,fd):
            assert boundary(fixture)==at(10)
            path.write_bytes(original)
            with acquired(lane):
                assert boundary(fixture)==at(10)
            assert boundary(fixture)==at(11)


@pytest.mark.parametrize('sql',["INSERT INTO slots VALUES('daily:test','RUNNING')",
    "INSERT INTO chains VALUES('2026-12-08','WAITING_DAILY')",
    "INSERT INTO chains VALUES('2026-12-08','ADMITTED')",
    "INSERT INTO charges VALUES(NULL)"])
def test_owned_flock_does_not_skip_batch_or_unresolved_checks(fixture,sql):
    _,lock,_,db,_=fixture
    with sqlite3.connect(db) as conn:conn.execute(sql)
    before=db.read_bytes()
    with acquired(lock) as fd:
        with priority.owned_stock_schedule_lock(lock,fd):
            assert boundary(fixture)==at(10)
    assert db.read_bytes()==before and available(lock)


@pytest.mark.parametrize('start,end,expected',[(at(16,59),at(18),at(17)),
    (at(17),at(18),at(17)),(at(17,4),at(18),at(17,4)),(at(17,5),at(18),at(18))])
def test_existing_1700_admission_protection_unchanged(fixture,start,end,expected):
    _,lock,_,_,_=fixture
    assert boundary(fixture,start,end)==expected
    with acquired(lock) as fd:
        with priority.owned_stock_schedule_lock(lock,fd):
            assert boundary(fixture,start,end)==expected


def test_raw_child_rejects_invalid_descriptor_not_fallback(fixture):
    row=fixture[-1]
    command=[sys.executable,'-IB',str(Path(priority.__file__).resolve()),'--stock-window-read','--held-stock-fd','0']
    reply=subprocess.run(command,input=json.dumps([row,at(10).timestamp(),at(11).timestamp()]),
        capture_output=True,text=True,check=True)
    assert json.loads(reply.stdout)=={'deny':'stock_schedule_lock_identity_unverified'}
