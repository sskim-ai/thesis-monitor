"""Disposable membership, current and prior regular evidence. No remote actions."""
import asyncio
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import sqlite3

from mcp.types import CallToolRequestParams
import pytest
from sqlmodel import Session, create_engine, SQLModel

from app.models.security import SecurityMaster
from app.models.thesis import InvestmentThesis
from app.models.watchlist import WatchlistItem
from app.services import monitoring_inventory as inv
from app.services.monitoring_regular_evidence import CONTRACT, evidence
from app.services.monitoring_regular_status import _expected
from app.services.readonly_schema_startup import readonly_connection
from app.services.unified_run_artifacts import durable_json
from app.services.unified_snapshot_contract import digest
from app.stock_chart_research_mcp import INVENTORY, create_server
from tests.test_monitoring_management import owned

DAY = date(2026, 12, 15)
NOW = datetime.fromisoformat('2026-12-16T19:02:18+09:00')
OLD = datetime(2026, 10, 2, tzinfo=timezone.utc)
CUTOFF = datetime.fromisoformat('2026-12-15T23:29:40+00:00')


@pytest.fixture
def clock(monkeypatch, tmp_path):
    class At(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)
    monkeypatch.setattr(inv, 'datetime', At)
    monkeypatch.setattr(inv, 'SHORTLIST', tmp_path / 'not-provided')


def seed(path, *, start=OLD, thesis=OLD, state='ACTIVE', first=None, sid='S1'):
    engine = create_engine(f'sqlite:///{path}')
    SQLModel.metadata.create_all(engine, tables=[m.__table__ for m in (SecurityMaster, InvestmentThesis, WatchlistItem)])
    with Session(engine) as s:
        s.add(WatchlistItem(ticker='ABC', company_name='Example', exchange='NYSE', activated_at=start,
            active=state == 'ACTIVE', monitoring_requested=state == 'ACTIVE', onboarding_state=state,
            first_eligible_session=first, production_eligible=False, onboarding_readiness=json.dumps(
                dict(blocking_requirements=['DECISION_READINESS']))))
        s.add(SecurityMaster(ticker='ABC', canonical_company_id='C1', canonical_security_id=sid,
                            company_name='Example', exchange='NYSE', country='US'))
        if thesis:
            s.add(InvestmentThesis(ticker='ABC', version=2, core_thesis='PRIVATE', created_at=thesis))
        s.commit()
    engine.dispose()


def put(root, day=DAY, *, status='COMPLETE', state='COMPLETE', backfill=False):
    folder = root / f'us-{day}'
    folder.mkdir(exist_ok=True)
    durable_json(folder / 'intent.json', dict(session=str(day), market='us', basis='LOCAL_OPERATOR_SCHEDULED_NO_SEND'))
    if state == 'IN_PROGRESS':
        return folder
    durable_json(folder / 'terminal.json', dict(status=state))
    generation = f'local-us-{day}'
    attempt = dict(status=state, cycle=generation)
    if backfill:
        tag = 'us-20261216-abcd0001'
        generation += f'-once-{tag}'
        once = root / 'one-shot' / '2026-12-16' / tag
        durable_json(once / 'intent.json', dict(session=str(day), market='us', one_shot_tag=tag))
        durable_json(once / 'terminal.json', dict(status='COMPLETE'))
    row = dict(security_id='S1', exchange='NYSE', country='US', status=status)
    if status == 'COMPLETE':
        row.update(decision=dict(overall='BUY', economic_attractiveness='SUPPORTIVE', new_buyer='WAIT', holder='HOLD'))
    if status == 'UNKNOWN_LIMIT':
        row.update(limitation=dict(reason='STALE', age_days=168, cadence_days=160))
    selected = dict(kind='REGULAR_BACKFILL' if backfill else 'REGULAR', status='COMPLETE',
        generation=generation + '-consumer', cutoff=(CUTOFF - (DAY-day)).isoformat(),
        completed_at=(CUTOFF - (DAY-day) + timedelta(hours=1)).isoformat(), messages_sha256='a'*64,
        rows={'ABC': row} if status else {})
    payload = dict(market='us', session=str(day), contract=CONTRACT, attempt=attempt,
        selected=selected if state != 'FAILED' or backfill else None, evidence=evidence(root, 'us', day))
    durable_json(root / f'monitoring-us-{day}.json', dict(payload=payload, sha256=digest(payload)))
    return folder


