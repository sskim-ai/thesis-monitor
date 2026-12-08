"""Independent subject-isolation accounting across the actual V2 journals.

Only source admission and model responses are synthetic. All planning, scope,
call-budget, invocation journal and selected-run ledger transitions are real.
"""
from copy import deepcopy

import pytest

from app.services.model_invocation_journal import read_invocation_journal
from app.services.model_subject_partition import CONTRACT, partition_omissions
from app.services.model_timeout_retry import (
    authorized_scope, dependency_skips, verify_render_partition,
)
from app.services.unified_snapshot_contract import digest
from tests import test_c41_combined_retry as requests
from tests.test_c41_combined_retry import offline as offline
from tests.test_model_retry_v2 import admitted

SUBJECTS = ('AAA', 'BBB', 'CCC', 'DDD', 'EEE', 'FFF')
ORDER = ('MARKET', 'CORE', 'A', 'B', 'B2')


def attempt_for(n):
    return dict(attempt_id='isolation-'+f'{n:032x}', ordinal=1,
                prompt_sha256=digest(['prompt', n]), schema_sha256=digest('schema'))


def request_for(plan, budget, slot):
    subjects, deps = authorized_scope(budget.b2_retry_policy, slot.slot_id,
        budget.accepted, budget.bound, budget.core_completed, budget.subject_partitions)
    request = requests.payload_for(plan, slot)
    request['subjects'] = subjects
    request['payload']['input'] = dict(subjects=subjects, dependency_outputs=deps)
    request['payload_sha256'] = digest(request['payload'])
    return request


def call(plan, budget, slot, n, rejected=None, classification='SEMANTIC_REJECT'):
    request = request_for(plan, budget, slot)
    scope = budget.bind_stage(slot.stage, request)
    attempt = attempt_for(n)
    budget.consume(None, slot.stage, request['payload_sha256'], slot_scope=scope, attempt=attempt)
    raw_hash = digest(['original-model-response', slot.slot_id, n])
    if rejected:
        errors = {t: dict(classification=classification, errors=['synthetic output rejection']) for t in rejected}
        good = [t for t in scope['subjects'] if t not in errors]
        report = dict(stage=slot.stage, requested_subjects=scope['subjects'], accepted_subjects=good,
                      rejected=errors, request_sha256=request['payload_sha256'])
        proof = dict(contract=CONTRACT, stage=slot.stage, slot_id=slot.slot_id,
            request_sha256=request['payload_sha256'], response_sha256=raw_hash,
            validation_receipt_sha256=digest(report), attempt_id=attempt['attempt_id'], attempts=1,
            prompt_sha256=attempt['prompt_sha256'], schema_sha256=attempt['schema_sha256'],
            requested_subjects=scope['subjects'], accepted_subjects=good, rejected=errors)
        budget.record_subject_partition(slot.slot_id, proof)
    else:
        budget.record_acceptance(slot.slot_id, payload_sha256=request['payload_sha256'], output_sha256=raw_hash)
    return scope


def finish_schedule(tmp_path, failures):
    plan, budget, _ = admitted(tmp_path, SUBJECTS, core=True)
    seen, skipped = {}, set()
    for index, slot in enumerate(plan.slots, 1):
        omissions = dependency_skips(budget.b2_retry_policy, budget.exhausted,
                                    budget.core_completed, budget.subject_partitions)
        if slot.slot_id in omissions:
            skipped.add(slot.slot_id)
            continue
        failure = failures.get((slot.stage, slot.batch_id))
        seen[slot.slot_id] = call(plan, budget, slot, index,
            rejected=failure[0] if failure else None, classification=failure[1] if failure else 'SEMANTIC_REJECT')
    return plan, budget, seen, skipped


