"""New symbols resolve from shared retained maps, not per-ticker engine policy."""
import asyncio
from datetime import datetime, timedelta, timezone
from html import escape
from io import BytesIO
import json
import socket
from types import SimpleNamespace
from zipfile import ZipFile

import httpx
import pytest

from app.services import exact_research_admission as exact
from app.services import prospective_class_c_owner as registration
from app.services.exact_research_source import (
    ExactResearchSourceRefusal, discover_identity, shared_identity_route,
)
from app.services.model_timeout_retry import ALL_MODEL_STAGE_ONE_RETRY_V1, roster_model_ceiling
from app.services.selected_run_lifecycle import SelectedRunLedger
from app.services.selected_source_context import freeze_exact_child
from app.services.selected_source_plan import SelectedConsumerPolicy, US_NIGHT_EXCLUDED
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import digest
from app.services.unified_source_policy import UnifiedSourcePolicy
from tests.rev8_source_fixtures import POLICY
from tests.test_exact_research_source import CAPS, NATIVE


def _pin(path, value, now):
    path.write_bytes(value if isinstance(value,bytes) else json.dumps(value).encode())
    return dict(path=str(path),sha256=sha256_bytes(path.read_bytes()),captured_at=now.isoformat())


def _scope(market, ticker):
    now=datetime.now(timezone.utc)
    scope=exact.ExactResearchScope(request_id='shared-'+market,ticker=ticker,market=market,
        exchange='KOSPI' if market=='kr' else 'NASDAQ',analysis_as_of=now+timedelta(seconds=10),
        starts_at=now-timedelta(seconds=1),ends_at=now+timedelta(minutes=25),
        approval_plan_sha256='a'*64,request_sha256='b'*64,configuration_sha256='c'*64,
        provider_caps=CAPS,max_http=sum(CAPS.values()),max_model_attempts=roster_model_ceiling([ticker]),
        identity_discovery=True,kiwoom_lane_start_sequence=0)
    approval=registration.record_backend_approval(registration.ApprovalDecision(
        event_id='shared-identity-'+market,approved=True,user_message_sha256=scope.approval_plan_sha256,
        subjects=(ticker,),effective_at=scope.starts_at,expires_at=scope.ends_at))
    return now,scope,approval


def _shared_kr(tmp_path,now,ticker):
    buffer=BytesIO()
    with ZipFile(buffer,'w') as archive:
        archive.writestr('CORPCODE.xml',f'<result><list><corp_code>00123456</corp_code>'
            f'<corp_name>Synthetic Shared Co</corp_name><stock_code>{ticker}</stock_code></list></result>')
    corp=_pin(tmp_path/'corp.zip',buffer.getvalue(),now)
    listed=_pin(tmp_path/'kr-listing.json',dict(contract='official-security-routing-catalog-v1',
        securities=[dict(ticker=ticker,exchange='KOSPI',country='KR',corp_code='00123456',
            canonical_security_id='KOSPI:'+ticker,security_type='common_stock',share_class=None,
            identity_quality='verified',identity_provider='official_exchange_identity',
            original_receipt_sha256='d'*64)]),now)
    return dict(contract='tm-shared-identity-routing-v1',kr=dict(dart_corp_code_map=corp,listing_catalog=listed))


def _shared_us(tmp_path,now,ticker):
    cik='0000001234'
    listed=_pin(tmp_path/'sec-tickers.json',dict(fields=['cik','name','ticker','exchange'],
        data=[[1234,'Synthetic Shared Co',ticker,'Nasdaq']]),now)
    root=tmp_path/'sec-submissions'
    root.mkdir(mode=0o700)
    content=dict(cik=1234,tickers=[ticker],exchanges=['Nasdaq'],filings={'recent':dict(
        form=['10-K'],filingDate=['2026-11-01'],accessionNumber=['0000001234-26-000001'],
        primaryDocument=['annual.htm'])})
    body=root/('CIK'+cik+'.json')
    body.write_bytes(json.dumps(content).encode())
    _pin(root/('CIK'+cik+'.receipt.json'),dict(provider='sec_edgar',status=200,
        request={'method':'GET','url':'https://data.sec.gov/submissions/CIK'+cik+'.json'},
        captured_at=now.isoformat(),raw_sha256=sha256_bytes(body.read_bytes())),now)
    return dict(contract='tm-shared-identity-routing-v1',us=dict(ticker_exchange_map=listed,submissions_root=str(root)))


@pytest.mark.parametrize(('market','ticker','direct_foreign'),
    [('kr','123456',False),('us','XACT',False),('us','NEWX',True)])
