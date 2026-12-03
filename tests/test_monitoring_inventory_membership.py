from hashlib import sha256
import json

import pytest
from sqlmodel import SQLModel, Session, create_engine

from app.models.security import SecurityMaster
from app.models.watchlist import WatchlistItem
from app.services import monitoring_inventory as inventory
from app.services import monitoring_registration_preview as registration


@pytest.fixture
def shortlist(tmp_path, monkeypatch):
    path = tmp_path / 'shortlist.json'
    path.write_text(json.dumps(dict(as_of='2010-01-01', origin='fixture', items=[])))
    monkeypatch.setattr(inventory, 'SHORTLIST', path)


def test_inventory_membership_and_production_readiness_are_separate(tmp_path, shortlist):
    database = tmp_path / 'fixture.sqlite'
    engine = create_engine(f'sqlite:///{database}')
    # These are the reproduced flag combinations from C-01, in an isolated DB.
    monitoring_only = dict(active=True, monitoring_requested=True, onboarding_state='ACTIVE',
                           production_eligible=False, onboarding_readiness=json.dumps(dict(
                               monitoring_ready=True, blocking_requirements=['DECISION_READINESS'])))
    observed = {ticker: WatchlistItem(ticker=ticker, company_name='Fixture ' + ticker,
                    exchange='NYSE', **monitoring_only) for ticker in ('IBM', 'SKHY', 'SNDK', 'TSM')}
    rows = [*observed.values(),
            WatchlistItem(ticker='FULL', company_name='Eligible', exchange='NASDAQ'),
            WatchlistItem(ticker='MALFORMED', company_name='Missing reasons', exchange='NASDAQ',
                          production_eligible=False, onboarding_readiness='invalid JSON'),
            WatchlistItem(ticker='STALE', company_name='Conflicting enrollment', exchange='NYSE', active=False),
            WatchlistItem(ticker='OPTEDOUT', company_name='Opted out', exchange='NYSE', monitoring_requested=False),
            WatchlistItem(ticker='012340', company_name='Pending', exchange='KOSDAQ', active=False,
                          production_eligible=False, onboarding_state='PENDING_ONBOARDING')]
    try:
        SQLModel.metadata.create_all(engine, tables=[WatchlistItem.__table__, SecurityMaster.__table__])
        with Session(engine) as session:
            session.add_all(rows)
            session.commit()
    finally:
        engine.dispose()

    before = sha256(database.read_bytes()).hexdigest()
    result = inventory.monitoring_inventory({}, database)
    assert result['status'] == 'READY' and result['NO_SEND'] is True
    matching = {row['ticker']: row for row in result['items']}
    for ticker in observed:
        row = matching[ticker]
        assert row['category'] == row['operating_status'] == 'ACTIVE'
        assert row['registration_next_step'] == 'ALREADY_ACTIVE'
        assert row['production_eligible'] is False and row['registration_approved'] is False
        assert row['production_readiness'] == dict(status='NOT_ELIGIBLE', blocking_requirements=['DECISION_READINESS'])
    assert matching['FULL']['production_readiness'] == dict(status='ELIGIBLE', blocking_requirements=[])
    assert matching['MALFORMED']['production_readiness'] == dict(status='NOT_ELIGIBLE', blocking_requirements=[])
    assert matching['STALE']['operating_status'] == matching['OPTEDOUT']['operating_status'] == 'ACTIVE_FLAGS_CONFLICT'
    assert matching['STALE']['category'] == 'OPERATING_OTHER'
    assert matching['OPTEDOUT']['category'] == 'INACTIVE'
    assert matching['012340']['category'] == 'PENDING'
    active = inventory.monitoring_inventory({}, database, market='US', view='ACTIVE', limit=1)
    assert len(active['items']) == active['counts']['returned'] == 1
    assert active['counts']['matching'] == active['counts']['operating_active'] == 6
    assert active['counts']['operating_active_production_eligible'] == 1
    assert active['counts']['operating_active_not_production_eligible'] == 5
    assert sha256(database.read_bytes()).hexdigest() == before
    assert not database.with_name(database.name + '-journal').exists()


def test_unavailable_inventory_does_not_claim_active_membership_or_readiness(shortlist):
    result = inventory.monitoring_inventory({}, None, view='ACTIVE')
    assert result['status'] == 'OPERATING_DB_UNAVAILABLE'
    assert result['items'] == []
    assert result['counts']['operating_active'] is None
    assert result['counts']['operating_active_production_eligible'] is None
    assert result['counts']['operating_active_not_production_eligible'] is None


@pytest.mark.parametrize('requested,expected', [(True, 'ALREADY_ACTIVE'), (False, 'ALREADY_REGISTERED')])
def test_registration_duplicate_label_uses_enrollment_identity(monkeypatch, requested, expected):
    ticker = '012340'
    selection = dict(market='KR', exchange='KOSDAQ', ticker=ticker, request_id='fixture', action='REGISTER',
                     monitoring_thesis='Fixture thesis', triggers=['Fixture trigger'], research_reference='REF')
    identity = dict(ticker=ticker, exchange='KOSDAQ', country='KR', company_name='Fixture',
                    canonical_security_id='KOSDAQ:012340', corp_code='00999999')
    item = WatchlistItem(ticker=ticker, exchange='KOSDAQ', company_name='Fixture',
                         production_eligible=False, monitoring_requested=requested)
    monkeypatch.setattr(registration, '_saved_registration_identity', lambda *args: (identity, {}))
    monkeypatch.setattr(registration, '_snapshot', lambda *args: (dict(item=item, duplicate_check=True), {}))

    public, plan = registration.registration_plan(dict(registration_preview={ticker: 'fixture'}), selection)
    assert public['status'] == expected and public['executed'] is False
    assert plan is None
