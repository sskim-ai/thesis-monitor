"""Exact common runtime boundary, with no external Source or model calls."""

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import fcntl
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.jobs import exact_research as runtime
from app.services.exact_research_holder import project_holder
from app.services.exact_research_lease import (
    LEASE_ENV, exact_research_spawn_options, inherited_schedule_lease, native_model_lease_options,
)
from app.services.unified_run_artifacts import durable_json, sha256_bytes
from app.services.unified_snapshot_contract import digest


def transport(market='us', ticker='XACT', *, with_holder=False):
    now = datetime.now(timezone.utc)
    exchange = 'KOSPI' if market == 'kr' else 'NASDAQ'
    cutoff = now.isoformat()
    scope = dict(request_id=f'exact-{market}', run_id='run-'+market, ticker=ticker,
        market=market, exchange=exchange, analysis_as_of=cutoff,
        execution_window=dict(starts_at=(now-timedelta(minutes=1)).isoformat(),
            ends_at=(now+timedelta(hours=1)).isoformat(), completed_session=now.date().isoformat()),
        provider_caps={'sec_edgar':15}, max_http=15, stock_receipt_sha256=None, context_sha256=None,
        identity_discovery=False, max_model_attempts=10, kiwoom_lane_start_sequence=None)
    stock = projection = None
    if with_holder:
        currency = 'KRW' if market == 'kr' else 'USD'
        stock = dict(handoff=dict(source=dict(bar_as_of_label='2026-11-13'),
            instrument=dict(symbol=ticker,market=market.upper(),exchange=exchange,currency=currency),
            evidence=[dict(evidence_id='historical-evidence',text='Synthetic dated price-structure observation')]))
        context = dict(version='TM_RESEARCH_CONTEXT_V1', instrument=dict(ticker=ticker,market=market.upper(),exchange=exchange,currency=currency),
            analysis_as_of=cutoff, stock=dict(receipt_reference='fixture.json',handoff_sha256=digest(stock['handoff']),
                evidence_ids=['historical-evidence']), user_inputs={'available_cash': {'status':'UNKNOWN'}},
            independent_analysis={'summary':'synthetic independent analysis'},
            current_choices=[], future_scenarios=[])
        scope.update(stock_receipt_sha256=digest(stock), context_sha256=digest(context))
        projection = dict(context=context, sha256=digest(context), allowed_states=['HOLD','ADD','REDUCE','REVIEW'],
            calculations={'current': [], 'future': [], 'input_statuses': {'available_cash':'UNKNOWN'}})
    return dict(contract=runtime.REQUEST, request_scope=scope, approval_plan_sha256='a'*64, request_sha256='b'*64,
                configuration_sha256='c'*64, holder_context=projection, stock_reference=stock)


def test_missing_holder_validator_closes_before_source(tmp_path, monkeypatch):
    from app.services import exact_research_holder_review

    def unavailable():
        raise ModuleNotFoundError("No module named 'jsonschema'")

    def unexpected(**kwargs):
        pytest.fail('a missing validator must not dispatch Source or a model')

    monkeypatch.setattr(exact_research_holder_review, 'schema_validator', unavailable)
    directory = tmp_path/'common'
    result = asyncio.run(runtime.run_exact_research(transport(with_holder=True), policy={},
        configuration_sha256='c'*64, directory=directory, settings=Settings(_env_file=None),
        source_factory=unexpected, adapter_factory=unexpected))
    assert result['status'] == 'PARTIAL'
    assert result['missing'] == ['EXACT_RESEARCH_HOLDER_VALIDATOR_UNAVAILABLE']
    assert result['accounting'] == {'financial_http':0, 'model_invocations':0, 'providers':{}}
    assert result['NO_SEND'] and (directory/'RESULT.json').is_file()


@pytest.mark.parametrize(('code','providers'), [('EXACT_RESEARCH_OFFICIAL_IDENTITY_MISSING',{}),
                                                ('EXACT_RESEARCH_IDENTITY_RATE_LIMITED',{'sec_edgar':1})])