def test_shared_unregistered_symbol_routes_through_official_body_admission_and_source_plan(tmp_path,market,ticker,direct_foreign):
    now,scope,approval=_scope(market,ticker)
    routing=(_shared_kr if market=='kr' else _shared_us)(tmp_path,now,ticker)
    policy={'identity_routing':routing}
    calls=[]

    def respond(request):
        calls.append(str(request.url).split('?')[0])
        if market=='kr':
            return httpx.Response(200,json=dict(status='000',corp_cls='Y',stock_code=ticker,
                corp_code='00123456',corp_name='Synthetic Shared Co',stock_name='Synthetic Shared Co'))
        fields=dict(EntityCentralIndexKey='0000001234',DocumentType='10-K',
            EntityRegistrantName='Synthetic Shared Co',TradingSymbol=ticker,Security12bTitle='Common stock',
            SecurityExchangeName='Nasdaq')
        if direct_foreign:
            fields.update(EntityIncorporationStateCountryCode='Ireland', Security12bTitle='Registered Shares')
        html=''.join(f'<ix:nonNumeric name="dei:{key}" contextRef="identity">{value}</ix:nonNumeric>'
                     for key,value in fields.items())
        return httpx.Response(200,text=html)

    directory=tmp_path/'request'
    directory.mkdir()
    security,receipt=asyncio.run(discover_identity(scope,policy,approval=approval,directory=directory,
        settings=SimpleNamespace(opendart_api_key='synthetic',sec_user_agent='fixture@example.invalid'),
        inner=httpx.MockTransport(respond)))
    if direct_foreign:
        assert (security.issuer_type, security.security_type, security.share_class) == (
            'foreign_us_reporting', 'ordinary_shares', None)
    assert len(calls)==1
    assert not policy.get('identity_discovery')
    frozen=json.loads((directory/'identity-route.json').read_bytes())
    assert frozen['ticker']==ticker and frozen['route_sha256']==digest(frozen['route'])
    rules=UnifiedSourcePolicy(POLICY.allowed_providers | {'official_exchange_identity','sec_official_identity'})
    owner=exact.issue(approval=approval,scope=scope,security=security,official_receipt=receipt,
        source_generation='shared-'+market,policy=rules)
    ledger=SelectedRunLedger(path=tmp_path/'campaign.jsonl',approval=approval,master_id='shared-master-'+market,
        children={market:dict(generation='shared-'+market,subjects=[ticker])},provider_caps={},max_http=0,
        max_models=scope.max_model_attempts,database_identity=None,staged_markets=True,
        timeout_retry_market=market,b2_retry_policy=ALL_MODEL_STAGE_ONE_RETRY_V1,wallclock_seconds_max=1600,
        runtime_cap={'endpoints':{p:[{}] for p in CAPS}},plan_http_market=market,exact_research_owner=owner)
    try:
        result,compiler,_,seed=freeze_exact_child(research_owner=owner,policy=rules,code_sha='f'*40,
            native=NATIVE,native_owner_root=tmp_path,config_identities={p:digest(p) for p in CAPS},
            configured_kr_pages=20,listing_rows=[],kis_static_hashes={},
            completed_close_documentation={'path':'static/completed-close-documentation.json','sha256':'a'*64},
            master_id='shared-master-'+market,ohlcv_source_url='https://example.invalid/ohlcv',enabled=True,
            run_ledger=ledger,
            consumer_policy=SelectedConsumerPolicy(us_night=US_NIGHT_EXCLUDED) if market=='us' else None)
        assert compiler['stock'].subjects==(ticker,)
        assert set(seed['roles'])=={'security_identity'}
        assert result['plan']['purpose']==exact.PURPOSE
    finally:
        exact.close(owner)
        registration.revoke_approval(approval)


def test_shared_source_rejects_changed_retained_body_and_wrong_exchange(tmp_path):
    now,scope,approval=_scope('us','XACT')
    routing=_shared_us(tmp_path,now,'XACT')
    policy={'identity_routing':routing}
    shared_identity_route(scope,policy)
    root=tmp_path/'sec-submissions'
    (root/'CIK0000001234.json').write_text('{}')
    with pytest.raises(ValueError,match='provenance_mismatch'):
        shared_identity_route(scope,policy)
    registration.revoke_approval(approval)


