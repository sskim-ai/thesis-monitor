"""Synthetic normal Source branch through its shared campaign physical ledger."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from app.services import prospective_class_c_owner as registration
from app.services.canonical_source_replay import publication_inputs
from app.services.production_source_context import POLICY as SOURCE_POLICY
from app.services.regular_kis_night import (
    KIS_PROVIDER, KRX_PROVIDER, collect_regular_night, make_regular_night_plan, night_budget, night_source_policy,
    regular_night_endpoints, regular_night_slots,
)
from app.services.selected_run_lifecycle import SelectedRunLedger
from app.services.selected_source_plan import (
    KIS_NIGHT_REST, SelectedConsumerPolicy, build_stock_plan, compile_selected_plan, request_budget,
)
from app.services.selected_source_registration import capture_approved_markets, database_target
from app.services.unified_run_artifacts import durable_json
from app.services.unified_sealed_context import replay_night
from app.services.unified_snapshot_contract import digest
from app.services.unified_stock_acquisition import UNIVERSE
from app.services.unified_stock_event_input import make_read
from tests.test_c22ab_selected_source import compile_market
from tests.test_kis_night_collection import PRODUCT_CODES, PRODUCT_ISINS, TOKEN, master, sample
from tests.test_minimal_class_c_export import POLICY, database

AT = datetime.fromisoformat('2026-12-02T07:30:00+09:00')
SETTINGS = SimpleNamespace(kis_app_key=SecretStr('synthetic-application-key'),
    kis_app_secret=SecretStr('synthetic-secret-binding'), krx_open_api_key='synthetic-krx-key')


def compile_regular(market, folder, *, extra=None, code='TEST_SOURCE'):
    symbols = UNIVERSE[market]
    if extra:
        symbols += (extra,)
    identities, arguments = {}, None
    for ordinal, ticker in enumerate(symbols, 1):
        _, arguments, _ = compile_market(market, ticker)
        identity = dict(arguments['identities'][ticker], id=ordinal)
        if market=='us':
            identity['cik'] = str(10000+ordinal)
        else:
            identity['corp_code'] = str(10000000+ordinal)
        identities[ticker] = identity
    stock = build_stock_plan(market=market, identities=identities, at=AT, generation=code,
        code_sha='a'*40, counts={'adjusted_daily':1000,'adjusted_weekly':700,
                               'adjusted_monthly':300,'unadjusted_weekly_valuation':700})
    context = make_regular_night_plan(AT, settings=SETTINGS, kr_run_root=folder)
    context['chart']['evidence'] = 'SYNTHETIC'
    news = [make_read(security=s, market=market, run_id=stock.run_id, lookback_days=3,
        security_records=list(identities.values())) for s in identities.values()]
    args = dict(arguments, stock=stock, identities=identities, news_reads=news,
        valuation_market_types={t:'0' for t in identities} if market=='kr' else {},
        selected_consumer_policy=SelectedConsumerPolicy(us_night=KIS_NIGHT_REST), kis_night_rest=context)
    if market=='kr':
        args.update(include_kr_stock_flow=True, dart_business_report=True)
        from app.services.selected_kis_sources import build_plan
        kis = build_plan(generation=code, as_of=AT.isoformat(), static_hashes={},
            securities={t:dict(s,currency='KRW') for t,s in identities.items()}, plan_derived_http=True)
    else:
        kis = None
        _, issuer_args, _ = compile_market('kr', '000660')
        args.update(auxiliary_security=dict(issuer_args['identities']['000660'], exchange='KRX'),
                    auxiliary_identity_sha256=digest('SYNTHETIC_AUXILIARY'))
    return compile_selected_plan(compiler_args=args, kis_plan=kis), kis


@pytest.mark.parametrize('market,extra', [('kr','777777'), ('us','NEWX')])
def test_original_registered_scope_compiler_independent_of_stock_count(tmp_path, market, extra):
    base, kis = compile_regular(market, tmp_path)
    extended, enlarged_kis = compile_regular(market, tmp_path, extra=extra)
    inner = base['plan']
    source_slots = regular_night_slots(inner.kis_night_rest, at=AT)
    assert source_slots == regular_night_slots(extended['plan'].kis_night_rest, at=AT)
    assert list(source_slots.values()).count(KIS_PROVIDER) == 10
    assert list(source_slots.values()).count(KRX_PROVIDER) == 2
    assert not base['candidate']['night_query_dates']
    assert request_budget(base,kis)['providers'][KIS_PROVIDER] == request_budget(extended,enlarged_kis)['providers'][KIS_PROVIDER]
    assert request_budget(base,kis)['providers'][KRX_PROVIDER] == request_budget(extended,enlarged_kis)['providers'][KRX_PROVIDER]


def _ledger(tmp_path, compiled):
    plan = compiled['plan']
    permission = database(tmp_path, [(t, 'us') for t in UNIVERSE['us']])
    now = datetime.now(timezone.utc)
    approval = registration.record_backend_approval(registration.ApprovalDecision(
        event_id='KIS_NIGHT_SYNTHETIC_BOUNDARY', approved=True, user_message_sha256=digest('TEST'),
        effective_at=now-timedelta(seconds=1), expires_at=now+timedelta(minutes=5), subjects=permission.subjects))
    settings = SimpleNamespace(database_url='sqlite:///'+str(permission.database))
    path, device, inode = database_target(settings,runtime_directory=tmp_path)
    providers = request_budget(compiled)['providers']
    endpoints = {provider:[dict(endpoint='SYNTHETIC_DISABLED', host='wire.invalid', prefix='/', methods=['GET'])]
            for provider in providers}
    endpoints.update(regular_night_endpoints(krx_available=True))
    ledger = SelectedRunLedger(path=tmp_path/'campaign.jsonl', approval=approval, master_id='KIS_NIGHT_TEST_MASTER',
        children={'us':dict(generation=plan.generation_id, subjects=list(UNIVERSE['us']))},
        provider_caps={}, max_http=0, max_models=30, plan_http_market='us', staged_markets=True,
        database_identity=dict(path=str(path),device=device,inode=inode),
        runtime_cap=dict(endpoints=endpoints,market_subjects={'us':[]},
            stop_on_first_external_failure=True,optional_regular_kis_night=True))
    _, owners, _ = capture_approved_markets(settings=settings,runtime_directory=tmp_path,approval=approval,
        generations={'us':plan.generation_id},policy=POLICY,ledger=ledger,enabled=True,
        subject_limits={'us':len(plan.subjects)},priority_subjects={'us':plan.subjects})
    ledger.bind_source_plan('us',plan)
    return ledger, owners


def _krx_payload(label):
    day = label == '20261201'
    rows = []
    for product, isin in PRODUCT_ISINS.items():
        korean = '코스피200' if product=='KOSPI200' else '코스닥150'
        close = ('820.00' if day else '840.05') if product=='KOSPI200' else ('1250.00' if day else '1243.00')
        rows.append(dict(BAS_DD=label,PROD_NM=korean+' 선물',ISU_CD=isin,ISU_NM=korean+' F 202612',
            MKT_NM='정규' if day else '야간',TDD_CLSPRC=close,ACC_TRDVOL='123'))
    return {'OutBlock_1':rows}


@pytest.mark.parametrize('failure', [None, '429', 'provider200', 'timeout'])
def test_regular_source_physical_calls_replay_and_fallback(tmp_path, monkeypatch, failure):
    compiled, _ = compile_regular('us', tmp_path)
    plan = compiled['plan']
    folder = tmp_path/'source'
    folder.mkdir()
    ledger, owners = _ledger(tmp_path, compiled)
    sent = []
    now = AT+timedelta(seconds=1)
    def clock():
        return now

    def handler(request):
        nonlocal now
        now += timedelta(seconds=2)
        sent.append(request.url.path + '?' + str(request.url.params))
        if 'master' in request.url.path:
            return httpx.Response(200, content=master())
        if request.method == 'POST':
            return httpx.Response(200, content=TOKEN)
        if request.url.host == 'data-dbg.krx.co.kr':
            return httpx.Response(200, json=_krx_payload(request.url.params['basDd']))
        code = request.url.params['FID_INPUT_ISCD']
        if (request.url.params['FID_COND_MRKT_DIV_CODE'],request.url.params['FID_PERIOD_DIV_CODE'],code)==('CM','D','A06612'):
            if failure=='429':
                return httpx.Response(429, json={'rt_cd':'1'})
            if failure=='provider200':
                return httpx.Response(200, json={'rt_cd':'1'})
            if failure=='timeout':
                raise httpx.ReadTimeout('TEST')
        return httpx.Response(200,content=sample(next(k for k,v in PRODUCT_CODES.items() if v==code)))

    stop = AT+timedelta(minutes=5)
    value = asyncio.run(collect_regular_night(plan=plan,settings=SETTINGS,ledger=ledger,root=folder,
        inner=httpx.MockTransport(handler),guard=lambda:None,cutoff=stop,clock=clock))
    physical = ledger.state()['runtime']
    assert physical['total']==len(sent) <= 12
    assert not physical['pending'] and physical['first_external_failure'] is None
    assert ledger.state()['model_total'] == 0
    assert len(value['observations'])==2
    kospi = next(row for row in value['observations'] if row['product']=='KOSPI200')
    assert kospi['provider']=='kis' and kospi['value']==840.05
    if failure is None:
        assert physical['providers']=={KIS_PROVIDER:10} and value['krx_attempts']==[]
        assert kospi['change_pct'] is None
    else:
        assert physical['providers'][KRX_PROVIDER]==2
        kosdaq = next(row for row in value['observations'] if row['product']=='KOSDAQ150')
        assert kosdaq['provider']==KRX_PROVIDER and kosdaq['reference_price']==1250
        assert kospi['reference_price']==820
    if failure=='429':
        assert physical['providers'][KIS_PROVIDER]==4 and KIS_PROVIDER in physical['stopped_providers']
    if failure=='timeout':
        assert any(r['outcome']=='TRANSPORT_UNKNOWN' for r in physical['attempts'].values())
    stage = dict(status='CAPTURED_NOT_QUALIFIED',value=value)
    durable_json(folder/'phase-kis-night-rest.json',stage,exclusive=True)
    frozen = dict(scope='SELECTED_ORIGINAL_RESEARCH_V1',selected_market='us',generation_id=plan.generation_id,
        plan=plan.model_dump(mode='json'),frozen_at=AT.isoformat(),candidate=compiled['candidate'])
    phases = {'kis-night-rest':stage}
    for provider in ('fred','eia','ecos'):
        phase = dict(status='CAPTURED_NOT_QUALIFIED',value={})
        durable_json(folder/f'phase-{provider}.json',phase,exclusive=True)
        phases[provider] = phase
    completed = dict(completed_at=now.isoformat(),phases=phases,logical_results={})
    source = publication_inputs(folder,frozen,completed,night_source_policy(SOURCE_POLICY))
    restored = replay_night(**source['night'])
    assert restored['value']==value and restored['network_calls']==0
    durable_json(folder/'production-frozen-source-plan.json',frozen,exclusive=True)
    durable_json(folder/'acquisition-outcome.json',completed,exclusive=True)
    from scripts.regular_review_indexes import night_provenance
    index = night_provenance(tmp_path)
    assert index['value_sha256']==restored['value_sha256'] and len(index['sessions'])==2
    registration.revoke_prospective_owner(owners['us'])


def test_optional_slice_keeps_existing_worker_reserve_and_skips_all_egress(tmp_path):
    compiled, _ = compile_regular('us', tmp_path)
    current = AT+timedelta(minutes=7)
    cutoff, outcome = night_budget(AT,current,AT+timedelta(minutes=9),worker_reserve=154)
    assert cutoff < current and outcome == 'NO_OPTIONAL_TIME_KEEP_ELIGIBLE_ORIGINALS'
    assert night_budget(AT,current,AT+timedelta(minutes=20),worker_reserve=154)[0] == current+timedelta(seconds=25)
    result = asyncio.run(collect_regular_night(plan=compiled['plan'],settings=SETTINGS,ledger=None,root=tmp_path/'source',
        inner=httpx.MockTransport(lambda _: pytest.fail('optional clock permits no dispatch')),
        guard=lambda:None,cutoff=cutoff,clock=lambda:current))
    assert result['observations']==[] and result['attempts']==[] and result['krx_attempts']==[]
