"""Changed regular/preopen boundaries, using no financial or model I/O.

Configuration, Source port, and dispatch fixtures are synthetic. The optional
TM_SOL62_RESULT_ROOT case consumes the actual archived comparison messages in
memory; it does not register that comparison as a scheduled production result.
"""
import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import socket
import time
from types import SimpleNamespace

import pytest

from app.jobs import preopen_briefing as opening_job, unified_market_snapshot as regular
from app.services.analysis_topology import INTEGRATED, LEGACY, BUSINESS, DECISION
from app.services.analysis_execution_policy import runtime_policy_for_profile
from app.services.model_execution_plan import compile_model_plan, FrozenCohort
from app.services.model_timeout_retry import ALL_MODEL_STAGE_TWO_RETRY_V2
from app.services.preopen_base import PreopenBase, read_preopen_base
from app.services.preopen_b2_supplement import prepare_supplement, complete_supplement
from app.services.preopen_recovery_plan import INTEGRATED_CONTINUATION_UNAVAILABLE, recovery_eligibility
from app.services.production_model_selection import resolve_model_selection
from app.services.unified_snapshot_contract import digest
from app.services.vnext_execution_profile import SOL_HIGH_V1, SOL_HIGH_V2, SOL_62_HIGH_V1
from tests.test_local_launchd_entry import configuration
from tests.test_core_singleton_plan import plan_for


