from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.services import prospective_class_c_owner as registration
from app.services.model_execution_plan import (
    CORE_SINGLETON_RETRY, CohortSubject, FrozenCohort, ModelExecutionPlan, compile_model_plan, validate_slot_scope,
)
from app.services.model_invocation_journal import ModelInvocationJournal, read_invocation_journal
from app.services.model_timeout_retry import (
    ALL_MODEL_STAGE_ONE_RETRY_V1, authorized_scope, b2_retry_binding, core_recovery_lineage,
    dependency_skips, roster_model_ceiling, timeout_omissions, verify_render_partition,
)
from app.services.selected_run_lifecycle import SelectedRunLedger
from app.services.unified_snapshot_contract import digest


def plan_for(n, market='us', *, reverse=False, enabled=True):
    cutoff = '2026-12-03T06:30:00+00:00'
    subjects = tuple(CohortSubject(market,f'fixture-{i:03d}',f'{market}:{i}',cutoff,digest(i)) for i in range(n))
    cohort = FrozenCohort('fixture-run','fixture-source','2026-12-03',cutoff,cutoff,
                          subjects[::-1] if reverse else subjects,((market,digest(market)),),digest('features'))
    return compile_model_plan(cohort,topology='CANONICAL_PRODUCTION',batch_local_dependencies=True,
                              core_timeout_retry_mode=CORE_SINGLETON_RETRY if enabled else None)


@pytest.mark.parametrize(('market','size','initial','maximum'), [('kr',8,18,41),('us',14,30,69),('us',100,203,472),('kr',1,5,10)])
def test_plan_reserves_conditional_slots_without_changing_initial_scope(market,size,initial,maximum):
    plan = plan_for(size,market)
    legacy = plan_for(size,market,enabled=False)
    assert plan.slots == legacy.slots
    assert len(plan.slots) == initial
    assert len(plan.core_recovery_slots) == size
    assert not set(plan.slots) & set(plan.core_recovery_slots)
    assert len({s.batch_id for s in plan.all_slots if s.stage == 'CORE'}) == len(plan.core_recovery_slots)+sum(
        s.stage == 'CORE' for s in plan.slots)
    assert b2_retry_binding(plan,ALL_MODEL_STAGE_ONE_RETRY_V1)['maximum'] == maximum
    assert roster_model_ceiling(range(size),core_timeout_retry_mode=plan.core_timeout_retry_mode) == maximum
    assert plan.sha256 == plan_for(size,market,reverse=True).sha256
    assert plan == ModelExecutionPlan.from_dict(plan.to_dict())
    assert legacy.to_dict() == ModelExecutionPlan.from_dict(legacy.to_dict()).to_dict()
    altered = replace(plan,core_recovery_slots=plan.core_recovery_slots[:-1])
    with pytest.raises(ValueError,match='drift'):
        altered.validate()


def _attempt(n, ordinal=1):
    return dict(attempt_id='fixture-'+f'{n:032x}',ordinal=ordinal,prompt_sha256=digest(n),schema_sha256=digest('schema'))


def _timeout(attempt):
    return dict(attempt_id=attempt['attempt_id'],prompt_sha256=attempt['prompt_sha256'],schema_sha256=attempt['schema_sha256'],
                event_sha256=digest('fixture-event'),elapsed_seconds=600,started_at='2026-12-03T07:00:00+00:00',
                ended_at='2026-12-03T07:10:00+00:00',worker_group_reaped=True,
                remote_completion_and_billing='UNOBSERVED',error='TRANSPORT_TIMEOUT')


def _scope(plan, binding, slot, state):
    subjects, deps = authorized_scope(binding,slot.slot_id,state['accepted'],state['bound'],state['core_completed'])
    result = dict(plan_sha256=plan.sha256,cohort_sha256=plan.cohort.sha256,slot_id=slot.slot_id,market=slot.market,
        stage=slot.stage,batch_id=slot.batch_id,subjects=subjects,
        security_ids=[sid for ticker,sid in zip(slot.subjects,slot.security_ids,strict=True) if ticker in subjects],
        source_generation=slot.source_generation,execution_profile=slot.execution_profile,
        payload_sha256=digest(slot.slot_id),build_receipt_sha256=digest('fixture-build'),dependency_outputs=deps)
    if slot.retry_of_slot:
        result['core_recovery'] = core_recovery_lineage(binding,slot.slot_id,state['bound'],state['timeouts'])
    validate_slot_scope(plan,result)
    return result


def _ledger(root, plan, binding):
    now = datetime.now(timezone.utc)
    subjects = plan.cohort.market_subjects['us']
    approval = registration.record_backend_approval(registration.ApprovalDecision(event_id='FIXTURE_CORE_RETRY',
        approved=True,user_message_sha256=digest('fixture'),effective_at=now-timedelta(seconds=1),
        expires_at=now+timedelta(hours=1),subjects=subjects))
    ledger = SelectedRunLedger(path=root/'campaign.jsonl',approval=approval,master_id='fixture-ledger',
        children={'us':dict(generation=plan.cohort.source_generation,subjects=list(subjects))},provider_caps={},max_http=0,
        max_models=binding['maximum'],database_identity=None,staged_markets=True,runtime_cap={'endpoints':{'fixture':[]}},
        wallclock_seconds_max=3600,b2_retry_policy=ALL_MODEL_STAGE_ONE_RETRY_V1,
        core_timeout_retry_mode=CORE_SINGLETON_RETRY)
    # Only admission is inert. Both append-only state machines apply the real model events.
    original = ledger._apply

    def apply(state,event,record):
        if event == 'OPEN':
            state['sources'] = {'us':digest('offline-fixture-owner')}
        return original(state,event,record)

    ledger._apply = apply
    ledger._event('MODEL_PLAN',market='us',sha256=plan.sha256,slots=len(plan.slots),
        slot_ids=[s.slot_id for s in plan.slots],slot_stages=binding['slot_stages'],b2_retry_binding=binding)
    return ledger