def verify_terminal(plan, budget):
    original_bytes = budget.journal.path.read_bytes()
    state = read_invocation_journal(original_bytes)
    omission = partition_omissions(plan, state['subject_partitions'], state['bound'], state['attempts'])
    messages = [dict(message_id=ticker, NO_SEND=True, text='Synthetic accepted text')
                for ticker in ('MARKET_US', *(t for t in SUBJECTS if t not in omission))]
    b2 = dict(rows={slot.subjects[0]: dict(result=dict(status='PASS', ticker=slot.subjects[0],
        request_sha256=state['bound'][slot.slot_id]['payload_sha256'],
        attempts=[dict(raw_sha256=state['accepted'][slot.slot_id])]))
        for slot in plan.slots if slot.stage == 'B2' and slot.subjects[0] not in omission}, unissued=omission)
    verify_render_partition(messages=messages, subjects=SUBJECTS, slots=plan.slots,
        b2=b2, journal=state, accepted_content_sha256=digest(messages), plan=plan)
    budget.run_ledger._event('RENDER_MARKET', market='us', result_sha256=digest(messages),
        partition_slots=sorted(state['subject_partitions']))
    assert budget.run_ledger.state()['state'] == 'RENDERED_NO_SEND'
    assert budget.run_ledger.state()['pending'] is None
    assert state['physical_calls'] == budget.run_ledger.state()['model_total']
    assert not state['retry_used'] and not state['exhausted']
    assert budget.run_ledger.state()['http_total'] == 0
    # Cold reads are deterministic and cannot rewrite the immutable model journal.
    assert read_invocation_journal(original_bytes) == state
    assert budget.journal.path.read_bytes() == original_bytes
    return state, omission


@pytest.mark.parametrize('stage', ('CORE', 'A', 'B'))
@pytest.mark.parametrize('classification', ('SEMANTIC_REJECT', 'PROVIDER_SCHEMA_FAILURE'))
def test_single_row_rejection_preserves_healthy_rows_and_all_other_batches(tmp_path, stage, classification):
    plan, budget, seen, skipped = finish_schedule(tmp_path, {(stage, 1): (['BBB'], classification)})
    assert len(budget.subject_partitions) == 1
    failed_slot = next(slot for slot in plan.slots if slot.stage == stage and slot.batch_id == 1)
    assert budget.accepted[failed_slot.slot_id] == budget.subject_partitions[failed_slot.slot_id]['response_sha256']
    for slot in plan.slots:
        if slot.stage == 'B2' and slot.subjects == ('BBB',):
            assert slot.slot_id in skipped and slot.slot_id not in budget.used
        elif slot.stage != 'MARKET' and ORDER.index(slot.stage) > ORDER.index(stage):
            assert seen[slot.slot_id]['subjects'] == [t for t in slot.subjects if t != 'BBB']
    assert skipped == {slot.slot_id for slot in plan.slots if slot.stage == 'B2' and slot.subjects == ('BBB',)}
    state, omissions = verify_terminal(plan, budget)
    assert set(omissions) == {'BBB'}
    assert omissions['BBB']['classification'] == classification
    assert state['physical_calls'] == len(plan.slots)-1


@pytest.mark.parametrize('stage', ('CORE', 'A', 'B'))
def test_unparseable_entire_batch_does_not_stop_the_other_batch(tmp_path, stage):
    plan, budget, seen, skipped = finish_schedule(tmp_path,
        {(stage, 1): (['AAA', 'BBB', 'CCC'], 'RESPONSE_FORM_FAILURE')})
    for slot in plan.slots:
        if slot.stage in ('A', 'B', 'B2') and ORDER.index(slot.stage) > ORDER.index(stage) and set(slot.subjects) <= {'AAA','BBB','CCC'}:
            assert slot.slot_id in skipped and slot.slot_id not in budget.bound
        elif slot.stage == 'B2':
            assert slot.slot_id in seen
    state, omissions = verify_terminal(plan, budget)
    assert set(omissions) == {'AAA', 'BBB', 'CCC'}
    assert all(row['classification'] == 'RESPONSE_FORM_FAILURE' for row in omissions.values())
    assert state['physical_calls'] == len(plan.slots)-len(skipped)


