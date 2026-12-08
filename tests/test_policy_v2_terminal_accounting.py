"""Real model/campaign journals reach finalization for deadline-only omissions.

Stage responses are synthetic envelopes: this tests completion accounting, not
economic acceptance or a grant to replay a real Source.
"""
import asyncio
from types import SimpleNamespace

import pytest

from app.services import model_timeout_retry as retry, research_no_send_run as research
from app.services.model_invocation_journal import read_invocation_journal
from app.services.model_execution_plan import compile_model_plan
from app.services.research_artifact_budget import ResearchArtifactBudget, artifact_scope
from app.services.unified_runtime_v2 import StageResultV2
from app.services.unified_snapshot_contract import digest
from app.services.vnext_execution_profile import SOL_HIGH_V1, SOL_HIGH_V2
from tests.test_c41_combined_retry import offline as offline, payload_for
from tests.test_c22bf_timeout import attempt
from tests.test_model_retry_v2 import accept_before, admitted, proof
from tests.test_c22z_dynamic_model_plan import cohort


@pytest.mark.parametrize('case', ['initial_not_attempted', 'child_not_attempted',
                                  'child_retry_not_attempted', 'child_timeout'])
def test_v2_core_omissions_close_without_inventing_calls(tmp_path, monkeypatch, case):
    from app.services import research_artifact_budget
    monkeypatch.setattr(research_artifact_budget.os, 'statvfs',
        lambda path: SimpleNamespace(f_bavail=32 * 1024**2, f_frsize=1024))
    plan, budget, _ = admitted(tmp_path, ('AAA', 'BBB'), core=True)
    accept_before(plan, budget, 'CORE')
    parent = next(s for s in plan.slots if s.stage == 'CORE')
    item = payload_for(plan, parent)
    parent_scope = budget.bind_stage('CORE', item)
    serial = 100

    def timed_out(slot, scope, ordinal=1):
        nonlocal serial
        serial += 1
        active = attempt(serial, ordinal)
        budget.consume(None, 'CORE', scope['payload_sha256'], slot_scope=scope, attempt=active)
        return budget.confirmed_timeout(slot.slot_id, proof(active))

    if case == 'initial_not_attempted':
        budget.close_unstarted_slot(parent.slot_id, 'NOT_ATTEMPTED_DEADLINE')
    else:
        assert timed_out(parent, parent_scope)
        skipped, retry_children = {}, []
        for child in plan.core_recovery_slots:
            if case == 'child_not_attempted':
                skipped[child.slot_id] = 'NOT_ATTEMPTED_DEADLINE'
                continue
            scope = budget.bind_stage('CORE', payload_for(plan, child))
            assert timed_out(child, scope)
            if case == 'child_retry_not_attempted':
                skipped[child.slot_id] = 'RETRY_NOT_ATTEMPTED_DEADLINE'
            else:
                retry_children.append((child, scope))
        for child, scope in retry_children:
            assert not timed_out(child, scope, 2)
        budget.close_core_recovery(parent.slot_id, skipped)

    state = read_invocation_journal(budget.journal.path.read_bytes())
    omitted = retry.timeout_omissions(plan, state['exhausted'], state['bound'], state['attempts'],
        core_completed=state['core_completed'], not_attempted=state['not_attempted'],
        deferred_not_attempted=state['deferred_not_attempted'])
    messages = [dict(message_id='MARKET_US', NO_SEND=True, text='Synthetic accepted market')]
    b2 = dict(rows={}, unissued=omitted)
    retry.verify_render_partition(messages=messages, subjects=('AAA', 'BBB'), slots=plan.slots,
        b2=b2, journal=state, accepted_content_sha256=digest(messages), plan=plan)
    binding = dict(run_id=plan.cohort.run_id, market='us', source_generation=plan.cohort.source_generation,
        message_ids=['MARKET_US', 'AAA', 'BBB'])
    snapshot = dict(child_binding=binding, collection=dict(market='us',
        production_envelope=dict(generation_id=plan.cohort.run_id),
        monitoring_input=dict(source_generation_id=plan.cohort.source_generation)))

    async def stage(request, directory):
        output = {'B2': b2, 'VALIDATE': dict(content_sha256=digest(messages)),
                  'RENDER': dict(messages=messages)}.get(request['stage'], {})
        return StageResultV2(run_id=plan.cohort.run_id, generation_id=plan.cohort.run_id,
            stage=request['stage'], snapshot_sha256=digest(snapshot), request_sha256=digest(request),
            status='PASS', output=output)

    bridge = SimpleNamespace(child=SimpleNamespace(plan=plan, market='us'), child_binding=binding,
        model=SimpleNamespace(call_budget=budget), snapshot=lambda: snapshot, stage=stage)
    target = tmp_path / 'cycle' / plan.cohort.run_id
    artifacts = ResearchArtifactBudget(roots={target: 'result'})

    async def complete():
        with artifact_scope(artifacts):
            return await research._run(bridge, target, local_output_rejection=False, artifacts=artifacts)

    result = asyncio.run(complete())
    assert result['status'] == research.PARTIAL, result.get('error_chain')
    assert result['unissued'] == omitted and result['messages'] == messages
    expected_calls = {'initial_not_attempted': 1, 'child_not_attempted': 2,
                      'child_retry_not_attempted': 4, 'child_timeout': 6}[case]
    assert state['physical_calls'] == budget.run_ledger.state()['model_total'] == expected_calls
    budget.run_ledger._event('RENDER_MARKET', market='us', timeout_slots=sorted(state['exhausted']),
        result_sha256=digest(messages))
    assert budget.run_ledger.state()['state'] == 'RENDERED_NO_SEND'


