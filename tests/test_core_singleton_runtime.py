"""Original bridge, timeout worker receipts and both ledgers; no real model or I/O."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from app.services import research_no_send_run as research
from app.services.model_invocation_journal import read_invocation_journal
from app.services.model_timeout_retry import ALL_MODEL_STAGE_ONE_RETRY_V1, authorized_scope, b2_retry_binding
from app.services.production_b2_execution import ModelTransportError
from app.services.production_model_profile import SolHighCallBudget
from app.services.production_runtime_bridge import ProductionRuntimeBridgeV1
from app.services.vnext_execution_profile import SOL_HIGH_V1
from tests import test_c41_combined_retry as transport_fixture
from tests.test_c41_combined_retry import offline
from tests.test_core_singleton_plan import _ledger, plan_for


@pytest.mark.parametrize('case', ['success', 'recover_left', 'recover_right', 'deadline', 'budget',
                                  'late_build', 'late_transport', 'uncertain', 'unreaped', 'auth'])
def test_frozen_core_child_order_and_consumer_subset(tmp_path, monkeypatch, case):
    plan = plan_for(5)
    binding = b2_retry_binding(plan, ALL_MODEL_STAGE_ONE_RETRY_V1)
    ledger = _ledger(tmp_path, plan, binding)
    runtime = tmp_path/'runtime'
    journal = runtime/'invocation-ledger'/plan.cohort.run_id/'events.jsonl'
    budget = SolHighCallBudget(plan=plan, approved_max_invocations=binding['maximum'], approved_plan_sha256=plan.sha256,
        journal_path=journal, run_ledger=ledger, b2_retry_policy=ALL_MODEL_STAGE_ONE_RETRY_V1)
    outcomes = {
        'success': ['pass', 'pass'], 'recover_left': ['timeout', 'pass', 'pass', 'timeout', 'timeout'],
        'recover_right': ['timeout', 'pass', 'timeout', 'timeout', 'pass'],
        'deadline': ['timeout', 'pass'], 'budget': ['timeout', 'pass'],
        'late_build': ['timeout', 'pass'], 'late_transport': ['timeout', 'pass'],
        'uncertain': ['ambiguous'], 'unreaped': ['timeout'], 'auth': ['auth'],
    }
    recorded = []
    model = transport_fixture.transport(tmp_path, monkeypatch, budget, runtime, iter(['pass', *outcomes[case]]), recorded)
    if case == 'unreaped':
        clean = model._reap_worker_group

        async def group(process, owned, deadline):
            if model.total == 2:
                return False, 'CHECK_INTERRUPTED'
            return await clean(process, owned, deadline)

        monkeypatch.setattr(model, '_reap_worker_group', group)
    if case == 'budget':
        monkeypatch.setattr(budget, 'can_consume_core_recovery', lambda: False)
    if case in ('late_build', 'late_transport'):
        remaining = iter([True] * (1 if case == 'late_build' else 2))
        monkeypatch.setattr(research, 'core_recovery_has_time', lambda: next(remaining, False))
    bridge = ProductionRuntimeBridgeV1(settings=None, sources=None, model=model, delivery=None, clock=None,
        execution_profile=SOL_HIGH_V1)
    parents = [slot for slot in plan.slots if slot.stage == 'CORE']
    accepted, closures = [], []

    def accept(stage, item, output):
        accepted.append((stage, item['batch'], tuple(item['subjects'])))

    def build_child(parent, *, child_batch_id, ticker):
        child, = [s for s in plan.core_recovery_slots if s.batch_id == child_batch_id]
        assert child.subjects == (ticker,)
        assert plan.slot(child.retry_of_slot).subjects == tuple(parent['subjects'])
        return transport_fixture.payload_for(plan, child)

    session = SimpleNamespace(gen=plan.cohort.run_id,
        accept=accept, verify_model_build=lambda *a: None, build_core_recovery=build_child,
        mark_core_recovery=lambda original, rows: closures.append((original['batch'], rows)))

    async def run():
        loop = asyncio.get_running_loop()

        async def execute(stage, operation):
            bound = research._split_stage_deadline(research.stage_deadline(plan, stage), 600)
            end = loop.time() + (100 if case == 'deadline' and stage == 'CORE' else 16200)
            timer = research._StageTimer(bound, loop, end, len(plan.core_recovery_slots))
            token = research._stage_timer.set(timer)
            try:
                async with timer.timeout:
                    return await operation()
            finally:
                research._stage_timer.reset(token)

        market, = [slot for slot in plan.slots if slot.stage == 'MARKET']
        await execute('MARKET', lambda: bridge._invoke(session, 'MARKET', transport_fixture.payload_for(plan, market),
            tmp_path/'market'))
        captured = [transport_fixture.payload_for(plan, slot) for slot in parents]
        return await execute('CORE', lambda: bridge._run_core_recovery(session, captured, budget, tmp_path/'core'))

    if case in ('uncertain', 'unreaped', 'auth'):
        with pytest.raises(ModelTransportError):
            asyncio.run(run())
        assert [row['stage'] for row in recorded] == ['MARKET', 'CORE']
        assert not budget.core_completed and not (tmp_path/'core'/'core-recovery.json').exists()
        return

    rows = asyncio.run(run())
    assert [row['slot_scope']['slot_id'] for row in recorded[1:3]] == [slot.slot_id for slot in parents]
    assert all(row['ordinal'] == 1 for row in recorded)
    state = read_invocation_journal(journal.read_bytes())
    assert state['physical_calls'] == len(recorded) == ledger.state()['model_total']
    first_a, = [slot for slot in plan.slots if slot.stage == 'A' and slot.batch_id == parents[0].batch_id]
    allowed, dependencies = authorized_scope(binding, first_a.slot_id, state['accepted'], state['bound'], state['core_completed'])
    assert allowed == {'success':list(parents[0].subjects), 'recover_left':[parents[0].subjects[0]],
        'recover_right':[parents[0].subjects[-1]], 'deadline':[], 'budget':[],
        'late_build':[], 'late_transport':[]}[case]
    assert budget.core_completed == ledger.state()['core_completed']
    assert bool(budget.core_completed) == bool(closures)
    with pytest.raises(ValueError, match='campaign_restart_not_allowed'):
        SolHighCallBudget(plan=plan, approved_max_invocations=binding['maximum'], approved_plan_sha256=plan.sha256,
            journal_path=journal, run_ledger=ledger, b2_retry_policy=ALL_MODEL_STAGE_ONE_RETRY_V1)
    assert len(recorded) == ledger.state()['model_total']
    if allowed:
        item = transport_fixture.payload_for(plan, first_a)
        if case != 'success':
            with pytest.raises(ValueError, match='consumer_subset'):
                budget.bind_stage('A', item)
        scope = budget.bind_stage('A', item | {'subjects': allowed})
        assert scope['subjects'] == allowed and scope['dependency_outputs'] == dependencies
    if case != 'success':
        receipt = json.loads((tmp_path/'core'/'core-recovery.json').read_bytes())['parents'][parents[0].slot_id]
        assert receipt['parent_status'] == 'TIMED_OUT_REPLACED_BY_CHILDREN'
        assert receipt['parent_timeout']['worker_group_reaped'] is True
        assert set(receipt['subjects']) == set(parents[0].subjects)
        assert len(rows) == 1 + len(allowed)
        if case in ('deadline', 'budget', 'late_build', 'late_transport'):
            assert [row['stage'] for row in recorded] == ['MARKET', 'CORE', 'CORE']
            reason = 'NOT_ATTEMPTED_BUDGET' if case == 'budget' else 'NOT_ATTEMPTED_DEADLINE'
            assert all(row['status'] == reason for row in receipt['subjects'].values())
        else:
            assert all(row['parent']['subject_attempt_ordinal'] == 2 for row in receipt['subjects'].values())
            assert all(row['parent']['parent_prompt_sha256'] == receipt['parent_timeout']['prompt_sha256']
                       for row in receipt['subjects'].values())
