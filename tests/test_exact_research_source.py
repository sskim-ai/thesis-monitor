"""Exact independent research owners, exercised on synthetic provider wires."""
from datetime import datetime, timedelta, timezone

import pytest

from app.models.security import SecurityMaster
from app.services import exact_research_admission as exact
from app.services import prospective_class_c_owner as registration
from app.services.fresh_financial_stock_owner import assemble_fresh_stock
from app.services.model_timeout_retry import ALL_MODEL_STAGE_ONE_RETRY_V1, roster_model_ceiling
from app.services.selected_run_lifecycle import SelectedRunLedger
from app.services.selected_source_context import freeze_exact_child, freeze_registered_child
from app.services.selected_source_plan import COUNTS, build_stock_plan, request_budget
from app.services.unified_snapshot_contract import digest
from app.services.unified_source_policy import UnifiedSourcePolicy
from tests.rev8_source_fixtures import POLICY, fresh_inputs
from tests.rev28_native_fixtures import native_input

AT = datetime(2026, 11, 11, 8, tzinfo=timezone.utc)
NATIVE = dict(owner_head='1' * 40, owner_files={'fixture.py': '2' * 64},
              settings_sha256='3' * 64, request_environment_sha256='4' * 64)
CAPS = {name: 700 for name in ('kiwoom','opendart','kis','ecos','naver_news','sec_edgar','finnhub',
                              'google_news_rss','fred','krx_night_futures','eia')}


def admission(market, ticker, *, cutoff=AT, caps=CAPS, proof_updates=None, scope_override=None):
    if scope_override is None:
        start, end = cutoff - timedelta(minutes=1), cutoff + timedelta(hours=2)
    else:
        cutoff = scope_override.analysis_as_of
        start, end = scope_override.starts_at, scope_override.ends_at
    source = 'sec_official_identity' if market == 'us' else 'official_exchange_identity'
    policy = UnifiedSourcePolicy(POLICY.allowed_providers | {'finnhub', 'kiwoom_rest', 'official_exchange_identity'})
    security = SecurityMaster(id=1, ticker=ticker, country=market.upper(),
        exchange='NASDAQ' if market == 'us' else 'KOSPI', company_name='Synthetic Research Co.',
        canonical_company_id='TEST:ISS:'+ticker, canonical_security_id='TEST:SEC:'+ticker,
        identity_provider=source, issuer_type='domestic_us' if market == 'us' else 'krx',
        cik='0000001234' if market == 'us' else None, corp_code='00123456' if market == 'kr' else None,
        identity_quality='verified', updated_at=cutoff)
    scope = scope_override or exact.ExactResearchScope(request_id='test-'+market, market=market, ticker=ticker,
        exchange=security.exchange, analysis_as_of=cutoff, starts_at=start, ends_at=end,
        approval_plan_sha256='a'*64, request_sha256='b'*64, configuration_sha256='c'*64,
        provider_caps=caps, max_http=sum(caps.values()), max_model_attempts=roster_model_ceiling([ticker]),
        kiwoom_lane_start_sequence=0 if 'kiwoom' in caps else None)
    approval = registration.record_backend_approval(registration.ApprovalDecision(
        event_id='local-test-'+market, user_message_sha256=scope.approval_plan_sha256,
        subjects=(ticker,), approved=True, effective_at=start, expires_at=end))
    proof = dict(provider=source, received_at=(cutoff-timedelta(seconds=1)).isoformat(),
        identity_sha256=digest(security.model_dump(mode='json')), currency='USD' if market=='us' else 'KRW',
        raw_sha256='d'*64, owner_receipt_sha256='e'*64)
    proof.update(proof_updates or {})
    owner = exact.issue(approval=approval, scope=scope, security=security, official_receipt=proof,
                        source_generation='research-'+market, policy=policy)
    return owner, approval, policy, security


@pytest.mark.parametrize(('market', 'ticker'), [('us','XACT'), ('kr','123456')])
def test_exact_raw_financial_and_chart_assembly_works_without_thesis(tmp_path, monkeypatch, market, ticker):
    monkeypatch.setattr(registration, '_now', lambda: AT)
    owner, _, policy, security = admission(market, ticker)
    seed, receipt = exact.data(owner, policy=policy)
    plan = build_stock_plan(market=market, identities={ticker: security.model_dump(mode='json')},
        at=AT, generation=receipt['generation_id'], code_sha='f'*40, counts=COUNTS, native=NATIVE,
        registration_sha256=digest(receipt))
    inputs = fresh_inputs(tmp_path/'wire', ticker, policy=policy, plan=plan, exact_research_owner=owner)
    inputs['valuation_inputs'] = native_input(security.model_dump(mode='json'), start=AT, run=plan.run_id, policy=policy)
    stock = assemble_fresh_stock(**inputs)
    assert stock['status'] == 'PASS'
    row, = stock['packet']['stocks']
    assert row['ticker'] == ticker and row['company_name'] == security.company_name
    assert row['thesis'] == {} and row['thesis_version'] is None
    assert set(seed['roles']) == {'security_identity'}
    assert stock['input_hashes']['local'] == digest(seed)
    assert stock['comparative_fact_refs']
    exact.close(owner)
    with pytest.raises(ValueError, match='live_source_admission'):
        assemble_fresh_stock(**inputs)