def read(root, view='ALL'):
    return inv.monitoring_inventory({}, root / 'test.db', view=view, regular_roots={'US': root})


def test_calendar():
    for market, d in [('kr', 16), ('us', 15)]:
        assert _expected(market, NOW)[0] == DAY.replace(day=d)
    assert _expected('kr', NOW.replace(hour=15))[0] == DAY
    assert _expected('us', NOW.replace(hour=7))[0] == DAY.replace(day=14)


@pytest.mark.parametrize('kwargs, state', [
    ({'start': NOW}, 'AWAITING_NEW_BASE'), ({'thesis': NOW}, 'AWAITING_NEW_BASE'),
    ({'first': date(2026, 12, 17)}, 'AWAITING_NEW_BASE'), ({'thesis': None}, 'BASIS_UNVERIFIED'),
    ({'start': None}, 'BASIS_UNVERIFIED'), ({'state': 'INACTIVE'}, 'HISTORY_ONLY'),
    ({'state': 'PAUSED'}, 'HISTORY_ONLY'), ({'sid': 'RELISTED'}, 'NO_CURRENT_DECISION')])
def test_no_stale_decision(tmp_path, clock, kwargs, state):
    seed(tmp_path / 'test.db', **kwargs)
    put(tmp_path)
    item = read(tmp_path)['items'][0]
    data = item['regular']
    assert data['applicability'] == state and data['decision'] is None
    assert bool(data['last_accepted']) == ('sid' not in kwargs)
    if state == 'HISTORY_ONLY':
        assert item['membership_status'] == kwargs['state']
        assert read(tmp_path, 'ACTIVE')['counts']['operating_active'] == 0


@pytest.mark.parametrize('mode', ['FAILED', 'IN_PROGRESS', 'UNKNOWN_LIMIT', 'MISSING',
                                  'NOT_INCLUDED', 'DRIFT', 'CORRUPT', 'SYMLINK'])
def test_latest_attempt_and_historical_reference(tmp_path, clock, mode):
    seed(tmp_path / 'test.db')
    prior = DAY - timedelta(days=1)
    put(tmp_path, prior)
    if mode != 'MISSING':
        folder = put(tmp_path, state=mode if mode in ('FAILED', 'IN_PROGRESS') else 'COMPLETE',
                     status=None if mode == 'NOT_INCLUDED' else mode)
        if mode == 'DRIFT':
            (folder / 'terminal.json').write_text('{}')
        if mode in ('CORRUPT', 'SYMLINK'):
            path = tmp_path / f'monitoring-us-{DAY}.json'
            path.unlink()
            if mode == 'SYMLINK':
                path.symlink_to(tmp_path / f'monitoring-us-{prior}.json')
            else:
                path.write_text('{')
    out = read(tmp_path, 'ACTIVE')
    assert out['status'] == 'PARTIAL' and out['view_status'] == 'READY'
    info, data = out['regular_by_market']['US'], out['items'][0]['regular']
    assert data['decision'] is None and data['last_accepted']['session'] == str(prior)
    if mode in ('DRIFT', 'CORRUPT', 'SYMLINK'):
        assert info['attempt']['status'] == 'UNVERIFIED'
    elif mode in ('UNKNOWN_LIMIT', 'NOT_INCLUDED'):
        assert data['selected_status'] == mode
        if mode == 'UNKNOWN_LIMIT':
            assert data['limitation']['age_days'] == 168
    else:
        assert info['attempt']['status'] == mode and data['scheduled_status'] == 'UNCONFIRMED'


def test_same_session_backfill(tmp_path, clock):
    seed(tmp_path / 'test.db')
    put(tmp_path, state='FAILED', backfill=True)
    result = read(tmp_path)
    info = result['regular_by_market']['US']
    assert info['attempt']['status'] == 'FAILED' and info['selected']['kind'] == 'REGULAR_BACKFILL'
    data = result['items'][0]['regular']
    assert data['scheduled_status'] == 'UNCONFIRMED' and data['decision']['new_buyer'] == 'WAIT'
    next((tmp_path / 'one-shot').rglob('terminal.json')).unlink()
    assert read(tmp_path)['items'][0]['regular']['decision'] is None