@pytest.mark.parametrize('retry_started', [False, True])
def test_v2_unattempted_closure_stops_on_campaign_receipt_failure(tmp_path, monkeypatch, retry_started):
    plan, budget, _ = admitted(tmp_path, ('AAA',))
    accept_before(plan, budget, 'B2')
    slot = plan.slots[-1]
    scope = budget.bind_stage('B2', payload_for(plan, slot))
    if retry_started:
        active = attempt(100)
        budget.consume(None, 'B2', scope['payload_sha256'], slot_scope=scope, attempt=active)
        assert budget.confirmed_timeout(slot.slot_id, proof(active))
    count = budget.physical_calls

    def failed(*args):
        raise OSError('synthetic campaign receipt unavailable')

    event = 'model_retry_not_attempted' if retry_started else 'model_slot_not_attempted'
    monkeypatch.setattr(budget.run_ledger, event, failed)
    close = budget.close_deferred_retry if retry_started else budget.close_unstarted_slot
    with pytest.raises(OSError, match='synthetic campaign receipt unavailable'):
        close(slot.slot_id, 'NOT_ATTEMPTED_DEADLINE')
    state = read_invocation_journal(budget.journal.path.read_bytes())
    assert state['stopped'] and budget.stopped
    assert state['physical_calls'] == count == budget.run_ledger.state()['model_total']
    assert budget.run_ledger.state()['state'] == 'STOPPED_NO_SEND'
    with pytest.raises(ValueError, match='stopped|failed'):
        budget.bind_stage('B2', payload_for(plan, slot))


@pytest.mark.parametrize('profile,policy', [
    (SOL_HIGH_V2, retry.ALL_MODEL_STAGE_ONE_RETRY_V1),
    (SOL_HIGH_V1, retry.ALL_MODEL_STAGE_TWO_RETRY_V2),
])
def test_new_and_legacy_model_plan_cannot_cross_bind_retry_authority(profile, policy):
    plan = compile_model_plan(cohort(1, 0), topology='CANONICAL_PRODUCTION',
        batch_local_dependencies=True, execution_profile=profile.contract)
    original = plan.sha256
    with pytest.raises(ValueError, match='model_retry_execution_profile_mismatch'):
        retry.b2_retry_binding(plan, policy)
    assert plan.sha256 == original