def test_exact_selected_ledger_guards_scope_budget_and_registration_before_io(tmp_path):
    now = datetime.now(timezone.utc)
    owner, approval, policy, security = admission('us','XACT',cutoff=now)
    ledger = SelectedRunLedger(path=tmp_path/'campaign', approval=approval, master_id='test-master',
        children={'us': {'generation':'research-us','subjects':['XACT']}}, provider_caps={}, max_http=0,
        max_models=roster_model_ceiling(['XACT']), database_identity=None, staged_markets=True,
        timeout_retry_market='us', b2_retry_policy=ALL_MODEL_STAGE_ONE_RETRY_V1, wallclock_seconds_max=3600,
        runtime_cap={'endpoints': {p: [{}] for p in CAPS}}, plan_http_market='us', exact_research_owner=owner)
    from app.services.selected_source_plan import SelectedRequestPlan
    options = dict(policy=policy, code_sha='f'*40, native=NATIVE, native_owner_root=tmp_path,
        config_identities={p:digest(p) for p in CAPS}, configured_kr_pages=20, listing_rows=[], kis_static_hashes={},
        completed_close_documentation={'path':'static/completed-close-documentation.json','sha256':'a'*64},
        master_id='test-master', ohlcv_source_url='https://example.invalid/ohlcv', run_ledger=ledger, enabled=True)
    frozen, compiled, kis, seed = freeze_exact_child(research_owner=owner, **options)
    plan = SelectedRequestPlan.model_validate(frozen['plan'])
    assert plan.purpose == exact.PURPOSE and plan.subjects == ('XACT',) and kis is None
    assert set(frozen['candidate']['financial_plans']) == {'XACT'}
    assert {d.provider for d in plan.descriptors} >= {'sec_edgar', 'kiwoom'}
    assert set(seed['roles']) == {'security_identity'}
    with pytest.raises(ValueError, match='live_backend_owner'):
        freeze_registered_child(registration_owner=owner, **options)
    with pytest.raises(ValueError, match='database_or_registration'):
        ledger._event('DB_OPEN')
    budget = request_budget({'plan':plan})
    assert budget['total'] > 1
    ledger.bind_source_plan('us', plan)
    assert ledger.state()['runtime']['http_budget'] == budget
    assert ledger.state()['db_select_actual'] == ledger.state()['http_total'] == 0
    with pytest.raises(ValueError, match='freeze_once|ALREADY_BOUND'):
        ledger.bind_source_plan('us', plan)


def test_exact_official_identity_wrong_currency_is_not_admitted(monkeypatch):
    monkeypatch.setattr(registration, '_now', lambda: AT)
    with pytest.raises(ValueError, match='official_identity_unqualified'):
        admission('kr', '123456', proof_updates={'currency': 'USD'})