def test_multiple_stage_rejections_are_attributed_to_each_first_failure(tmp_path):
    plan, budget, seen, skipped = finish_schedule(tmp_path,
        {('CORE', 1): (['CCC'], 'PROVIDER_SCHEMA_FAILURE'),
         ('A', 1): (['BBB'], 'SEMANTIC_REJECT'),
         ('B', 2): (['EEE'], 'SEMANTIC_REJECT')})
    state, omissions = verify_terminal(plan, budget)
    assert {ticker: row['status'] for ticker, row in omissions.items()} == {
        'CCC':'CORE_PROVIDER_SCHEMA_FAILURE', 'BBB':'A_SEMANTIC_REJECTED', 'EEE':'B_SEMANTIC_REJECTED'}
    surviving = {slot.subjects[0] for slot in plan.slots if slot.stage == 'B2' and slot.slot_id in state['accepted']}
    assert surviving == {'AAA', 'DDD', 'FFF'}
    assert state['physical_calls'] == len(plan.slots)-3


def test_downstream_scope_cannot_reintroduce_a_rejected_subject(tmp_path):
    plan, budget, _ = admitted(tmp_path, SUBJECTS, core=True)
    for n, slot in enumerate(plan.slots, 1):
        if slot.stage == 'A':
            break
        call(plan, budget, slot, n,
             rejected=['BBB'] if slot.stage == 'CORE' and slot.batch_id == 1 else None)
    first_a = next(slot for slot in plan.slots if slot.stage == 'A' and slot.batch_id == 1)
    wrong = requests.payload_for(plan, first_a)
    before = budget.journal.path.read_bytes()
    with pytest.raises(ValueError, match='consumer_subset_drift'):
        budget.bind_stage('A', wrong)
    assert budget.journal.path.read_bytes() == before
    valid = request_for(plan, budget, first_a)
    assert valid['subjects'] == ['AAA','CCC']
    bound = budget.bind_stage('A', valid)
    assert bound['subjects'] == ['AAA','CCC']


@pytest.mark.parametrize('fault', ('request_sha256', 'requested_subjects', 'response_sha256', 'classification'))
def test_invalid_partition_proof_never_settles_the_pending_physical_call(tmp_path, fault):
    plan, budget, _ = admitted(tmp_path, SUBJECTS, core=True)
    market, first = plan.slots[:2]
    call(plan, budget, market, 1)
    request = request_for(plan, budget, first)
    scope = budget.bind_stage('CORE', request)
    attempt = attempt_for(2)
    budget.consume(None, 'CORE', request['payload_sha256'], slot_scope=scope, attempt=attempt)
    proof = dict(contract=CONTRACT, stage='CORE', slot_id=first.slot_id,
        request_sha256=request['payload_sha256'], response_sha256=digest('raw'),
        validation_receipt_sha256=digest('validation'), attempt_id=attempt['attempt_id'], attempts=1,
        prompt_sha256=attempt['prompt_sha256'], schema_sha256=attempt['schema_sha256'],
        requested_subjects=['AAA','BBB','CCC'], accepted_subjects=['AAA','CCC'],
        rejected={'BBB':dict(classification='SEMANTIC_REJECT', errors=['test rejection'])})
    if fault == 'requested_subjects': proof[fault] = ['AAA','BBB','CCC','UNREQUESTED']
    elif fault == 'classification': proof['rejected']['BBB'][fault] = 'SOURCE_OWNER_DRIFT'
    else: proof[fault] = 'not-a-hash' if fault == 'response_sha256' else digest('wrong')
    before = budget.journal.path.read_bytes()
    with pytest.raises(ValueError):
        budget.record_subject_partition(first.slot_id, proof)
    assert budget.journal.path.read_bytes() == before
    state = read_invocation_journal(before)
    assert first.slot_id not in state['accepted'] and not state['subject_partitions']
    assert budget.run_ledger.state()['pending'] == budget.run_intents[first.slot_id]