def test_shared_source_rejects_unqualified_security_class_without_ticker_fallback(tmp_path):
    now,scope,approval=_scope('kr','123456')
    routing=_shared_kr(tmp_path,now,'123456')
    path=tmp_path/'kr-listing.json'
    raw=json.loads(path.read_bytes())
    raw['securities'][0]['security_type']=None
    routing['kr']['listing_catalog']=_pin(path,raw,now)
    with pytest.raises(ValueError,match='listing_basis_unqualified'):
        shared_identity_route(scope,{'identity_routing':routing})
    registration.revoke_approval(approval)


@pytest.mark.parametrize('title,split_context,kind,share_class,error', [
    ('Class A Common Stock', False, 'common_stock', 'Class A', None),
    ('Registered Shares', False, 'ordinary_shares', None, None),
    ('Class A Common Stock', True, None, None, 'official_direct_listing_context_unproven'),
    ('Subscription Receipts for Class A Common Stock', False, None, None,
     'official_security_type_not_supported'),
    ('Depositary Receipts for Common Stock', False, None, None,
     'official_security_type_not_supported'),
])
def test_foreign_direct_source_uses_complete_title_and_listing_context(
        tmp_path, monkeypatch, title, split_context, kind, share_class, error):
    """Exercise the real Source boundary with one synthetic, offline response."""
    def no_network(*_args, **_kwargs):
        raise AssertionError('real network is forbidden in this synthetic Source test')

    monkeypatch.setattr(socket.socket, 'connect', no_network)
    monkeypatch.setattr(socket.socket, 'connect_ex', no_network)
    monkeypatch.setattr(socket, 'getaddrinfo', no_network)
    ticker = 'NEWX'
    now, scope, approval = _scope('us', ticker)
    calls = []

    def facts(context, **values):
        return ''.join(f'<ix:nonNumeric name="dei:{key}" contextRef="{context}">'
                       f'{escape(value)}</ix:nonNumeric>' for key, value in values.items())

    raw = facts('issuer', EntityCentralIndexKey='0000001234', DocumentType='10-K',
                EntityRegistrantName='Synthetic Shared Co', EntityIncorporationStateCountryCode='Ireland')
    if split_context:
        raw += facts('symbol', TradingSymbol=ticker, SecurityExchangeName='Nasdaq')
        raw += facts('title', Security12bTitle=title, SecurityExchangeName='Nasdaq')
    else:
        raw += facts('listing', TradingSymbol=ticker, Security12bTitle=title, SecurityExchangeName='Nasdaq')

    def respond(request):
        calls.append(str(request.url))
        return httpx.Response(200, text=raw)

    try:
        policy = {'identity_routing': _shared_us(tmp_path, now, ticker)}
        directory = tmp_path / 'request'
        directory.mkdir()

        def run():
            return asyncio.run(discover_identity(scope, policy, approval=approval, directory=directory,
                settings=SimpleNamespace(sec_user_agent='fixture@example.invalid'),
                inner=httpx.MockTransport(respond)))

        if error:
            with pytest.raises(ExactResearchSourceRefusal,
                               match='^EXACT_RESEARCH_OFFICIAL_IDENTITY_UNQUALIFIED$') as raised:
                run()
            assert isinstance(raised.value.__cause__, ValueError)
            assert str(raised.value.__cause__) == error
        else:
            security, receipt = run()
            assert (security.ticker, security.cik, security.exchange) == (ticker, '0000001234', 'NASDAQ')
            assert (security.issuer_type, security.security_type, security.share_class) == (
                'foreign_us_reporting', kind, share_class)
            assert security.adr_identifier is None and security.adr_ratio is None
            assert receipt['identity_sha256'] == digest(security.model_dump(mode='json'))
        assert len(calls) == 1
    finally:
        registration.revoke_approval(approval)


@pytest.mark.parametrize('change', [dict(identity_provider='stock_reference'),
    dict(identity_quality='unknown'),dict(corp_code=None),dict(country='US')])
def test_detached_news_plan_requires_official_identity_shape(change):
    from app.models.security import SecurityMaster
    from app.services.unified_stock_event_input import make_read

    identity=dict(ticker='123456',country='KR',exchange='KOSPI',company_name='Synthetic Shared Co',
        canonical_company_id='DART:00123456',canonical_security_id='KOSPI:123456',corp_code='00123456',
        security_type='common_stock',issuer_type='krx',identity_quality='verified',
        identity_provider='official_exchange_identity')
    identity.update(change)
    security=SecurityMaster(**identity).model_dump(mode='json')
    with pytest.raises(ValueError,match='news_canonical_identity_required'):
        make_read(security=security,market='kr',run_id='synthetic-detached-news',lookback_days=5,
            security_records=[security])