def test_sql_boundary_and_protected_view(tmp_path, clock):
    db = tmp_path / 'test.db'
    seed(db)
    c = readonly_connection(f'sqlite:///{db}', read_columns={('investmentthesis', 'created_at')})
    assert c.execute('select created_at from investmentthesis').fetchone()
    for sql in ('select core_thesis from investmentthesis', 'delete from investmentthesis'):
        with pytest.raises(sqlite3.DatabaseError):
            c.execute(sql)
    c.close()
    absent = inv.monitoring_inventory(None, db, view='ACTIVE')
    assert absent['view_status'] == 'READY'
    assert absent['items'][0]['regular']['applicability'] == 'NOT_CONFIGURED'
    assert inv.monitoring_inventory(None, db, view='WATCH_CANDIDATES')['view_status'] == 'UNAVAILABLE'


def test_actual_mcp_tool(clock, owned):
    db, _, jobs, root = owned
    seed(db)
    put(root)
    archive = root / 'placeholder.zip'
    archive.write_bytes(b'not opened by inventory')
    private = root / 'private'
    private.mkdir(mode=0o700)
    server = create_server(private, archive=archive, archive_sha=sha256(archive.read_bytes()).hexdigest(),
        research_catalog=jobs.base, enable_ticker_research=True, jobs=jobs, inventory_database=db,
        regular_roots={'US': root})
    def call(**args):
        return asyncio.run(server.get_request_handler('tools/call').handler(None,
            CallToolRequestParams(name=INVENTORY, arguments=args)))
    before = sha256(db.read_bytes()).digest()
    assert call(regular_roots={'US': str(root)}).is_error
    reply = call(view='ACTIVE', ticker='ABC')
    assert not reply.is_error
    result = reply.structured_content
    assert 'PRIVATE' not in str(result) and str(root) not in str(result)
    assert result['counts']['active_by_market'] == {'KR': 0, 'US': 1}
    assert result['items'][0]['regular']['decision']['new_buyer'] == 'WAIT'
    assert sha256(db.read_bytes()).digest() == before


def test_registration_freeze_before_financial_cutoff(tmp_path, clock):
    seed(tmp_path / 'test.db', thesis=CUTOFF - timedelta(minutes=1))
    put(tmp_path)
    path = tmp_path / f'monitoring-us-{DAY}.json'
    data = json.loads(path.read_bytes())['payload']
    data['selected']['roster_captured_at'] = (CUTOFF - timedelta(minutes=10)).isoformat()
    durable_json(path, dict(payload=data, sha256=digest(data)))
    row = read(tmp_path)['items'][0]['regular']
    assert row['applicability'] == 'AWAITING_NEW_BASE' and not row['decision']


def test_new_thesis_then_failed_cycle(tmp_path, clock):
    seed(tmp_path / 'test.db', thesis=CUTOFF - timedelta(hours=3))
    put(tmp_path, DAY-timedelta(days=1))
    put(tmp_path, state='FAILED')
    result = read(tmp_path, 'ACTIVE')
    assert result['regular_by_market']['US']['attempt']['status'] == 'FAILED'
    assert result['items'][0]['regular']['applicability'] == 'AWAITING_NEW_BASE'


def test_research_only_does_not_create_regular_result(tmp_path, clock, monkeypatch):
    seed(tmp_path / 'test.db')
    put(tmp_path)
    accepted = dict(market='US', exchange='NASDAQ', research_status='RESEARCH_RESULT_READY',
                    research_reference='fixture', analysis_as_of=NOW.isoformat(), canonical_registration_source=True)
    monkeypatch.setattr(inv, '_accepted_research', lambda catalog: ({'NVDA': accepted}, 0))
    result = read(tmp_path, 'RESEARCH_READY')
    assert result['view_status'] == 'READY' and result['regular_by_market'] == {}
    assert result['items'][0]['category'] == 'RESEARCH_ACCEPTED_NOT_ACTIVE'
    assert 'regular' not in result['items'][0]
    assert read(tmp_path, 'ACTIVE')['counts']['returned_active_regular_status'] == {'COMPLETE': 1}


def test_single_view_unavailable_does_not_hide_other_memberships(tmp_path, clock):
    seed(tmp_path / 'test.db')
    out = inv.monitoring_inventory({}, tmp_path / 'test.db', view='ACTIVE', regular_roots={'US': tmp_path / 'missing'})
    assert out['view_status'] == 'READY' and out['regular_by_market']['US']['attempt']['status'] == 'UNAVAILABLE'
    assert out['counts']['operating_active'] == 1 and not out['items'][0]['regular']['decision']
