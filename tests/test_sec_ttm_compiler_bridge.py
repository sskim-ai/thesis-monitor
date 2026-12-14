"""The selected Source compiler must carry the bounded SA04 accession scope."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.models.security import SecurityMaster
from app.services import exact_research_admission as exact
from app.services import prospective_class_c_owner as registration
from app.services.canonical_source_plan import compile_slots
from app.services.model_timeout_retry import ALL_MODEL_STAGE_ONE_RETRY_V1, roster_model_ceiling
from app.services.selected_run_lifecycle import SelectedRunLedger
from app.services.selected_source_context import freeze_exact_child
from app.services.selected_source_dispatch import SelectedSourceDispatcher
from app.services.selected_source_plan import SelectedRequestPlan, compile_selected_plan, request_budget
from app.services.unified_source_policy import UnifiedSourcePolicy
from app.services.unified_snapshot_contract import digest


EXTRA = [f'0000001234-26-{i:06d}' for i in (1, 2, 3)]
AT = datetime(2026, 11, 11, 8, tzinfo=timezone.utc)
NATIVE = dict(owner_head='1'*40, owner_files={'fixture.py': '2'*64},
              settings_sha256='3'*64, request_environment_sha256='4'*64)
CAPS = {p: 700 for p in ('kiwoom', 'opendart', 'kis', 'ecos', 'naver_news', 'sec_edgar',
                         'finnhub', 'google_news_rss', 'fred', 'krx_night_futures', 'eia')}


def admission(market, ticker):
    from app.services.production_source_context import POLICY
    provider = 'sec_official_identity' if market == 'us' else 'official_exchange_identity'
    policy = UnifiedSourcePolicy(POLICY.allowed_providers | {'official_exchange_identity', 'kiwoom_rest'})
    security = SecurityMaster(id=1, ticker=ticker, country=market.upper(),
        exchange='NASDAQ' if market == 'us' else 'KOSPI', company_name='Compiler Fixture',
        canonical_company_id='TEST:ISS:'+ticker, canonical_security_id='TEST:SEC:'+ticker,
        identity_provider=provider, issuer_type='domestic_us' if market == 'us' else 'krx',
        cik='0000001234' if market == 'us' else None, corp_code='00123456' if market == 'kr' else None,
        identity_quality='verified', updated_at=AT)
    scope = exact.ExactResearchScope(request_id='compiler-'+market, market=market, ticker=ticker,
        exchange=security.exchange, analysis_as_of=AT, starts_at=AT-timedelta(minutes=1),
        ends_at=AT+timedelta(hours=2), approval_plan_sha256='a'*64, request_sha256='b'*64,
        configuration_sha256='c'*64, provider_caps=CAPS, max_http=sum(CAPS.values()),
        max_model_attempts=roster_model_ceiling([ticker]), kiwoom_lane_start_sequence=0)
    approval = registration.record_backend_approval(registration.ApprovalDecision(
        event_id='synthetic-compiler-'+market, user_message_sha256=scope.approval_plan_sha256,
        subjects=(ticker,), approved=True, effective_at=scope.starts_at, expires_at=scope.ends_at))
    proof = dict(provider=provider, received_at=(AT-timedelta(seconds=1)).isoformat(),
        identity_sha256=digest(security.model_dump(mode='json')), currency='USD' if market == 'us' else 'KRW',
        raw_sha256='d'*64, owner_receipt_sha256='e'*64)
    owner = exact.issue(approval=approval, scope=scope, security=security, official_receipt=proof,
                        source_generation='research-'+market, policy=policy)
    return owner, approval, policy


def context(tmp_path, monkeypatch, market='us', ticker='XACT'):
    from app.services import selected_run_lifecycle

    class FixtureClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return AT.astimezone(tz) if tz else AT.replace(tzinfo=None)

    monkeypatch.setattr(registration, '_now', lambda: AT)
    monkeypatch.setattr(selected_run_lifecycle, 'datetime', FixtureClock)
    owner, approval, policy = admission(market, ticker)
    ledger = SelectedRunLedger(path=tmp_path/'campaign', approval=approval, master_id='test-master',
        children={market: dict(generation='research-'+market, subjects=[ticker])},
        provider_caps={}, max_http=0, max_models=roster_model_ceiling([ticker]), database_identity=None,
        staged_markets=True, timeout_retry_market=market, b2_retry_policy=ALL_MODEL_STAGE_ONE_RETRY_V1,
        wallclock_seconds_max=3600, runtime_cap={'endpoints': {p: [{}] for p in CAPS}},
        plan_http_market=market, exact_research_owner=owner)
    options = dict(policy=policy, code_sha='f'*40, native=NATIVE, native_owner_root=tmp_path,
        config_identities={p:digest(p) for p in CAPS}, configured_kr_pages=20,
        listing_rows=[], kis_static_hashes={},
        completed_close_documentation={'path':'static/completed-close-documentation.json', 'sha256':'a'*64},
        master_id='test-master', ohlcv_source_url='https://example.invalid/ohlcv',
        run_ledger=ledger, enabled=True)
    return owner, policy, ledger, options


def test_default_compiler_output_and_source_budget_stay_unchanged(tmp_path, monkeypatch):
    owner, _, ledger, options = context(tmp_path, monkeypatch)
    baseline = freeze_exact_child(research_owner=owner, **options)
    explicit_none = freeze_exact_child(research_owner=owner, sec_ttm_by_subject=None, **options)
    assert baseline == explicit_none
    frozen, compiler, _, _ = baseline
    assert 'sec_ttm_by_subject' not in compiler
    financial = frozen['candidate']['financial_plans']['XACT']
    assert 'sec_ttm_accessions' not in financial
    assert financial['maximum_logical_requests'] == 4
    assert ledger.state()['http_total'] == 0


def test_exact_source_freeze_compiles_and_admits_only_frozen_ttm_slots(tmp_path, monkeypatch):
    owner, policy, ledger, options = context(tmp_path, monkeypatch)
    baseline, _, _, _ = freeze_exact_child(research_owner=owner, **options)
    scoped, compiler, kis, _ = freeze_exact_child(research_owner=owner,
        sec_ttm_by_subject={'XACT': EXTRA}, **options)
    plan = SelectedRequestPlan.model_validate(scoped['plan'])
    rebuilt = compile_selected_plan(compiler_args=compiler, kis_plan=kis)
    assert rebuilt['plan'] == plan
    financial = scoped['candidate']['financial_plans']['XACT']
    assert financial['sec_ttm_accessions'] == EXTRA
    assert financial['maximum_logical_requests'] == 7
    extra = [d for d in plan.descriptors if d.response_binding
             and d.response_binding.kind == 'SEC_TTM_PRIMARY']
    assert len(extra) == 3
    assert all(not d.mandatory and d.max_transport_attempts == 1 for d in extra)
    assert all(len(d.response_binding.parents) == 2 for d in extra)
    previous = request_budget({'plan': SelectedRequestPlan.model_validate(baseline['plan'])})
    budget = request_budget(rebuilt)
    assert budget['total'] - previous['total'] == 3
    assert budget['providers']['sec_edgar'] - previous['providers']['sec_edgar'] == 3
    ledger.bind_source_plan('us', plan)
    options = dict(plan=plan, compiler_args=compiler, kis_plan=kis, registration_owner=owner,
        policy=policy, config_identities=options['config_identities'],
        credential_presence={p:True for p in CAPS}, repository_root=Path(__file__).resolve().parents[1],
        root=tmp_path/'dispatch', approved_plan_sha256=plan.plan_sha256,
        approved_provider_caps=budget['providers'], guard=lambda: None, enabled=True, run_ledger=ledger)
    dispatcher = SelectedSourceDispatcher(**options)
    assert dispatcher.admission['financial_use_granted'] is False
    changed = deepcopy(compiler)
    changed['sec_ttm_by_subject']['XACT'] = EXTRA[:2]
    with pytest.raises(ValueError, match='selected_current_exact_plan_approval_required'):
        SelectedSourceDispatcher(**(options | {'compiler_args': changed, 'root': tmp_path/'changed'}))
    assert ledger.state()['http_total'] == 0


@pytest.mark.parametrize('mapping,reason', [
    ({'OTHER': EXTRA}, 'selected_ttm_subject_scope_mismatch'),
    (['XACT'], 'selected_ttm_subject_scope_mismatch'),
    ({'XACT': EXTRA + ['0000001234-26-000004']}, 'sec_ttm_exact_accession_scope_required'),
    ({'XACT': EXTRA[:1] * 2}, 'sec_ttm_exact_accession_scope_required'),
    ({'XACT': ['invalid']}, 'sec_ttm_exact_accession_scope_required'),
])
def test_real_selected_compiler_rejects_invalid_ttm_scope(tmp_path, monkeypatch, mapping, reason):
    owner, _, ledger, options = context(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match=reason):
        freeze_exact_child(research_owner=owner, sec_ttm_by_subject=mapping, **options)
    assert ledger.state()['http_total'] == 0


def test_legacy_compiler_cannot_receive_selected_ttm_extension(tmp_path, monkeypatch):
    owner, _, _, options = context(tmp_path, monkeypatch)
    _, compiler, _, _ = freeze_exact_child(research_owner=owner, **options)
    legacy = {k:v for k,v in compiler.items() if k != 'exact_research'}
    # Reject this parameter before a selected stock is allowed into legacy compilation.
    with pytest.raises(ValueError, match='selected_explicit_compiler_required'):
        compile_slots(**legacy, sec_ttm_by_subject={'XACT': EXTRA})


def test_kr_selected_compiler_cannot_use_sec_ttm_scope(tmp_path, monkeypatch):
    from app.services.selected_source_plan import build_stock_plan, COUNTS
    owner, _, _, _ = context(tmp_path, monkeypatch, market='kr', ticker='123456')
    from app.services.exact_research_admission import data
    document, receipt = data(owner)
    security = next(r['record'] for role in document['roles'].values()
                    for r in role['records'] if r['table'] == 'securitymaster')
    stock = build_stock_plan(market='kr', identities={'123456': security}, at=AT,
        generation=receipt['generation_id'], code_sha='f'*40, counts=COUNTS,
        native=NATIVE, registration_sha256=digest(receipt))
    with pytest.raises(ValueError, match='selected_ttm_subject_scope_mismatch'):
        compile_slots(stock=stock, identities={'123456': security}, news_reads=[], config_identities={},
            configured_kr_pages=20, kr_post_acquisition_completeness_approved=True,
            selected_research_v1=True, transient_retry_max=0, sec_ttm_by_subject={'123456': EXTRA})