@pytest.fixture(autouse=True)
def forbid_network(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('regular/preopen boundary test cannot contact a provider')
    monkeypatch.setattr(socket.socket, 'connect', denied)


def current_configuration(tmp_path, market='kr', **changes):
    _, raw = configuration(tmp_path, market)
    return regular.LocalScheduleConfiguration.model_validate(dict(raw,
        all_stage_timeout_retry=True, model_execution_policy=ALL_MODEL_STAGE_TWO_RETRY_V2,
        core_timeout_retry_mode='SPLIT_SINGLETON_V2', analysis_topology=INTEGRATED,
        execution_profile=SOL_62_HIGH_V1.contract, **changes))


def test_explicit_config_preserves_legacy_wire_and_rejects_mixed_retry_policy(tmp_path):
    _, raw = configuration(tmp_path)
    legacy = regular.LocalScheduleConfiguration.model_validate(raw)
    expected = dict(raw, basis=regular.LOCAL_BASIS, mode='LIVE_NO_SEND', auxiliary_issuer=None,
                    kr_market_timeout_retry=False, market_b2_timeout_retry=False)
    assert digest(legacy.model_dump(mode='json')) == digest(expected)
    assert regular._local_execution_profile(legacy) == SOL_HIGH_V1
    modern = current_configuration(tmp_path/'new')
    assert regular._local_execution_profile(modern) == SOL_62_HIGH_V1
    assert modern.model_dump(mode='json')['analysis_topology'] == INTEGRATED
    for change in ({'execution_profile': SOL_62_HIGH_V1.contract}, {'analysis_topology': INTEGRATED},
                   {'execution_profile': SOL_62_HIGH_V1.contract, 'analysis_topology': INTEGRATED}):
        with pytest.raises(ValueError, match='local_explicit_analysis'):
            regular.LocalScheduleConfiguration.model_validate(dict(raw, **change))
    with pytest.raises(ValueError, match='local_explicit_analysis_retry_policy'):
        regular.LocalScheduleConfiguration.model_validate(dict(modern.model_dump(mode='json'),
            execution_profile=SOL_HIGH_V1.contract))
    for change, error in [({'core_timeout_retry_mode': None}, 'local_integrated_analysis_requires'),
                          ({'analysis_topology': LEGACY}, 'local_sol62_requires')]:
        with pytest.raises(ValueError, match=error):
            regular.LocalScheduleConfiguration.model_validate(dict(modern.model_dump(mode='json'), **change))


@pytest.mark.parametrize('market,count,expected', [('kr', 8, 47), ('us', 14, 80)])
def test_normal_schedule_forecast_uses_declared_profile_and_roster(tmp_path, market, count, expected):
    config = current_configuration(tmp_path, market)
    assert regular._local_model_cap(config, None) is None
    assert regular._local_model_cap(config, None, subjects=tuple(range(count))) == expected
    receipt = resolve_model_selection('regular-fixture', {'version': 'offline-qualified-fixture'},
        now=datetime.now(timezone.utc), execution_profile=regular._local_execution_profile(config))
    assert receipt.configured_model == receipt.effective_requested_model == 'gpt-6.2-sol'
    assert receipt.reasoning_effort == 'high' and receipt.provider_resolved_model == 'UNOBSERVED'


@pytest.mark.parametrize('independent', [False, True])
def test_shared_source_port_compiles_declared_plan_and_preserves_summary_scope(tmp_path, monkeypatch, independent):
    from app.services import selected_source_preparation as preparation
    from app.services import canonical_source_inputs, canonical_source_composition, scoped_monitoring_research
    from app.services.exact_research_admission import PURPOSE
    from app.services.monitoring_summary import REGULAR_ACTION_SUMMARY_V7
    cohort = plan_for(3, 'us').cohort
    owner = SimpleNamespace(close=lambda: None)
    stock_inputs = {t: {'fresh_financial_binding': {'financial_inputs': {},
        'technical_inputs': {'local_seed': {}}}} for t in cohort.market_subjects['us']}
    monkeypatch.setattr(canonical_source_inputs, 'build_source_replay_inputs', lambda *a, **k:
                        {'stock_inputs': stock_inputs})
    monkeypatch.setattr(canonical_source_composition, 'compose_source_owners', lambda **k:
                        {'packets': {'us': {'stocks': {}}}})
    monkeypatch.setattr(preparation, 'coverage_and_forward', lambda **k:
                        ({'contexts': {}, 'coverage': {}, 'census': {}}, {}))
    prepared = []
    def admitted(**kwargs):
        prepared.append(kwargs)
        return {}, owner, cohort
    monkeypatch.setattr(scoped_monitoring_research, 'prepare_scoped_research_source', admitted)
    monkeypatch.setattr(scoped_monitoring_research, 'prepare_exact_research_source', admitted)
    monkeypatch.setattr(FrozenCohort, 'verify_source_owner', lambda self, supplied:
                        None if supplied is owner else pytest.fail('wrong fixture owner'))
    frozen = {'selected_market': 'us', 'generation_id': 'fixture-source'}
    if independent:
        frozen['execution_purpose'] = PURPOSE
    child, _ = preparation.prepare_child(root=tmp_path, frozen=frozen, outcome={}, policy=None,
        registration_owner=owner, enabled=True, batch_local_dependencies=True,
        core_timeout_retry_mode='SPLIT_SINGLETON_V2', execution_profile=SOL_62_HIGH_V1.contract,
        analysis_topology=INTEGRATED)
    assert child.plan.topology == INTEGRATED and child.plan.execution_profile == SOL_62_HIGH_V1.contract
    assert [s.stage for s in child.plan.slots] == ['MARKET', BUSINESS, BUSINESS, DECISION, DECISION, DECISION]
    assert child.include_summary is not independent
    assert child.summary_presentation_version == (None if independent else REGULAR_ACTION_SUMMARY_V7)
    assert len(prepared) == 1


def test_registered_entry_dispatches_the_shared_integrated_runner_without_qc(tmp_path, monkeypatch):
    from app.config import Settings
    from app.services import production_source_backend as backend, research_no_send_run as research
    from app.services.research_no_send_run import PreparedResearchBridge
    from tests.test_sol62_runtime_policy import plan
    actual_plan = plan(8, 'kr')
    # A completed KR close is required by the real production entry date check.
    cutoff = '2026-12-03T07:04:05+00:00'
    cohort = replace(actual_plan.cohort, cutoff=cutoff, effective_at=cutoff,
        subjects=tuple(replace(row, available_at=cutoff) for row in actual_plan.cohort.subjects))
    actual_plan = compile_model_plan(cohort, topology=INTEGRATED, batch_local_dependencies=True,
        core_timeout_retry_mode='SPLIT_SINGLETON_V2', execution_profile=SOL_62_HIGH_V1.contract)
    events = []
    ledger = SimpleNamespace(identity={'wallclock_seconds_max': 16200},
        bind_model_plan=lambda c: events.append(('bind', c.plan.sha256)))
    child = SimpleNamespace(plan=actual_plan, market='kr', verify=lambda: None, include_summary=True,
        binding=lambda: {'analysis_topology': INTEGRATED},
        owner=SimpleNamespace(close=lambda: events.append(('close', True))))
    async def source(**kwargs):
        return child, {}
    monkeypatch.setattr(backend.CanonicalProductionSourceBackend, 'prepare_registered', source)
    # Public checkout omits private operational policy files. This case checks
    # the normal caller's dispatch route, not a deployed Mac code qualification.
    monkeypatch.setattr(backend, 'runtime_code_identity', lambda: digest('synthetic-code-pin'))
    def adapter(settings, **kwargs):
        assert kwargs['approved_max_invocations'] == 47
        assert kwargs['approved_plan_sha256'] == actual_plan.sha256
        bridge = object.__new__(PreparedResearchBridge)
        bridge.child = child
        bridge.model = SimpleNamespace(call_budget=SimpleNamespace(run_ledger=ledger))
        return bridge
    monkeypatch.setattr(regular, 'load_adapter', adapter)
    async def shared(bridge, **kwargs):
        events.append(('integrated_runner', bridge.child.plan.topology))
        assert kwargs['split_model_timing'] and bridge.child.include_summary
        return {'status': 'OFFLINE_NORMAL_ENTRY_BOUNDARY_ONLY', 'normal_messages_sent': False}
    monkeypatch.setattr(research, 'run_prepared_research', shared)
    settings = Settings(_env_file=None, data_dir=str(tmp_path), unified_snapshot_adapter_version='production-v1',
        unified_snapshot_runtime_contract='unified-query-time-snapshot-v2')
    result = asyncio.run(regular.run_registered(settings, mode='LIVE_NO_SEND',
        source={'run_ledger': ledger, 'frozen': {'stock_plan': {'implementation_sha': 'a'*40}}},
        model={'run_ledger': ledger, 'approved_max_invocations': 80,
               'b2_retry_policy': ALL_MODEL_STAGE_TWO_RETRY_V2}))
    assert result['normal_messages_sent'] is False
    assert events == [('bind', actual_plan.sha256), ('integrated_runner', INTEGRATED), ('close', True)]


@pytest.mark.parametrize('modern', [False, True])
def test_source_backend_carries_frozen_ledger_choice_to_common_prepare(tmp_path, monkeypatch, modern):
    from app.services import production_source_backend as backend, selected_source_preparation as preparation
    from app.services import prospective_class_c_owner as registration
    from app.services.unified_run_artifacts import durable_json
    from tests.test_c22ab_selected_source import compile_market
    compiled, _, _ = compile_market('us', 'NEWX')
    request_plan = compiled['plan']
    identity = {'approval_sha256': 'a'*64, 'b2_retry_policy': ALL_MODEL_STAGE_TWO_RETRY_V2}
    if modern:
        identity.update(analysis_topology=INTEGRATED,
                        runtime_policy=runtime_policy_for_profile(SOL_62_HIGH_V1).to_dict())
    ledger = SimpleNamespace(identity=identity,
        state=lambda: {'plans': {'us': request_plan.plan_sha256}}, worker_binding=lambda: {'fixture': 'ledger'},
        source_captured=lambda market: None, source_owned=lambda child: None)
    frozen = dict(scope='SELECTED_ORIGINAL_RESEARCH_V1', generation_id=request_plan.generation_id,
        plan=request_plan.model_dump(mode='json'), shared_run_ledger=ledger.worker_binding())
    root = tmp_path/'source'
    durable_json(root/'production-frozen-source-plan.json', frozen)
    monkeypatch.setattr(registration, 'require_generation', lambda *a, **k: None)
    for name in ('require_captured_phase', 'market_inputs', 'verify_collection_seal'):
        monkeypatch.setattr(backend, name, lambda *a, **k: None)
    monkeypatch.setattr(backend, 'seal_collection', lambda *a, **k: {})
    captured = []
    child = SimpleNamespace(verify=lambda: None, plan=SimpleNamespace(validate=lambda: None),
                            owner=SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(preparation, 'prepare_child', lambda **kwargs: captured.append(kwargs) or (child, {}))
    class Collector:
        async def collect(self, **kwargs):
            return {'synthetic': True}
    asyncio.run(backend.CanonicalProductionSourceBackend.prepare_registered(settings=None,
        registration_owner=object(), run_ledger=ledger, root=root, frozen=frozen, compiler={},
        credentials={}, policy=None, deadline=time.monotonic()+600, transport=Collector()))
    assert len(captured) == 1
    assert captured[0]['analysis_topology'] == (INTEGRATED if modern else LEGACY)
    assert captured[0]['execution_profile'] == (SOL_62_HIGH_V1 if modern else SOL_HIGH_V2).contract
    assert captured[0]['batch_local_dependencies']


@pytest.mark.parametrize('status', ['INVESTMENT_DECISION_SEMANTIC_REJECTED', 'B2_UNISSUED_TIMEOUT'])
def test_integrated_omission_never_enters_saved_b2_executor(tmp_path, monkeypatch, status):
    from tests.test_preopen_recovery_plan import fixtures, START
    from app.services import stock_render_context
    base, window = fixtures(tmp_path)
    base.subjects = ('ONLY',)
    base.omitted = {'ONLY': {'status': status, 'slot_id': 'decision-slot'}}
    base.terminal['child_binding']['analysis_topology'] = INTEGRATED
    base.terminal['model_acceptances'] = {'b2_retry_policy': {
        'execution_profile': SOL_62_HIGH_V1.contract, 'slot_stages': {'decision-slot': DECISION}}}
    monkeypatch.setattr(stock_render_context, 'load_saved_render_context',
                        lambda **kw: pytest.fail('integrated decision borrowed B2 execution authority'))
    opening = tmp_path/'opening'
    opening.mkdir()
    before = json.dumps(base.terminal, sort_keys=True)
    plan = prepare_supplement(opening, 'kr', window, base, tmp_path, now=START)
    assert not plan.contexts and not plan.frozen
    assert plan.statuses == {'ONLY': INTEGRATED_CONTINUATION_UNAVAILABLE}
    row = plan.recovery['subjects']['ONLY']
    assert row['earliest_missing_stage'] == DECISION and row['executor'] == 'UNAVAILABLE'
    assert row['reservation']['profile'] == SOL_62_HIGH_V1.contract
    assert row['reservation']['initial_calls'] == 1 and row['reservation']['maximum_calls'] == 3
    _, report = asyncio.run(complete_supplement(plan, clock=lambda: START, runtime=None))
    assert report['worker_dispatched'] == report['reserved'] == report['model_calls'] == 0
    assert json.dumps(base.terminal, sort_keys=True) == before
    assert not (opening/'supplement-plan.json').exists()


def test_saved_legacy_b2_uses_only_its_declared_original_binding(tmp_path, monkeypatch):
    config = current_configuration(tmp_path)
    now = datetime.now(timezone.utc)
    original_pin = config.model_binding.model_copy(update={'path': str(tmp_path/'retained61.json')})
    context = SimpleNamespace(authorization=SimpleNamespace(
        execution_profile=SOL_HIGH_V2.contract, timeout_seconds=300))
    plan = SimpleNamespace(contexts={'ONLY': context},
        window=SimpleNamespace(collection_end=now+timedelta(minutes=15)),
        frozen={'invocation_run_id': 'offline-opening'})
    settings = SimpleNamespace(model_dump=lambda: {})
    assert opening_job._supplement_runtime(config, settings, plan, lambda: now) == (
        None, 'BASE_REQUEST_EXECUTION_POLICY_MISMATCH')
    config = config.model_copy(update={'preopen_model_bindings': {SOL_HIGH_V2.contract: original_pin}})
    calls = []
    def binding(cfg, **kwargs):
        calls.append(kwargs)
        return {'fixture': 'original61'}
    monkeypatch.setattr(opening_job, '_local_model_binding', binding)
    monkeypatch.setattr(opening_job, '_local_model_runtime', lambda *a, **k: tmp_path/'runtime')
    runtime, unavailable = opening_job._supplement_runtime(config, settings, plan, lambda: now)
    assert unavailable is None and runtime['binding']['fixture'] == 'original61'
    assert calls == [{'execution_profile': SOL_HIGH_V2, 'model_binding': original_pin}]


@pytest.mark.parametrize('market,partial', [('kr', False), ('kr', True), ('us', False), ('us', True)])
def test_normal_preopen_reads_old_and_integrated_terminal_without_relabeling(tmp_path, monkeypatch, market, partial):
    from tests.test_preopen_base import _terminal
    from tests.test_c44_renderer_replay import synthetic_renderer_case
    from app.services import production_message_renderer as renderer
    from app.services.unified_run_artifacts import durable_json
    session, ticker, accepted, result, _ = synthetic_renderer_case(market, include_support=True)
    monkeypatch.setattr(renderer, 'stock_plan', lambda *_: accepted)
    detail = renderer.stock_message(session, ticker, result, execution_profile=SOL_HIGH_V1, include_summary=True)
    for topology in (LEGACY, INTEGRATED):
        omitted = ({'NEXT': {'status': 'INVESTMENT_DECISION_SEMANTIC_REJECTED' if topology == INTEGRATED
                            else 'B2_UNISSUED_TIMEOUT'}} if partial else {})
        root = tmp_path/topology
        directory, terminal = _terminal(root, market=market, session='2026-11-23', details=[detail], omitted=omitted)
        if topology == INTEGRATED:
            terminal['child_binding']['analysis_topology'] = topology
            durable_json(directory/'terminal.json', terminal)
        view = read_preopen_base(root, market, date(2026, 11, 23))
        assert view.is_current and view.status == ('PARTIAL' if partial else 'COMPLETE')
        assert view.messages == tuple(terminal['messages']) and view.omitted == omitted
        assert view.terminal['child_binding'].get('analysis_topology', LEGACY) == topology


def test_actual_full_preserved_omission_and_upstream_are_read_only(tmp_path):
    root = os.environ.get('TM_SOL62_RESULT_ROOT')
    if not root:
        pytest.skip('actual sealed FULL not supplied; synthetic boundary tests remain separate')
    cycle = Path(root)/'trial/stages'
    paths = [cycle/'terminal.json', cycle/'market/response.json', cycle/'business_core/response.json']
    before = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
    terminal = json.loads(paths[0].read_bytes())
    binding = terminal['child_binding']
    session = date.fromisoformat(binding['assessment_date'])
    base = PreopenBase(session, 'PARTIAL', session=session, messages=tuple(terminal['messages']),
        rows=tuple(terminal['messages'][1]['summary_binding']['rows']),
        cutoff=datetime.fromisoformat(binding['cutoff']), generation_id=binding['run_id'],
        source_generation_id=binding['source_generation'], subjects=tuple(binding['message_ids'][2:]),
        terminal=terminal, consumer_dir=cycle)
    now = datetime(2026, 12, 11, 7, 30, tzinfo=timezone(timedelta(hours=9)))
    window = SimpleNamespace(collection_start=now, collection_end=now+timedelta(minutes=15),
        delivery_end=now+timedelta(minutes=20), opening_session=now.date())
    report = recovery_eligibility(base, window, now=now)
    row = report['subjects']['000660']
    assert row['earliest_missing_stage'] == DECISION and not row['dispatch_authorized']
    assert row['original_status'] == 'INVESTMENT_DECISION_SEMANTIC_REJECTED'
    assert all(item['status'] == 'BOUND_SAVED_STAGE' for item in row['saved_upstream'])
    assert row['reservation']['attempt_timeout_seconds'] == 300
    assert before == {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
    assert base.generation_id.startswith('qc-')  # Never impersonate a production regular result.