@pytest.mark.parametrize('subsequent', ['timeout','skip','both_pass'])
def test_confirmed_core_recovery_keeps_subset_and_physical_attempts_exact(tmp_path, subsequent):
    plan = plan_for(5)
    binding = b2_retry_binding(plan,ALL_MODEL_STAGE_ONE_RETRY_V1)
    journal = ModelInvocationJournal(tmp_path/'invocations.jsonl',plan_sha256=plan.sha256,maximum=binding['maximum'],
                                    b2_retry_policy=binding)
    ledger = _ledger(tmp_path,plan,binding)

    def read():
        return journal.transact('OPEN')

    def run(slot, n, *, timed_out=False):
        scope = _scope(plan,binding,slot,read())
        attempt = _attempt(n)
        journal.transact('BIND',slot_id=slot.slot_id,scope=scope)
        key = ledger.before_model(plan,scope,attempt=attempt)
        journal.transact('CONSUME',slot_id=slot.slot_id,attempt=attempt)
        if timed_out:
            journal.transact('TIMEOUT_CONFIRMED',slot_id=slot.slot_id,proof=_timeout(attempt))
            ledger.model_confirmed_timeout(key,_timeout(attempt))
        else:
            pin = digest(f'fixture-result-{n}')
            journal.transact('ACCEPT',slot_id=slot.slot_id,attempt_id=attempt['attempt_id'],output_sha256=pin)
            ledger.result(key,ok=True,model_output_sha256=pin)
        return scope

    market, first, second = plan.slots[:3]
    run(market,1)
    run(second,2,timed_out=True)
    one,two = [s for s in plan.core_recovery_slots if s.retry_of_slot == second.slot_id]
    with pytest.raises(ValueError,match='dependency_gap'):
        journal.transact('BIND',slot_id=one.slot_id,scope=_scope(plan,binding,one,read()))
    run(first,3)
    with pytest.raises(ValueError,match='retry_unavailable'):
        journal.transact('RETRY_ATTEMPT',slot_id=second.slot_id,attempt=_attempt(4,ordinal=2))
    k = run(one,4)
    assert k['core_recovery']['parent_attempt'] == _attempt(2)['attempt_id']
    assert k['core_recovery']['subject_attempt_ordinal'] == 2
    skipped = {}
    if subsequent == 'skip':
        skipped[two.slot_id] = 'NOT_ATTEMPTED_DEADLINE'
    else:
        run(two,5,timed_out=subsequent == 'timeout')
    journal.transact('CORE_RECOVERY_CLOSED',slot_id=second.slot_id,skipped=skipped)
    ledger.model_core_recovery_closed('us',second.slot_id,skipped)
    resolved = read()['core_completed']
    assert ledger.state()['core_completed'] == resolved
    assert resolved[second.slot_id][one.subjects[0]]['status'] == 'ACCEPTED'
    for n,stage in enumerate(('A','B','B2'),start=6):
        scope = next(s for s in plan.slots if s.stage == stage and one.subjects[0] in s.subjects)
        used = run(scope,n)['subjects']
        assert used == list(one.subjects if subsequent != 'both_pass' or stage == 'B2' else second.subjects)
        if stage in ('A','B'):
            alternate = next(s for s in plan.slots if s.stage == stage and s.batch_id == first.batch_id)
            run(alternate,n+4)
    state = read_invocation_journal(journal.path.read_bytes())
    omission = timeout_omissions(plan,state['exhausted'],state['bound'],state['attempts'],core_completed=resolved)
    expected = None if subsequent == 'both_pass' else 'NOT_ATTEMPTED_DEADLINE' if skipped else 'CORE_UNISSUED_TIMEOUT'
    assert (omission.get(two.subjects[0],{}).get('status')) == expected
    assert state['physical_calls'] == ledger.state()['model_total']
    assert second.slot_id in state['exhausted'] and second.slot_id not in state['accepted']
    assert bool(dependency_skips(binding,state['exhausted'],resolved)) is (expected is not None)
    remaining = [s for s in plan.slots if s.stage=='B2' and s.slot_id not in state['used'] and s.subjects[0] not in omission]
    for n,slot in enumerate(remaining,start=30):
        run(slot,n)
    state = read()
    messages = [dict(message_id=t,NO_SEND=True,text='Fixture result') for t in (
        'MARKET_US',*(t for t in plan.cohort.market_subjects['us'] if t not in omission))]
    results = {s.subjects[0]:dict(result=dict(status='PASS',ticker=s.subjects[0],
        request_sha256=state['bound'][s.slot_id]['payload_sha256'],attempts=[dict(raw_sha256=state['accepted'][s.slot_id])]))
        for s in plan.slots if s.stage=='B2' and s.subjects[0] not in omission}
    b2 = dict(rows=results,unissued=omission)
    verify_render_partition(messages=messages,subjects=plan.cohort.market_subjects['us'],slots=plan.slots,b2=b2,
        journal=state,accepted_content_sha256=digest(messages),plan=plan)
    ledger._event('RENDER_MARKET',market='us',timeout_slots=sorted(state['exhausted']),result_sha256=digest(messages))
    assert ledger.state()['state'] == 'RENDERED_NO_SEND'
    with pytest.raises(ValueError,match='parallel_or_exhausted'):
        journal.transact('CONSUME',slot_id=one.slot_id,attempt=_attempt(20))