@pytest.mark.parametrize('independent', [True, False])
def test_selected_child_message_contract_keeps_summary_only_for_monitoring(tmp_path, monkeypatch, independent):
    from types import SimpleNamespace
    from app.services import canonical_source_composition, canonical_source_inputs, model_execution_plan
    from app.services import scoped_monitoring_research, selected_source_preparation
    from app.services.monitoring_summary import REGULAR_ACTION_SUMMARY
    from app.services.research_no_send_run import MarketResearchChild

    ticker, seed, owner, cohort = 'XACT', object(), object(), object()
    model = SimpleNamespace(cohort=SimpleNamespace(market_subjects={'us': (ticker,)}))
    item = {'fresh_financial_binding': dict(financial_inputs={}, technical_inputs={'local_seed': seed})}
    monkeypatch.setattr(canonical_source_inputs, 'build_source_replay_inputs',
                        lambda *a, **k: {'stock_inputs': {ticker: item}})
    monkeypatch.setattr(canonical_source_composition, 'compose_source_owners', lambda **k: {})
    monkeypatch.setattr(selected_source_preparation, 'coverage_and_forward',
                        lambda **k: ({'contexts': {}, 'coverage': {}, 'census': {}}, {}))
    route = 'prepare_exact_research_source' if independent else 'prepare_scoped_research_source'
    called = []
    def prepare(**kw):
        called.append(kw)
        return {}, owner, cohort
    monkeypatch.setattr(scoped_monitoring_research, route, prepare)
    monkeypatch.setattr(model_execution_plan, 'compile_model_plan', lambda *a, **k: model)
    monkeypatch.setattr(MarketResearchChild, 'verify', lambda self: None)
    child, _ = selected_source_preparation.prepare_child(root=tmp_path, outcome={}, policy=None,
        frozen=dict(selected_market='us', generation_id='fixture',
                    execution_purpose=exact.PURPOSE if independent else registration.SCOPE),
        registration_owner=owner, enabled=True)
    assert called[0]['research_owner' if independent else 'registration_owner'] is owner
    assert child.include_summary is not independent
    assert child.summary_presentation_version == (None if independent else REGULAR_ACTION_SUMMARY)


def test_preapproved_identity_rate_limit_consumes_one_slot_and_returns_typed_refusal(tmp_path):
    import asyncio
    from io import BytesIO
    from types import SimpleNamespace
    from zipfile import ZipFile

    import httpx
    from app.services.exact_research_source import ExactResearchSourceRefusal, discover_identity
    from app.services.unified_run_artifacts import sha256_bytes

    now = datetime.now(timezone.utc)
    scope = exact.ExactResearchScope(request_id='discovery', ticker='123456', market='kr', exchange='KOSPI',
        analysis_as_of=now+timedelta(minutes=1), starts_at=now-timedelta(seconds=1), ends_at=now+timedelta(hours=1),
        approval_plan_sha256='a'*64, request_sha256='b'*64, configuration_sha256='c'*64,
        provider_caps={'opendart':9}, max_http=9, max_model_attempts=roster_model_ceiling(['123456']),
        identity_discovery=True)
    approval = registration.record_backend_approval(registration.ApprovalDecision(event_id='exact-identity-unit-test',
        approved=True, user_message_sha256=scope.approval_plan_sha256, effective_at=scope.starts_at,
        expires_at=scope.ends_at, subjects=(scope.ticker,)))
    memory = BytesIO()
    with ZipFile(memory,'w') as archive:
        archive.writestr('CORPCODE.xml','<result><list><corp_code>00123456</corp_code><corp_name>Fixture</corp_name>'
                                      '<stock_code>123456</stock_code></list></result>')
    pin = tmp_path/'corp_codes.zip'
    pin.write_bytes(memory.getvalue())
    policy = {'identity_discovery':{'123456': {'dart_corp_code_map':{'path':str(pin),
        'sha256':sha256_bytes(pin.read_bytes()), 'captured_at':now.isoformat()},
        'listing_identity':{'corp_code':'00123456','exchange':'KOSPI','canonical_security_id':'KOSPI:123456',
            'security_type':'common_stock'}}}}
    calls = []

    def respond(request):
        calls.append(request.url.path)
        return httpx.Response(429)

    with pytest.raises(ExactResearchSourceRefusal, match='IDENTITY_RATE_LIMITED') as stopped:
        asyncio.run(discover_identity(scope, policy, approval=approval, directory=tmp_path,
            settings=SimpleNamespace(opendart_api_key='synthetic-no-credential'), inner=httpx.MockTransport(respond)))
    assert calls == ['/api/company.json']
    assert stopped.value.accounting == {'physical_http':1,'provider_http':{'opendart':1}}


def test_identity_attempt_precedes_and_reduces_frozen_physical_source_budget():
    from app.services.campaign_runtime_cap import apply_plan_http_event, runtime_state
    state = runtime_state()
    identity = {'plan_http_market':'kr','runtime_cap':{'endpoints':{'opendart':[]}},
                'exact_research_limits':{'max_http':2,'providers':{'opendart':2},'identity_http':{'opendart':1}}}
    value = {'market':'kr','sha256':'a'*64,'http_slots':{}}
    with pytest.raises(ValueError, match='provider_or_physical_budget_exceeded'):
        apply_plan_http_event(state, 'PLAN', {**value,'http_budget':{'total':2,'providers':{'opendart':2}}}, identity)
    assert state.get('http_budget') is None
    apply_plan_http_event(state, 'PLAN', {**value,'http_budget':{'total':1,'providers':{'opendart':1}}}, identity)
    assert state['http_budget']['total'] == 1
