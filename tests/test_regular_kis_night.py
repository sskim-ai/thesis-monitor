"""Synthetic normal Source branch through its shared campaign physical ledger."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from app.services import prospective_class_c_owner as registration
from app.services.canonical_source_replay import publication_inputs
from app.services.kis_night_collection import (
    NOT_DISPATCHED_APPROVAL_DENIED, NOT_DISPATCHED_DEADLINE, NOT_DISPATCHED_PROVIDER_STOP,
    kis_night_artifact_roots, prepare_kis_night,
)
from app.services.production_source_context import POLICY as SOURCE_POLICY, credential_binding
from app.services.regular_kis_night import (
    KIS_NIGHT_POLICY, KIS_PROVIDER, KRX_PROVIDER, collect_regular_night, make_regular_night_plan, night_budget,
    night_source_policy, regular_night_endpoints, regular_night_slots,
)
from app.services.selected_run_lifecycle import SelectedRunLedger
from app.services.research_artifact_budget import ResearchArtifactBudget, artifact_scope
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
from tests.test_kis_night_collection import FULL_SLOTS, PRODUCT_CODES, TOKEN, MockWire, collect, master, plan_at, sample
from tests.test_minimal_class_c_export import POLICY, database

AT = datetime.fromisoformat('2026-12-02T07:30:00+09:00')
SETTINGS = SimpleNamespace(kis_app_key=SecretStr('synthetic-application-key'),
    kis_app_secret=SecretStr('synthetic-secret-binding'), kis_kr_night_rest_enabled=True)


def compile_regular(market, folder, *, extra=None, code='TEST_SOURCE', settings=SETTINGS):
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
    context = make_regular_night_plan(AT, settings=settings, kr_run_root=folder)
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
    assert set(source_slots) == {'kis-night:master', 'kis-night:auth'} | {
        'kis-night:'+product+':'+period for product in PRODUCT_CODES for period in 'DWM'}
    assert set(source_slots.values()) == {KIS_PROVIDER}
    assert not base['candidate']['night_query_dates']
    assert request_budget(base,kis)['providers'][KIS_PROVIDER] == request_budget(extended,enlarged_kis)['providers'][KIS_PROVIDER]
    assert KRX_PROVIDER not in request_budget(base,kis)['providers']
    assert KRX_PROVIDER not in request_budget(extended,enlarged_kis)['providers']


@pytest.mark.parametrize('market', ['kr', 'us'])
def test_normal_credential_binding_keeps_other_required_credentials(market):
    keys = ('kiwoom_app_key', 'kiwoom_secret_key', 'sec_user_agent', 'opendart_api_key', 'fred_api_key',
        'eia_api_key', 'ecos_api_key', 'naver_client_id', 'naver_client_secret', 'finnhub_api_key')
    settings = SimpleNamespace(**{key: 'synthetic' for key in keys}, **vars(SETTINGS),
        krx_open_api_key=None, kis_secret_app_key=None)
    policy = SelectedConsumerPolicy(us_night=KIS_NIGHT_REST)
    result = credential_binding(settings, market, consumer_policy=policy)
    assert KRX_PROVIDER not in result
    assert {'kiwoom', 'opendart', 'ecos'} <= set(result)
    settings.ecos_api_key = None
    with pytest.raises(ValueError, match='production_source_credential_missing'):
        credential_binding(settings, market, consumer_policy=policy)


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
    endpoints.update(regular_night_endpoints())
    assert KRX_PROVIDER not in endpoints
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


@pytest.mark.parametrize('failure', [None, '429', 'provider200', 'timeout', 'body_timeout', 'weekly'])
def test_regular_source_physical_calls_and_replay_without_krx(tmp_path, monkeypatch, failure):
    def fail_if_krx(*args, **kwargs):
        pytest.fail('Normal KIS night reached KRX inputs')
    monkeypatch.setattr('app.services.regular_kis_night.read_retained_krx_night_partition', fail_if_krx)
    compiled, _ = compile_regular('us', tmp_path)
    plan = compiled['plan']
    run = tmp_path/'regular-run'
    folder = run/'source'
    folder.mkdir(parents=True)
    ledger, owners = _ledger(run, compiled)
    sent = []
    now = AT+timedelta(seconds=1)
    def clock():
        return now

    class InterruptedBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{'
            raise httpx.ReadTimeout('TEST')

    def handler(request):
        nonlocal now
        now += timedelta(seconds=2)
        sent.append(request.url.path + '?' + str(request.url.params))
        if 'master' in request.url.path:
            return httpx.Response(200, content=master())
        if request.method == 'POST':
            return httpx.Response(200, content=TOKEN)
        assert request.url.params['FID_COND_MRKT_DIV_CODE'] == 'CM'
        code = request.url.params['FID_INPUT_ISCD']
        if failure == 'weekly' and code == PRODUCT_CODES['KOSDAQ150'] and request.url.params['FID_PERIOD_DIV_CODE'] == 'W':
            return httpx.Response(200, json={'rt_cd':'1'})
        if (request.url.params['FID_COND_MRKT_DIV_CODE'],request.url.params['FID_PERIOD_DIV_CODE'],code)==('CM','D','A06612'):
            if failure=='429':
                return httpx.Response(429, json={'rt_cd':'1'})
            if failure=='provider200':
                return httpx.Response(200, json={'rt_cd':'1'})
            if failure=='timeout':
                raise httpx.ReadTimeout('TEST')
            if failure == 'body_timeout':
                return httpx.Response(200, stream=InterruptedBody())
        product = next(k for k,v in PRODUCT_CODES.items() if v==code)
        payload = json.loads(sample(product))
        if request.url.params['FID_PERIOD_DIV_CODE'] == 'D':
            prior_close = '813.90' if product == 'KOSPI200' else '1266.00'
            payload['output2'].extend(json.loads(sample(product, '20261130', close=prior_close))['output2'])
        return httpx.Response(200, json=payload)

    stop = AT+timedelta(minutes=5)
    cache = Path(plan.kis_night_rest['cache_directory'])
    monkeypatch.setattr('app.services.research_artifact_budget.os.statvfs',
                        lambda _: SimpleNamespace(f_bavail=20 * 1024**3, f_frsize=1))
    artifacts = ResearchArtifactBudget(roots=kis_night_artifact_roots({run: 'source'}, cache))
    with artifact_scope(artifacts):
        value = asyncio.run(collect_regular_night(plan=plan,settings=SETTINGS,ledger=ledger,root=folder,
            inner=httpx.MockTransport(handler),guard=lambda:None,cutoff=stop,clock=clock))
    assert artifacts.measure()['source'] > sum(p.stat().st_size for p in cache.rglob('*') if p.is_file()) > 0
    physical = ledger.state()['runtime']
    assert physical['total']==len(sent) <= 8
    assert value['physical_http'] == len(value['attempts']) == len(sent)
    assert not physical['pending'] and physical['first_external_failure'] is None
    assert ledger.state()['model_total'] == 0
    assert value['kis_night_policy'] == KIS_NIGHT_POLICY
    assert value['krx_attempts'] == value['original_krx_receipts'] == []
    assert set(physical['providers']) == {KIS_PROVIDER}
    assert len(value['observations']) == (2 if failure in {None, 'weekly'} else 1)
    kospi = next(row for row in value['observations'] if row['product']=='KOSPI200')
    assert kospi['provider']=='kis' and kospi['value']==840.05
    assert kospi['reference_session'] == 'NIGHT' and kospi['reference_price'] == 813.90
    assert kospi['change_pct'] == pytest.approx(3.21, abs=.005)
    if failure in {None, 'weekly'}:
        assert physical['providers']=={KIS_PROVIDER:8}
        kosdaq = next(row for row in value['observations'] if row['product']=='KOSDAQ150')
        assert kosdaq['provider']=='kis' and kosdaq['reference_session']=='NIGHT'
        assert kosdaq['change_pct'] == pytest.approx(-1.82, abs=.005)
        assert set(kosdaq['night_periods']) == ({'D', 'M'} if failure == 'weekly' else {'D', 'W', 'M'})
    elif failure != '429':
        assert set(value['period_only']['KOSDAQ150']) == {'W', 'M'}
    if failure=='429':
        assert physical['providers'][KIS_PROVIDER]==4 and KIS_PROVIDER in physical['stopped_providers']
    if failure=='timeout':
        assert any(r['outcome']=='TRANSPORT_UNKNOWN' for r in physical['attempts'].values())
    if failure in {'timeout', 'body_timeout'}:
        timed_out, = [r for r in value['attempts'] if r.get('transport_error') == 'TIMEOUT']
        assert timed_out['slot'] == 'KOSDAQ150:D' and timed_out['status'] == 'TIMEOUT'
        assert timed_out['http_status'] == (200 if failure == 'body_timeout' else None)
        assert not any(r['slot'] == timed_out['slot'] for r in value['admissions'])
    stage = dict(status='CAPTURED_NOT_QUALIFIED',value=value)
    durable_json(folder/'phase-kis-night-rest.json',stage,exclusive=True)
    frozen = dict(scope='SELECTED_ORIGINAL_RESEARCH_V1',selected_market='us',generation_id=plan.generation_id,
        plan=plan.model_dump(mode='json'),frozen_at=AT.isoformat(),candidate=compiled['candidate'])
    phases = {'kis-night-rest':stage}
    for provider in ('fred','eia','ecos'):
        phase = dict(status='CAPTURED_NOT_QUALIFIED',value={})
        durable_json(folder/f'phase-{provider}.json',phase,exclusive=True)
        phases[provider] = phase
    completed = dict(completed_at=now.isoformat(),phases=phases,logical_results={},provider_attempts=len(sent))
    source = publication_inputs(folder,frozen,completed,night_source_policy(SOURCE_POLICY))
    restored = replay_night(**source['night'])
    assert restored['value']==value and restored['network_calls']==0
    durable_json(folder/'production-frozen-source-plan.json',frozen,exclusive=True)
    durable_json(folder/'acquisition-outcome.json',completed,exclusive=True)
    from scripts.regular_review_indexes import night_provenance
    index = night_provenance(run)
    assert index['value_sha256']==restored['value_sha256'] and len(index['sessions'])==len(value['observations'])
    assert index['physical_http'] == len(sent) and index['physical_accounting'] == value['physical_accounting']
    assert index['provider_policy'] == KIS_NIGHT_POLICY and index['period_only'] == value['period_only']
    first = next(row for row in index['sessions'] if row['product']=='KOSPI200')
    assert first['reference_session'] == 'NIGHT' and first['reference_price'] == kospi['reference_price']
    assert first['reference_night_proof']['source_sha256'] == kospi['night_periods']['D']['source_sha256']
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
    assert result['physical_http'] == 0
    assert all(result['coverage'][slot] == NOT_DISPATCHED_DEADLINE for slot in FULL_SLOTS)


@pytest.mark.parametrize('status', [401, 403, 429])
@pytest.mark.parametrize('cached', [False, True])
def test_regular_provider_stop_counts_only_actual_wire_and_keeps_frozen_cache(tmp_path, monkeypatch, status, cached):
    original = None
    if cached:
        cache = tmp_path / 'kis-night-cache'
        before = AT - timedelta(minutes=5)
        seed = MockWire(at=before, responses={'KOSPI200:D': (200, b'{"rt_cd":"1"}', 0)})
        saved = asyncio.run(collect(cache, seed, plan_at(cache, at=before)))
        original = next(row for row in saved['admissions'] if row['slot'] == 'KOSDAQ150:D')
        monkeypatch.setattr('app.services.regular_kis_night.prepare_kis_night',
                            lambda **options: prepare_kis_night(**options, evidence='SYNTHETIC'))
    compiled, _ = compile_regular('us', tmp_path)
    ledger, owners = _ledger(tmp_path, compiled)
    now = AT
    sent = []

    def transport(request):
        nonlocal now
        now += timedelta(seconds=2)
        if request.method == 'POST':
            sent.append('auth')
            return httpx.Response(200, content=TOKEN)
        if 'master' in request.url.path:
            sent.append('master')
            return httpx.Response(200, content=master())
        assert request.url.params['FID_COND_MRKT_DIV_CODE'] == 'CM'
        assert request.url.params['FID_INPUT_ISCD'] == PRODUCT_CODES['KOSPI200']
        assert request.url.params['FID_PERIOD_DIV_CODE'] == 'D'
        sent.append('KOSPI200:D')
        return httpx.Response(status, json={'rt_cd': '1'})

    source = tmp_path / 'source'
    try:
        value = asyncio.run(collect_regular_night(plan=compiled['plan'], settings=SETTINGS, ledger=ledger, root=source,
            inner=httpx.MockTransport(transport), guard=lambda: None, cutoff=AT+timedelta(minutes=5), clock=lambda: now))
        admission = json.loads((source / 'kis-night-rest' / 'admission.json').read_bytes())
        physical = ledger.state()['runtime']
        assert physical['total'] == sum(bool(row['transport_entered']) for row in physical['attempts'].values())
        assert value['physical_http'] == admission['physical_http'] == physical['total'] == (2 if cached else 3)
        assert [row['slot'] for row in admission['attempts']] == sent == (
            ['auth', 'KOSPI200:D'] if cached else ['master', 'auth', 'KOSPI200:D'])
        assert admission['attempts'][-1]['status'] == f'HTTP_{status}_PROVIDER_STOP'
        assert physical['first_external_failure'] is None and KIS_PROVIDER in physical['stopped_providers']
        if cached:
            reused = next(row for row in value['admissions'] if row['slot'] == 'KOSDAQ150:D')
            assert reused == dict(original, mode='REUSED_ORIGINAL')
            assert [(item['product'], item['value']) for item in value['observations']] == [('KOSDAQ150', 1243.0)]
            assert set(value['period_only']['KOSPI200']) == {'W', 'M'}
        else:
            assert value['observations'] == []
            assert all(value['coverage'][slot] == NOT_DISPATCHED_PROVIDER_STOP for slot in FULL_SLOTS[3:])
    finally:
        registration.revoke_prospective_owner(owners['us'])


def test_regular_pre_dispatch_approval_refusal_has_no_physical_receipt(tmp_path):
    compiled, _ = compile_regular('us', tmp_path)
    ledger, owners = _ledger(tmp_path, compiled)
    ledger.stop('SYNTHETIC_APPROVAL_STOP')
    try:
        value = asyncio.run(collect_regular_night(plan=compiled['plan'], settings=SETTINGS, ledger=ledger,
            root=tmp_path/'source', inner=httpx.MockTransport(lambda _: pytest.fail('stopped approval reached wire')),
            guard=lambda: None, cutoff=AT+timedelta(minutes=5), clock=lambda: AT))
        assert value['physical_http'] == ledger.state()['runtime']['total'] == 0
        assert value['attempts'] == []
        assert all(value['coverage'][slot] == NOT_DISPATCHED_APPROVAL_DENIED for slot in FULL_SLOTS)
    finally:
        registration.revoke_prospective_owner(owners['us'])


def test_disabled_live_flag_keeps_normal_policy_and_zero_provider_budget(tmp_path):
    settings = SimpleNamespace(**dict(vars(SETTINGS), kis_kr_night_rest_enabled=False))
    compiled, _ = compile_regular('us', tmp_path, settings=settings)
    plan = compiled['plan']
    assert regular_night_slots(plan.kis_night_rest, at=AT) == {}
    assert not {KIS_PROVIDER, KRX_PROVIDER} & set(request_budget(compiled)['providers'])
    assert compiled['candidate']['night_query_dates'] == []
    value = asyncio.run(collect_regular_night(plan=plan, settings=settings, ledger=None, root=tmp_path/'source',
        inner=httpx.MockTransport(lambda _: pytest.fail('disabled flag permits no dispatch')),
        guard=lambda:None, cutoff=AT+timedelta(seconds=30), clock=lambda:AT))
    assert value['kis_night_policy'] == KIS_NIGHT_POLICY and value['observations'] == []
