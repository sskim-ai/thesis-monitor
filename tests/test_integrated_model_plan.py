"""Real plan and append-only ledgers; inert Source admission, no model calls."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.services import prospective_class_c_owner as registration
from app.services.analysis_topology import BUSINESS, DECISION, INTEGRATED
from app.services.model_execution_plan import compile_model_plan, ModelExecutionPlan, CORE_SINGLETON_RETRY_V2
from app.services.model_invocation_journal import ModelInvocationJournal
from app.services.model_timeout_retry import (
    ALL_MODEL_STAGE_TWO_RETRY_V2, b2_retry_binding, retry_policy_limits, roster_model_ceiling,
    timeout_omissions, verify_render_partition,
)
from app.services.selected_run_lifecycle import SelectedRunLedger
from app.services.unified_snapshot_contract import digest
from app.services.vnext_execution_profile import SOL_HIGH_V2
from tests.test_core_singleton_plan import plan_for, _scope, _attempt


def integrated_plan(n, market='us', limits=()):
    cohort = replace(plan_for(n, market).cohort, limitation_subjects=tuple(sorted(limits)))
    return compile_model_plan(cohort, topology=INTEGRATED, batch_local_dependencies=True,
        core_timeout_retry_mode=CORE_SINGLETON_RETRY_V2, execution_profile=SOL_HIGH_V2.contract)


@pytest.mark.parametrize(('market', 'n', 'initial', 'maximum'), [
    ('kr', 8, 12, 46), ('us', 14, 20, 78), ('kr', 1, 3, 9), ('us', 100, 135, 537),
])
def test_integrated_initial_and_retry_slots_bind_same_ceiling(market, n, initial, maximum):
    plan = integrated_plan(n, market)
    assert len(plan.slots) == initial
    assert set(s.stage for s in plan.slots) == {'MARKET', BUSINESS, DECISION}
    assert len(plan.core_recovery_slots) == n
    assert all(s.stage == BUSINESS for s in plan.core_recovery_slots)
    assert retry_policy_limits(ALL_MODEL_STAGE_TWO_RETRY_V2, plan=plan)[2] == maximum
    assert b2_retry_binding(plan, ALL_MODEL_STAGE_TWO_RETRY_V2)['maximum'] == maximum
    assert roster_model_ceiling(range(n), topology=INTEGRATED,
        core_timeout_retry_mode=CORE_SINGLETON_RETRY_V2,
        retry_policy=ALL_MODEL_STAGE_TWO_RETRY_V2) == maximum
    assert ModelExecutionPlan.from_dict(plan.to_dict()) == plan
    for slot in (s for s in plan.slots if s.stage == DECISION):
        parent, = [plan.slot(d) for d in slot.dependencies]
        assert parent.stage == BUSINESS and set(slot.subjects) <= set(parent.subjects)
    assert not any(s.stage in ('CORE', 'A', 'B', 'B2') for s in plan.all_slots)


def test_limited_subject_retains_business_but_has_no_investment_decision_call():
    plan = integrated_plan(14, limits=('fixture-013',))
    assert len(plan.slots) == 19
    assert 'fixture-013' in {t for s in plan.slots if s.stage == BUSINESS for t in s.subjects}
    assert 'fixture-013' not in {t for s in plan.slots if s.stage == DECISION for t in s.subjects}
    assert b2_retry_binding(plan, ALL_MODEL_STAGE_TWO_RETRY_V2)['maximum'] == 75


def _ledger(path, plan, binding):
    now = datetime.now(timezone.utc)
    market, subjects = next(iter(plan.cohort.market_subjects.items()))
    approval = registration.record_backend_approval(registration.ApprovalDecision(
        event_id='FIXTURE_THREE_STAGE', approved=True, user_message_sha256=digest('fixture'),
        effective_at=now-timedelta(seconds=1), expires_at=now+timedelta(hours=1), subjects=subjects))
    ledger = SelectedRunLedger(path=path, approval=approval, master_id='three-stage-fixture',
        children={market: dict(generation=plan.cohort.source_generation, subjects=list(subjects))},
        provider_caps={}, max_http=0, max_models=binding['maximum'], database_identity=None,
        staged_markets=True, runtime_cap={'endpoints': {'fixture': []}}, wallclock_seconds_max=3600,
        b2_retry_policy=ALL_MODEL_STAGE_TWO_RETRY_V2, core_timeout_retry_mode=CORE_SINGLETON_RETRY_V2,
        analysis_topology=INTEGRATED)
    original = ledger._apply

    def apply(state, event, record):
        if event == 'OPEN':
            state['sources'] = {market: digest('offline-fixture-owner')}
        return original(state, event, record)

    ledger._apply = apply
    ledger._event('MODEL_PLAN', market=market, sha256=plan.sha256, slots=len(plan.slots),
        slot_ids=[s.slot_id for s in plan.slots], slot_stages=binding['slot_stages'], b2_retry_binding=binding)
    return ledger


def _timeout(attempt):
    return dict(attempt_id=attempt['attempt_id'], prompt_sha256=attempt['prompt_sha256'],
        schema_sha256=attempt['schema_sha256'], event_sha256=digest('fixture-event'),
        policy_version=ALL_MODEL_STAGE_TWO_RETRY_V2, timeout_seconds=300,
        elapsed_seconds=300, started_at='2026-12-10T07:00:00+00:00', ended_at='2026-12-10T07:05:00+00:00',
        worker_group_reaped=True, remote_completion_and_billing='UNOBSERVED', error='TRANSPORT_TIMEOUT')


@pytest.mark.parametrize('missing', [False, True])
def test_real_ledgers_recover_business_and_consume_only_three_real_model_stages(tmp_path, missing):
    plan = integrated_plan(5)
    binding = b2_retry_binding(plan, ALL_MODEL_STAGE_TWO_RETRY_V2)
    journal = ModelInvocationJournal(tmp_path/'journal.jsonl', plan_sha256=plan.sha256,
        maximum=binding['maximum'], b2_retry_policy=binding)
    ledger = _ledger(tmp_path/'campaign.jsonl', plan, binding)

    def read():
        return journal.transact('OPEN')

    def issue(slot, n, timed_out=False):
        scope = _scope(plan, binding, slot, read())
        journal.transact('BIND', slot_id=slot.slot_id, scope=scope)
        attempt = _attempt(n)
        key = ledger.before_model(plan, scope, attempt=attempt)
        journal.transact('CONSUME', slot_id=slot.slot_id, attempt=attempt)
        if timed_out:
            journal.transact('TIMEOUT_CONFIRMED', slot_id=slot.slot_id, proof=_timeout(attempt))
            ledger.model_confirmed_timeout(key, _timeout(attempt))
        else:
            pin = digest(('fixture-result', n))
            journal.transact('ACCEPT', slot_id=slot.slot_id, attempt_id=attempt['attempt_id'], output_sha256=pin)
            ledger.result(key, ok=True, model_output_sha256=pin)

    market, first, second = plan.slots[:3]
    issue(market, 1)
    issue(first, 2)
    issue(second, 3, timed_out=True)
    children = [s for s in plan.core_recovery_slots if s.retry_of_slot == second.slot_id]
    issue(children[0], 4)
    skipped = {children[1].slot_id: 'NOT_ATTEMPTED_DEADLINE'} if missing else {}
    if not missing:
        issue(children[1], 5)
    journal.transact('CORE_RECOVERY_CLOSED', slot_id=second.slot_id, skipped=skipped)
    ledger.model_core_recovery_closed('us', second.slot_id, skipped)
    absent = children[1].subjects[0] if missing else None
    for n, slot in enumerate((s for s in plan.slots if s.stage == DECISION), 10):
        if slot.subjects[0] != absent:
            issue(slot, n)
    state = read()
    omitted = timeout_omissions(plan, state['exhausted'], state['bound'], state['attempts'],
        core_completed=state['core_completed'])
    assert set(omitted) == ({absent} if absent else set())
    assert state['physical_calls'] == ledger.state()['model_total']
    assert all(v['stage'] in ('MARKET', BUSINESS, DECISION) for v in state['bound'].values())
    assert state['core_completed'] == ledger.state()['core_completed']
    rows = {}
    for slot in (s for s in plan.slots if s.stage == DECISION and s.subjects[0] != absent):
        t = slot.subjects[0]
        receipt = dict(model_stage=DECISION, model_dispatch_authority=False, separate_b2_model_call=False,
            integrated_slot_id=slot.slot_id, integrated_payload_sha256=state['bound'][slot.slot_id]['payload_sha256'],
            integrated_raw_sha256=state['accepted'][slot.slot_id], request_sha256=digest(('derived-view', t)))
        rows[t] = dict(render_receipt=receipt, result=dict(status='PASS', ticker=t,
            request_sha256=receipt['request_sha256'], render_receipt_sha256=digest(receipt),
            integrated_execution=dict(slot_id=slot.slot_id, payload_sha256=receipt['integrated_payload_sha256'],
                raw_sha256=receipt['integrated_raw_sha256'])))
    messages = [dict(message_id=t, text='Fixture', NO_SEND=True) for t in ('MARKET_US', *sorted(rows))]
    verify_render_partition(messages=messages, subjects=plan.cohort.market_subjects['us'], slots=plan.slots,
        b2=dict(rows=rows, unissued=omitted), journal=state, accepted_content_sha256=digest(messages), plan=plan)
    ledger._event('RENDER_MARKET', market='us', timeout_slots=sorted(state['exhausted']), result_sha256=digest(messages))
    assert ledger.state()['state'] == 'RENDERED_NO_SEND'
    target = next(iter(rows.values()))['result']
    target['integrated_execution']['payload_sha256'] = digest('tampered')
    with pytest.raises(ValueError, match='accepted_decision_drift'):
        verify_render_partition(messages=messages, subjects=plan.cohort.market_subjects['us'], slots=plan.slots,
            b2=dict(rows=rows, unissued=omitted), journal=state, accepted_content_sha256=digest(messages), plan=plan)
