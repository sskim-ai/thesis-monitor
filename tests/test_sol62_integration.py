"""New profile through real storage, ledgers and owners; no provider invocation.

Financial Source installation and model bytes remain fictional fixtures. These
tests exercise local integration; they do not qualify a Mac/model live run.
"""
import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import socket
import sqlite3
import subprocess

import pytest

from app.services import model_timeout_retry as retry, prospective_class_c_owner as registration
from app.services.analysis_topology import BUSINESS, DECISION, INTEGRATED
from app.services.integrated_readback import read_integrated_partition
from app.services.model_execution_plan import CORE_SINGLETON_RETRY_V2, compile_model_plan
from app.services.model_invocation_journal import read_invocation_journal
from app.services.production_model_profile import SolHighCallBudget
from app.services.production_runtime_bridge import ProductionRuntimeBridgeV1
from app.services.selected_run_lifecycle import SelectedRunLedger
from app.services.unified_snapshot_contract import digest, encoded
from app.services.vnext_execution_profile import SOL_62_HIGH_V1
from tests import test_integrated_readback as cold
from tests.test_core_singleton_plan import _attempt
from tests.test_integrated_business_core import runtime_fixture
from tests.test_integrated_model_plan import _timeout
from tests.test_sol62_runtime_policy import plan as new_plan
from tests.test_c41_combined_retry import payload_for