def test_confirmed_source_refusal_preserves_private_scope_and_never_builds_model(tmp_path, code, providers):
    from app.services.exact_research_source import ExactResearchSourceRefusal

    frame = transport(with_holder=True)
    calls = []
    async def source(**kwargs):
        # Source sees request/cost/hash binding only, with no personal prompt or Stock data.
        assert set(kwargs['transport']) == set(frame) - {'holder_context','stock_reference'}
        assert kwargs['transport']['request_scope']['context_sha256'] == frame['holder_context']['sha256']
        calls.append('source')
        raise ExactResearchSourceRefusal(code, providers)
    def model(**kwargs):
        pytest.fail('the model owner must not start without official Source admission')
    result = asyncio.run(runtime.run_exact_research(frame, policy={}, configuration_sha256='c'*64,
        directory=tmp_path/'common', settings=Settings(_env_file=None), source_factory=source, adapter_factory=model))
    assert calls == ['source'] and result['missing'] == [code]
    assert result['status'] == 'PARTIAL' and result['accounting'] == {
        'financial_http':sum(providers.values()), 'model_invocations':0, 'providers':providers}
    raw = (tmp_path/'common'/'RESULT.json').read_text()
    assert 'synthetic independent analysis' not in raw and 'personal_holder' not in raw
    frame['holder_context']['context']['instrument']['ticker'] = 'OTHER'
    with pytest.raises(ValueError, match='context_projection_drift'):
        runtime.verify_transport(frame, configuration_sha256='c'*64)


def test_exact_operator_artifacts_are_bound_before_dispatch(tmp_path, monkeypatch):
    frame = transport()
    scope = frame['request_scope']
    root = tmp_path/'jobs'
    run = root/'runs'/scope['run_id']
    policy_path = tmp_path/'configuration.json'
    policy = {'mcp_job_root':str(root), 'source':{'code_sha':'d'*40}}
    durable_json(policy_path, policy, exclusive=True)
    policy_pin = sha256_bytes(policy_path.read_bytes())
    entry = Path(runtime.__file__).resolve()
    approved_configuration = dict(root=str(entry.parents[2]), commit='d'*40, tree='e'*40,
        entry=dict(path=str(entry),sha256=sha256_bytes(entry.read_bytes())),
        engine_policy=dict(path=str(policy_path),sha256=policy_pin))
    execution = {key:scope[key] for key in ('request_id','run_id','ticker','market','exchange','analysis_as_of')}
    execution.update(engine_version=runtime.ENGINE, common_research=approved_configuration)
    request_sha = digest(execution)
    plan = dict(execution_window=scope['execution_window'],maximum_provider_physical_http=scope['provider_caps'],
        identity_discovery=scope['identity_discovery'], maximum_model_attempts=scope['max_model_attempts'],
        stock_receipt_sha256=None, research_context_sha256=None, NO_SEND=True, request_sha256=request_sha,
        engine_version=runtime.ENGINE)
    approved = digest(plan)
    frame.update(configuration_sha256=digest(approved_configuration), request_sha256=request_sha,
                 approval_plan_sha256=approved)
    state = dict(status='RUNNING', admitted_plan_sha256=approved, research_reference=scope['run_id'],
        queue_approval=dict(contract='research-local-queue-approval-v1', request_sha256=request_sha))
    state_path = root/'states'/(scope['request_id']+'.json')
    durable_json(state_path, state, exclusive=True)
    durable_json(root/'ACTIVE_RESEARCH_DISPATCH.json', dict(request_id=scope['request_id'], run_id=scope['run_id'],
        admitted_plan_sha256=approved), exclusive=True)
    durable_json(root/'requests'/(scope['request_id']+'.json'),
        dict(execution=execution, public=dict(approval_plan=dict(plan_sha256=approved),
                                             research_reference=scope['run_id'])), exclusive=True)
    durable_json(run/'PLAN.json',plan,exclusive=True)
    durable_json(run/'COMMON_TRANSPORT.json',frame,exclusive=True)
    monkeypatch.setattr(runtime.subprocess, 'check_output', lambda *a, **k: 'd'*40+'\n'+'e'*40+'\n')
    kwargs = dict(policy=policy,policy_path=policy_path,policy_sha256=policy_pin,directory=run/'common')
    runtime.verify_operator_dispatch(frame, **kwargs)
    durable_json(state_path, dict(state, status='QUEUED'))
    with pytest.raises(ValueError, match='dispatch_authority_changed'):
        runtime.verify_operator_dispatch(frame, **kwargs)
    assert not (run/'common').exists()


