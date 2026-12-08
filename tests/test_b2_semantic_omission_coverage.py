"""Synthetic final coverage controls for exact, non-timeout B2 omissions."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.services.model_timeout_retry import (
    B2_SEMANTIC_REJECTED, semantic_omissions, timeout_omissions, verify_tail_coverage,
)
from app.services.unified_snapshot_contract import digest


def binding(slots):
    return {slot.slot_id: {
        'slot_id': slot.slot_id, 'stage': slot.stage, 'subjects': slot.subjects,
        'payload_sha256': digest(('request', slot.slot_id)),
    } for slot in slots}


def model_attempt(slot, ordinal):
    return dict(attempt_id=f'case-{slot}-{ordinal}-' + digest((slot, ordinal))[:32], ordinal=ordinal,
                prompt_sha256=digest(('prompt', slot)), schema_sha256=digest(('schema', slot)))


def scenario(rejected_ticker, *, ordinal=1):
    plan = SimpleNamespace(slots=tuple(SimpleNamespace(slot_id=f'b2-{t}', stage='B2', subjects=(t,))
                                      for t in ('AAA', 'BBB', 'CCC')))
    bound = binding(plan.slots)
    rejected_slot = f'b2-{rejected_ticker}'
    other_ticker = next(s.subjects[0] for s in plan.slots if s.slot_id != rejected_slot)
    exhausted = {f'b2-{other_ticker}'}
    attempts = {
        slot.slot_id: [model_attempt(slot.slot_id, i) for i in range(1, count + 1)]
        for slot in plan.slots
        for count in (2 if slot.slot_id in exhausted else ordinal if slot.slot_id == rejected_slot else 1,)
    }
    semantic_rejected = {rejected_slot: dict(
        attempts=ordinal, request_sha256=bound[rejected_slot]['payload_sha256'],
        authorization_sha256=digest('authorization'), response_sha256=digest('response'),
        failure_receipt_sha256=digest('receipt'),
        semantic_errors=['V2_CLOSED_SHAPE_OR_BRANCH_PREDICATE', '$:no_anyOf_match'],
        **{key: value for key, value in attempts[rejected_slot][-1].items() if key != 'ordinal'})}
    timeout = timeout_omissions(plan, exhausted, bound, attempts)
    semantic = semantic_omissions(plan, semantic_rejected, bound, attempts)
    output = {'rows': {t: object() for t in {'AAA', 'BBB', 'CCC'} - set(timeout) - set(semantic)},
              'unissued': {**timeout, **semantic}}
    return plan, output, dict(exhausted=exhausted, bound=bound, attempts=attempts,
                              semantic_rejected=semantic_rejected)


@pytest.mark.parametrize('ticker', ('AAA', 'BBB', 'CCC'))
@pytest.mark.parametrize('ordinal', (1, 2))
def test_timeout_and_semantic_omissions_partition_the_original_cohort(ticker, ordinal):
    plan, b2, scope = scenario(ticker, ordinal=ordinal)
    omitted = verify_tail_coverage(b2, plan, **scope)
    assert len(b2['rows']) == 1
    assert omitted[ticker]['status'] == B2_SEMANTIC_REJECTED
    assert omitted[ticker]['attempts'] == ordinal
    timeout_ticker, = set(omitted) - {ticker}
    assert omitted[timeout_ticker]['status'] == 'B2_UNISSUED_TIMEOUT'
    assert 'semantic_errors' not in omitted[timeout_ticker]
    assert omitted[ticker]['semantic_errors'][-1] == '$:no_anyOf_match'


@pytest.mark.parametrize('mutation', ('reason', 'receipt', 'missing_other_row', 'accepted_rejected', 'overlap',
                                      'slot', 'ticker', 'request', 'attempt', 'incomplete_proof'))
def test_coverage_cannot_relabel_or_transplant_a_rejection(mutation):
    plan, b2, scope = scenario('BBB')
    changed = deepcopy(b2)
    if mutation == 'reason':
        changed['unissued']['BBB']['status'] = 'B2_UNISSUED_TIMEOUT'
    elif mutation == 'receipt':
        changed['unissued']['BBB']['failure_receipt_sha256'] = digest('other receipt')
    elif mutation == 'missing_other_row':
        changed['rows'].clear()
    elif mutation == 'accepted_rejected':
        changed['rows']['BBB'] = object()
    elif mutation == 'overlap':
        scope['exhausted'].add('b2-BBB')
        attempt = model_attempt('b2-BBB', 2)
        scope['attempts']['b2-BBB'].append(attempt)
        scope['semantic_rejected']['b2-BBB'].update(attempts=2, attempt_id=attempt['attempt_id'])
    elif mutation == 'slot':
        scope['semantic_rejected']['b2-unfrozen'] = scope['semantic_rejected'].pop('b2-BBB')
    elif mutation == 'ticker':
        scope['bound']['b2-BBB']['subjects'] = ('AAA',)
    elif mutation == 'request':
        scope['semantic_rejected']['b2-BBB']['request_sha256'] = digest('other request')
    elif mutation == 'incomplete_proof':
        scope['semantic_rejected']['b2-BBB'].pop('attempts')
    else:
        scope['semantic_rejected']['b2-BBB']['attempt_id'] = scope['attempts']['b2-AAA'][0]['attempt_id']
    with pytest.raises(ValueError):
        verify_tail_coverage(changed, plan, **scope)
