"""Multi-parent recovery and cold reconstruction keep both accounting owners exact."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.services.model_invocation_journal import ModelInvocationJournal
from app.services.model_timeout_retry import (
    ALL_MODEL_STAGE_ONE_RETRY_V1, authorized_scope, b2_retry_binding, timeout_omissions,
    verify_render_partition,
)
from app.services.production_runtime_bridge import ProductionRuntimeBridgeV1
from app.services.unified_snapshot_contract import digest
from tests.test_c41_combined_retry import payload_for
from tests.test_core_singleton_plan import _attempt, _ledger, _scope, _timeout, plan_for


@pytest.mark.parametrize('case', ['all_timeout', 'all_deadline', 'mixed'])
def test_multiple_failed_parents_restore_and_partition_all_subjects(tmp_path, case):
    plan = plan_for(5)
    binding = b2_retry_binding(plan, ALL_MODEL_STAGE_ONE_RETRY_V1)
    ledger = _ledger(tmp_path, plan, binding)
    journal = ModelInvocationJournal(tmp_path/'invocations.jsonl', plan_sha256=plan.sha256,
        maximum=binding['maximum'], b2_retry_policy=binding)
    serial = 0
    accepted_rows = []

    def state():
        return journal.transact('OPEN')

    def run(slot, *, timed_out=False):
        nonlocal serial
        serial += 1
        item = payload_for(plan, slot)
        scope = _scope(plan, binding, slot, state())
        scope['payload_sha256'] = digest(item['payload'])
        scope['build_receipt_sha256'] = digest(item)
        attempt = _attempt(serial)
        journal.transact('BIND', slot_id=slot.slot_id, scope=scope)
        intent = ledger.before_model(plan, scope, attempt=attempt)
        journal.transact('CONSUME', slot_id=slot.slot_id, attempt=attempt)
        if timed_out:
            journal.transact('TIMEOUT_CONFIRMED', slot_id=slot.slot_id, proof=_timeout(attempt))
            ledger.model_confirmed_timeout(intent, _timeout(attempt))
        else:
            pin = digest(('accepted', serial))
            journal.transact('ACCEPT', slot_id=slot.slot_id, attempt_id=attempt['attempt_id'], output_sha256=pin)
            ledger.result(intent, ok=True, model_output_sha256=pin)
            if slot.stage == 'CORE':
                accepted_rows.append(dict(batch=item['batch'], subjects=item['subjects'],
                    payload_sha256=scope['payload_sha256'], raw_sha256=pin, output={'synthetic': serial}))

    market, = [s for s in plan.slots if s.stage == 'MARKET']
    parents = [s for s in plan.slots if s.stage == 'CORE']
    run(market)
    for parent in parents:
        run(parent, timed_out=True)
    for parent in parents:
        skipped = {}
        for index, child in enumerate(s for s in plan.core_recovery_slots if s.retry_of_slot == parent.slot_id):
            if case == 'all_deadline' or case == 'mixed' and index == 2:
                skipped[child.slot_id] = 'NOT_ATTEMPTED_DEADLINE'
            else:
                run(child, timed_out=case == 'all_timeout' or index != 0)
        journal.transact('CORE_RECOVERY_CLOSED', slot_id=parent.slot_id, skipped=skipped)
        ledger.model_core_recovery_closed('us', parent.slot_id, skipped)

    captured = state()
    assert captured['core_completed'] == ledger.state()['core_completed']
    omitted = timeout_omissions(plan, captured['exhausted'], captured['bound'], captured['attempts'],
        core_completed=captured['core_completed'])
    assert len(omitted) == (3 if case == 'mixed' else 5)

    # The actual restore helper rebuilds accepted singleton context and verifies
    # the captured request/output pins. Timed-out or uncalled subjects stay absent.
    restored = []
    closed = []
    budget = SimpleNamespace(plan=plan, split_core=True, **{key: captured[key] for key in (
        'accepted', 'bound', 'attempts', 'exhausted', 'core_completed')})
    budget.request_slot = lambda stage, item: next(s for s in plan.all_slots
        if s.stage == stage and s.batch_id == item['batch'] and list(s.subjects) == item['subjects'])
    session = SimpleNamespace(
        accept=lambda stage, item, output: restored.extend(item['subjects']),
        build_core_recovery=lambda parent, child_batch_id, ticker: payload_for(plan,
            next(s for s in plan.core_recovery_slots if s.batch_id == child_batch_id)),
        mark_core_recovery=lambda parent, rows: closed.append((parent['batch'], rows)),
    )
    bridge = object.__new__(ProductionRuntimeBridgeV1)
    upstream = dict(rows=accepted_rows, core_completed=captured['core_completed'], unissued=omitted)
    bridge._restore_core_recovery(session, upstream, [payload_for(plan, s) for s in parents], budget)
    assert set(restored) == set(plan.cohort.market_subjects['us']) - set(omitted)
    assert len(closed) == len(parents)
    if accepted_rows:
        damaged = deepcopy(upstream)
        damaged['rows'][0]['raw_sha256'] = digest('altered output')
        with pytest.raises(ValueError, match='restored_wire_drift'):
            bridge._restore_core_recovery(session, damaged, [payload_for(plan, s) for s in parents], budget)

    for stage in ('A', 'B', 'B2'):
        for slot in (s for s in plan.slots if s.stage == stage):
            if not set(slot.subjects) - set(omitted):
                continue
            allowed, _ = authorized_scope(binding, slot.slot_id, state()['accepted'], state()['bound'],
                state()['core_completed'])
            assert set(allowed) <= set(slot.subjects) - set(omitted)
            run(slot)
    final = state()
    assert final['physical_calls'] == ledger.state()['model_total']
    messages = [dict(message_id=t, NO_SEND=True, text='Synthetic accepted result')
        for t in ('MARKET_US', *(t for t in plan.cohort.market_subjects['us'] if t not in omitted))]
    b2_rows = {s.subjects[0]: dict(result=dict(status='PASS', ticker=s.subjects[0],
        request_sha256=final['bound'][s.slot_id]['payload_sha256'],
        attempts=[dict(raw_sha256=final['accepted'][s.slot_id])]))
        for s in plan.slots if s.stage == 'B2' and s.subjects[0] not in omitted}
    verify_render_partition(messages=messages, subjects=plan.cohort.market_subjects['us'], slots=plan.slots,
        b2=dict(rows=b2_rows, unissued=omitted), journal=final, accepted_content_sha256=digest(messages), plan=plan)
    ledger._event('RENDER_MARKET', market='us', timeout_slots=sorted(final['exhausted']),
        result_sha256=digest(messages))
    assert ledger.state()['state'] == 'RENDERED_NO_SEND'