def test_existing_lease_survives_common_parent_descriptor_close(tmp_path, monkeypatch):
    path = tmp_path/'existing-schedule.lock'
    path.touch(mode=0o600)
    with path.open('rb') as lease, path.open('rb') as independent:
        with pytest.raises(ValueError, match='lease_unlocked'):
            with inherited_schedule_lease(lease.fileno(), path):
                pytest.fail('unlocked descriptor accepted')
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            with inherited_schedule_lease(independent.fileno(), path):
                pytest.fail('independent descriptor accepted')
        with inherited_schedule_lease(lease.fileno(), path):
            child_env = dict(os.environ)
            options = exact_research_spawn_options(child_env)
            monkeypatch.setenv(LEASE_ENV,child_env[LEASE_ENV])
            assert native_model_lease_options() == options
            child = subprocess.Popen([sys.executable,'-c','input()'], stdin=subprocess.PIPE, env=child_env, **options)
        lease.close()
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(independent, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            child.communicate(b'\n',timeout=5)
        fcntl.flock(independent, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert exact_research_spawn_options() == {}


@pytest.mark.parametrize('action', ['HOLD','ADD','REDUCE','REVIEW'])
def test_final_holder_projection_preserves_actual_model_choice_with_unknown_cash_quantity(monkeypatch, action):
    from app.services import monitoring_summary
    from app.services.exact_research_holder_review import build_context
    from tests.test_exact_research_holder_review import reviewed_output
    common = dict(holder='REVIEW', economic='ATTRACTIVE', action_class='REVIEW_NOW', technical='ACCEPTED', action='공통 판단',
                  preopen=dict(close_session='2026-11-16'))
    monkeypatch.setattr(monitoring_summary, 'accepted_stock_summary', lambda *a: common)
    frame = transport(with_holder=True)
    projection = frame['holder_context']
    private_input = build_context(projection,frame['stock_reference'],ticker='XACT',
        completed_session='2026-11-16',analysis_as_of=frame['request_scope']['analysis_as_of'])
    adjudicated = reviewed_output(private_input,action)
    plan = SimpleNamespace(base=SimpleNamespace(accepted_calibration=SimpleNamespace(
        decision={'holder_reason':'수락한 보유 검토 근거'})),
        b2_result={'output':{'new_buyer_shadow':{'active_risk_refs':['risk'],'personal_holder_review':adjudicated}}},
        b2_request={'provider_request':{'input':{'personal_holder_context':private_input}}}, acceptance_sha256='d'*64)
    args = dict(packet=SimpleNamespace(ticker='XACT'),plan=plan,entry_context={},company_text_sha256='e'*64)
    first = project_holder(projection,frame['stock_reference'],**args)
    changed = deepcopy(projection)
    changed['context']['user_inputs']['average_cost']={'status':'EXAMPLE','value':'10000'}
    changed['sha256']=digest(changed['context'])
    with pytest.raises(ValueError,match='request_projection_changed'):
        project_holder(changed,frame['stock_reference'],**args)
    assert first['review']['state'] == first['current']['action'] == action
    assert first['current']['actual_execution'] != 'CONDITIONAL_ON_SUPPLIED_ASSUMPTIONS'
    assert first['chart']['disposition'] == 'HISTORICAL_REFERENCE_ONLY'
    assert first['company_text_sha256'] == 'e'*64
    assert first['adjudication']['output'] == adjudicated
    assert first['adjudication']['review_sha256'] == digest(adjudicated)
    del plan.b2_result['output']['new_buyer_shadow']['personal_holder_review']
    with pytest.raises(ValueError,match='model_adjudication_missing'):
        project_holder(projection,frame['stock_reference'],**args)