@pytest.fixture(autouse=True)
def no_external_work(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('Sol62 local integration cannot perform network, DB or subprocess work')
    for owner, method in ((socket.socket, 'connect'), (socket.socket, 'connect_ex'),
                          (sqlite3, 'connect'), (subprocess, 'Popen'), (asyncio, 'create_subprocess_exec')):
        monkeypatch.setattr(owner, method, denied)


def profile_timeout(attempt):
    return dict(_timeout(attempt), execution_profile=SOL_62_HIGH_V1.contract,
                model=SOL_62_HIGH_V1.model, effort=SOL_62_HIGH_V1.effort)


@pytest.mark.parametrize(('market_timeout', 'outcome', 'business_skip', 'calls', 'complete'), [
    (False, 'PASS', False, 3, True),
    (True, 'PASS', False, 4, True),
    (False, 'TIMEOUT', False, 5, False),
    (False, 'REJECT', False, 3, False),
    (False, 'PASS', True, 2, False),
])
def test_new_profile_cold_complete_and_partial_chain_uses_actual_three_stage_receipts(
        monkeypatch, tmp_path, market_timeout, outcome, business_skip, calls, complete):
    # Reuse the same fictional input owners and the full existing artifact writer,
    # while selecting a genuinely new plan/profile and profile-bound timeouts.
    monkeypatch.setattr(cold, 'SOL_HIGH_V2', SOL_62_HIGH_V1)
    monkeypatch.setattr(cold, '_timeout', profile_timeout)
    cycle, plan, journal, ticker = cold.cold_fixture(monkeypatch, tmp_path,
        market_timeout=market_timeout, decision_outcome=outcome, business_skip=business_skip)
    before = {str(p): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    result = read_integrated_partition(cycle, plan=plan, invocation_journal=journal)
    assert plan.execution_profile == SOL_62_HIGH_V1.contract and plan.business_batch_size == 2
    assert result['physical_attempts'] == calls
    assert result['count'] == (2 if complete else 1)
    assert result['actual_model_stages'] == ['MARKET', BUSINESS, DECISION]
    assert result['separate_classification_model_calls'] == result['separate_b2_model_calls'] == 0
    assert before == {str(p): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    state = read_invocation_journal(journal.read_bytes())
    assert all(row['execution_profile'] == SOL_62_HIGH_V1.contract for row in state['bound'].values())
    assert all(proof['model'] == SOL_62_HIGH_V1.model for proofs in state['timeouts'].values() for proof in proofs)
    if not complete:
        assert result['unissued'] == [ticker]
        assert not (cycle/DECISION.lower()/ticker/'accepted.json').exists()


def admitted_budget(path, plan):
    market, subjects = next(iter(plan.cohort.market_subjects.items()))
    binding = retry.b2_retry_binding(plan, retry.ALL_MODEL_STAGE_TWO_RETRY_V2)
    now = datetime.now(timezone.utc)
    approval = registration.record_backend_approval(registration.ApprovalDecision(
        event_id='OFFLINE_SOL62', approved=True, user_message_sha256=digest('fictional-only'),
        effective_at=now-timedelta(seconds=1), expires_at=now+timedelta(hours=1), subjects=subjects))
    ledger = SelectedRunLedger(path=path/'campaign.jsonl', approval=approval, master_id='sol62-fixture',
        children={market: dict(generation=plan.cohort.source_generation, subjects=list(subjects))},
        provider_caps={}, max_http=0, max_models=retry.roster_model_ceiling(subjects,
            core_timeout_retry_mode=CORE_SINGLETON_RETRY_V2, retry_policy=retry.ALL_MODEL_STAGE_TWO_RETRY_V2,
            topology=INTEGRATED, execution_profile=SOL_62_HIGH_V1.contract), database_identity=None,
        staged_markets=True, runtime_cap={'endpoints': {'fixture': []}}, wallclock_seconds_max=3600,
        timeout_retry_market=market, b2_retry_policy=retry.ALL_MODEL_STAGE_TWO_RETRY_V2,
        core_timeout_retry_mode=CORE_SINGLETON_RETRY_V2, analysis_topology=INTEGRATED,
        execution_profile=SOL_62_HIGH_V1.contract)
    original = ledger._apply

    def apply(state, event, record):
        if event == 'OPEN':
            state['sources'] = {market: digest('fictional-owner')}
        return original(state, event, record)

    ledger._apply = apply
    ledger._event('MODEL_PLAN', market=market, sha256=plan.sha256, slots=len(plan.slots),
        slot_ids=[s.slot_id for s in plan.slots], slot_stages=binding['slot_stages'], b2_retry_binding=binding)
    return SolHighCallBudget(plan=plan, approved_max_invocations=binding['maximum'],
        approved_plan_sha256=plan.sha256, journal_path=path/'model-journal.jsonl', run_ledger=ledger,
        b2_retry_policy=retry.ALL_MODEL_STAGE_TWO_RETRY_V2)


def test_limited_us_roster_reserves_campaign_upper_bound_but_charges_actual_plan(tmp_path):
    plan = new_plan(14, 'us', limits=('fixture-013',))
    budget = admitted_budget(tmp_path, plan)
    assert len(plan.slots) == 21 and budget.maximum == 77
    assert budget.run_ledger.identity['max_models'] == 80
    assert len([s for s in plan.slots if s.stage == BUSINESS]) == 7
    assert 'fixture-013' not in {t for s in plan.slots if s.stage == DECISION for t in s.subjects}
    assert budget.journal.identity['maximum'] == 77


def issue_synthetic(budget, slot, serial, *, timed_out=False, ordinal=1):
    item = payload_for(budget.plan, slot)
    scope = budget.bound[slot.slot_id] if ordinal > 1 else budget.bind_stage(slot.stage, item)
    attempt = _attempt(serial, ordinal)
    if ordinal > 1:
        first = budget.attempts[slot.slot_id][0]
        attempt.update(prompt_sha256=first['prompt_sha256'], schema_sha256=first['schema_sha256'])
    budget.consume(None, slot.stage, item['payload_sha256'], slot_scope=scope, attempt=attempt)
    if timed_out:
        return budget.confirmed_timeout(slot.slot_id, profile_timeout(attempt))
    budget.record_acceptance(slot.slot_id, payload_sha256=item['payload_sha256'], output_sha256=digest(serial))


def test_real_kr_two_ledgers_close_business_singletons_and_decision_third_attempt(tmp_path):
    plan = new_plan(4)
    budget = admitted_budget(tmp_path, plan)
    market, first, second, *decisions = plan.slots
    issue_synthetic(budget, market, 1)
    assert issue_synthetic(budget, first, 2, timed_out=True)
    issue_synthetic(budget, second, 3)
    children = [s for s in plan.core_recovery_slots if s.retry_of_slot == first.slot_id]
    assert issue_synthetic(budget, children[0], 4, timed_out=True)
    issue_synthetic(budget, children[1], 5)
    issue_synthetic(budget, children[0], 6, ordinal=2)
    budget.close_core_recovery(first.slot_id, {})
    assert issue_synthetic(budget, decisions[0], 7, timed_out=True)
    for serial, slot in enumerate(decisions[1:], 8):
        issue_synthetic(budget, slot, serial)
    assert issue_synthetic(budget, decisions[0], 11, ordinal=2, timed_out=True)
    issue_synthetic(budget, decisions[0], 12, ordinal=3)
    journal = read_invocation_journal(budget.journal.path.read_bytes())
    ledger = budget.run_ledger.state()
    assert journal['physical_calls'] == ledger['model_total'] == 12
    assert journal['exhausted'] == {first.slot_id}  # Parent timeout stays recorded after child recovery.
    assert not journal['stopped'] and ledger['pending'] is None
    assert len(journal['attempts'][decisions[0].slot_id]) == 3
    assert journal['core_completed'] == ledger['core_completed']
    assert all(value['status'] == 'ACCEPTED' for value in journal['core_completed'][first.slot_id].values())
    assert all(scope['execution_profile'] == SOL_62_HIGH_V1.contract for scope in journal['bound'].values())
    assert all(proof['execution_profile'] == SOL_62_HIGH_V1.contract
        for rows in journal['timeouts'].values() for proof in rows)


def test_eight_subject_business_capture_and_actual_bridge_use_four_two_subject_calls(monkeypatch, tmp_path):
    initial_plan = new_plan(8)
    subjects = initial_plan.cohort.market_subjects['kr']
    session, _, output = runtime_fixture(monkeypatch, tmp_path/'fixture-seed', subjects=subjects)
    cohort = replace(initial_plan.cohort, run_id=session.gen, source_generation=session.source_gen)
    plan = compile_model_plan(cohort, topology=INTEGRATED, batch_local_dependencies=True,
        core_timeout_retry_mode=CORE_SINGLETON_RETRY_V2, execution_profile=SOL_62_HIGH_V1.contract)
    session._model_plan, session._frozen_cohort = plan, cohort
    del session.__dict__['batch_topology']
    session.captured.pop(BUSINESS)
    session.requests = tmp_path/'batch2-requests'
    requests = session.build(BUSINESS)
    assert [row['subjects'] for row in requests] == [list(s.subjects) for s in plan.slots if s.stage == BUSINESS]
    assert [len(row['subjects']) for row in requests] == [2, 2, 2, 2]
    budget = admitted_budget(tmp_path/'live-ledgers', plan)
    issue_synthetic(budget, plan.slots[0], 1)
    calls = []

    class FixtureModel:
        execution_profile = SOL_62_HIGH_V1
        call_budget = budget
        observations = {}

        async def request(self, payload, *, model, effort, timeout, stage, slot_scope):
            assert (model, effort, timeout, stage) == ('gpt-6.2-sol', 'high', 300, BUSINESS)
            assert slot_scope['execution_profile'] == SOL_62_HIGH_V1.contract
            attempt = _attempt(len(calls)+2)
            attempt.update(prompt_sha256=hashlib.sha256(payload['prompt'].encode()).hexdigest(),
                schema_sha256=hashlib.sha256(encoded(payload['response_schema'])).hexdigest())
            budget.consume(None, stage, digest(payload), slot_scope=slot_scope, attempt=attempt)
            calls.append(deepcopy(slot_scope))
            self.observations[None] = dict(stage=stage, request_sha256=digest(payload),
                invocation=attempt['attempt_id'], attempt=1,
                prompt_sha256=attempt['prompt_sha256'], schema_sha256=attempt['schema_sha256'])
            raw = {key: {t: deepcopy(rows[t]) for t in slot_scope['subjects']} for key, rows in output.items()}
            return encoded(raw)+b'\n'

    bridge = ProductionRuntimeBridgeV1(settings=None, sources=None, model=FixtureModel(),
        delivery=None, clock=None, execution_profile=SOL_62_HIGH_V1)

    async def exercise():
        return [await bridge._invoke(session, BUSINESS, request,
            tmp_path/'business-core'/f"model-{request['batch']}") for request in requests]

    rows = asyncio.run(exercise())
    assert len(rows) == len(calls) == 4 and set(session.cores) == set(session.arows) == set(subjects)
    assert budget.physical_calls == budget.run_ledger.state()['model_total'] == 5
    assert not budget.subject_partitions
    assert all(json.loads((tmp_path/'business-core'/f'model-{n}'/'attempt-1'/'receipt.json').read_bytes())[
        'classification'] == 'ACCEPTED' for n in range(1, 5))
