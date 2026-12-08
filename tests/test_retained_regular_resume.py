"""Retained-prefix accounting and source re-admission, isolated synthetic evidence.

No original grants are resumed. Source-fixture creation uses only a temporary
SQLite database; the continuation boundary rejects every database/network call.
"""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import socket
import sqlite3
from types import SimpleNamespace

import pytest

from app.services import retained_regular_resume as retained
from app.services import prospective_class_c_owner as registration
from app.services.model_execution_plan import compile_model_plan, CORE_SINGLETON_RETRY_V2
from app.services.model_invocation_journal import read_invocation_journal
from app.services.model_timeout_retry import ALL_MODEL_STAGE_TWO_RETRY_V2, b2_retry_binding
from app.services.production_model_profile import SolHighCallBudget
from app.services.selected_run_lifecycle import SelectedRunLedger
from app.services.unified_snapshot_contract import digest, encoded
from app.services.vnext_execution_profile import SOL_HIGH_V2
from tests import test_c41_combined_retry as fixture, test_c22bf_timeout as attempts


def deny(*args, **kwargs):
    raise AssertionError('retained continuation must not collect or access an operating database')


def model_binding(slot, request, *, rejected=False):
    return dict(stage=slot.stage,batch_id=slot.batch_id,subjects=list(slot.subjects),security_ids=list(slot.security_ids),
        original_slot_id=digest('ORIGINAL:'+slot.slot_id),original_attempt_id='OLD-'+('b'*32),
        original_payload_sha256=request['payload_sha256'],output_sha256=digest({'accepted':slot.slot_id}),
        original_prompt_sha256=digest('prompt'),original_schema_sha256=digest('schema'),
        original_status='LOCAL_OUTPUT_REJECTED' if rejected else 'ACCEPTED',source_generation=slot.source_generation)


def synthetic_origin(tmp_path, plan, rows):
    """Only the upstream evidence verifier is substituted, not the two ledgers."""
    failed = tmp_path/'failed'
    failed.mkdir()
    terminal = failed/'terminal.json'
    terminal.write_bytes(encoded(dict(status='FAILED_NO_SEND',NO_SEND=True)))
    proof = dict(contract=retained.CONTRACT,market='us',original_run_id='ORIGINAL_FAILED',
        source_generation=plan.cohort.source_generation,request_plan_sha256=digest('source-plan'),models=rows)
    origin = object.__new__(retained.RetainedRegularOrigin)
    retained._ORIGINS[origin] = dict(pid=os.getpid(),proof=proof,proof_sha256=digest(proof),
        critical={str(terminal):sha256(terminal.read_bytes()).hexdigest()},run_root=failed,
        runtime_root=tmp_path/'original-runtime',source={'stocks':dict.fromkeys(plan.cohort.market_subjects['us'])},models={})
    return origin, terminal


def admitted(tmp_path, *, count=14):
    subjects = tuple(f'T{i:02d}' for i in range(count))
    base = fixture.plan_for('us',subjects)
    plan = compile_model_plan(replace(base.cohort,run_id='NEW_RETAINED_RUN'),topology='CANONICAL_PRODUCTION',
        batch_local_dependencies=True,core_timeout_retry_mode=CORE_SINGLETON_RETRY_V2,execution_profile=SOL_HIGH_V2.contract)
    # The production path pins exactly MARKET + five CORE; A starts fresh.
    slots = [slot for slot in plan.slots if slot.stage in ('MARKET','CORE')]
    models = [model_binding(slot,fixture.payload_for(plan,slot),rejected=slot.stage=='A') for slot in slots]
    origin, original = synthetic_origin(tmp_path,plan,models)
    now = datetime.now(timezone.utc)
    approval = registration.record_backend_approval(registration.ApprovalDecision(event_id='NEW_RETAINED_MASTER',approved=True,
        user_message_sha256=digest('SYNTHETIC_APPROVAL'),effective_at=now-timedelta(seconds=1),
        expires_at=now+timedelta(hours=4),subjects=subjects))
    policy = b2_retry_binding(plan,ALL_MODEL_STAGE_TWO_RETRY_V2)
    ledger = SelectedRunLedger(path=tmp_path/'new/campaign.jsonl',approval=approval,master_id='NEW_RETAINED_MASTER',
        children={'us':dict(generation=plan.cohort.source_generation,execution_generation=plan.cohort.run_id,subjects=list(subjects))},
        provider_caps={},max_http=0,max_models=policy['maximum'],database_identity=None,
        staged_markets=True,runtime_cap={'endpoints':{'synthetic':[]}},wallclock_seconds_max=16200,
        b2_retry_policy=ALL_MODEL_STAGE_TWO_RETRY_V2,core_timeout_retry_mode=CORE_SINGLETON_RETRY_V2,retained_origin=origin)
    receipt = dict(retained_origin_sha256=retained._ORIGINS[origin]['proof_sha256'],generation_id=plan.cohort.run_id,
        source_generation_id=plan.cohort.source_generation,subjects=list(subjects),request_plan_sha256=digest('source-plan'))
    ledger._event('RETAINED_SOURCE_ADMITTED',market='us',receipt=receipt)
    ledger._event('MODEL_PLAN',market='us',sha256=plan.sha256,slots=len(plan.slots),
        slot_ids=[slot.slot_id for slot in plan.slots],slot_stages=policy['slot_stages'],b2_retry_binding=policy,
        retained_slots=retained.map_retained_bindings(plan,models))
    budget = SolHighCallBudget(plan=plan,approved_max_invocations=policy['maximum'],approved_plan_sha256=plan.sha256,
        journal_path=tmp_path/'runtime/invocation-ledger'/plan.cohort.run_id/'events.jsonl',run_ledger=ledger,
        b2_retry_policy=ALL_MODEL_STAGE_TWO_RETRY_V2,retained_origin=origin)
    return plan,budget,origin,original


def lineage(binding, execution):
    return dict(contract=retained.LINEAGE,original_slot_id=binding['original_slot_id'],
        original_attempt_id=binding['original_attempt_id'],original_status=binding['original_status'],
        payload_sha256=binding['original_payload_sha256'],output_sha256=binding['output_sha256'],
        source_generation=binding['source_generation'],new_model_invocations=0,current_validation='PASS',
        new_execution_generation=execution)


def inherit(budget,slot,scope):
    value = lineage(budget.retained_slots[slot.slot_id],budget.plan.cohort.run_id)
    budget._journal_state('RETAINED_ACCEPT',slot_id=slot.slot_id,lineage=value)
    budget.run_ledger.inherit_retained(budget.plan,scope,value)


def test_real_dual_ledgers_retain_six_then_only_twenty_four_physical_calls(tmp_path,monkeypatch):
    for owner,name in ((socket.socket,'connect'),(sqlite3,'connect')):
        monkeypatch.setattr(owner,name,deny)
    plan,budget,origin,original = admitted(tmp_path)
    old = original.read_bytes()
    ordinal = 0
    for slot in plan.slots:
        request = fixture.payload_for(plan,slot)
        scope = budget.bind_stage(slot.stage,request)
        if slot.slot_id in budget.retained_slots:
            with pytest.raises(ValueError,match='used_or_budget_exhausted'):
                budget.consume(None,slot.stage,request['payload_sha256'],slot_scope=scope,attempt=attempts.attempt(999))
            inherit(budget,slot,scope)
        else:
            ordinal += 1
            budget.consume(None,slot.stage,request['payload_sha256'],slot_scope=scope,attempt=attempts.attempt(ordinal))
            budget.record_acceptance(slot.slot_id,payload_sha256=request['payload_sha256'],output_sha256=digest(slot.slot_id))
    journal = read_invocation_journal(budget.journal.path.read_bytes())
    ledger = budget.run_ledger
    state = ledger.state()
    assert journal['physical_calls'] == state['model_total'] == 24
    assert len(journal['accepted']) == 30 and len(journal['inherited']) == len(state['retained_models']) == 6
    assert len(journal['used']) == 24 and state['http_total'] == state['db_connection_attempts'] == 0
    # Exercise the production final partition gate with its real summary owner,
    # all fourteen accepted B2 bindings, and six nonphysical inherited outputs.
    from app.services.model_timeout_retry import verify_render_partition
    from app.services.monitoring_summary import summary_message, telegram_message_parts
    from app.services.regular_summary_presentation import project_regular_summary, REGULAR_ACTION_SUMMARY_V2
    from tests.test_step2_quality_summary import _detail
    subjects, generation = plan.cohort.market_subjects['us'], plan.cohort.run_id
    b2 = dict(rows={slot.subjects[0]:dict(result=dict(status='PASS',ticker=slot.subjects[0],
        request_sha256=journal['bound'][slot.slot_id]['payload_sha256'],
        attempts=[dict(raw_sha256=journal['accepted'][slot.slot_id])]))
        for slot in plan.slots if slot.stage == 'B2'})
    details = [_detail(ticker,generation) for ticker in subjects]
    for detail in details:
        detail['text'] = 'Synthetic retained-prefix detail '+detail['message_id']
    market = dict(message_id='MARKET_US',generation_id=generation,plan_sha256=digest('market'),
                  text='Synthetic retained market')
    roster = dict(market='us',generation=generation,rows=[dict(ticker=t,preopen={}) for t in subjects])
    roster['sha256'] = digest(roster)
    context = project_regular_summary(market='us',generation=generation,subjects=subjects,roster=roster,
        market_decision=dict(market='US',regime='MIXED'),cores={},decisions={},b2_rows=b2['rows'],
        presentation_version=REGULAR_ACTION_SUMMARY_V2)
    summary = summary_message(market='us',generation=generation,subjects=subjects,messages=details,omitted={},
        completed=plan.cohort.assessment_date,cutoff=plan.cohort.cutoff,market_message=market,
        presentation_version=REGULAR_ACTION_SUMMARY_V2,regular_context=context)
    messages = [market,summary,*details]
    for message in messages:
        message.update(NO_SEND=True,telegram_parts=telegram_message_parts(message))
    def final_check(value):
        verify_render_partition(messages=messages,subjects=subjects,slots=plan.slots,b2=b2,
            journal=value,accepted_content_sha256=digest(messages),plan=plan,include_summary=True,
            summary_presentation_version=REGULAR_ACTION_SUMMARY_V2)
    final_check(journal)
    assert len(messages) == 16
    changed = deepcopy(journal)
    inherited_slot = next(iter(changed['inherited']))
    changed['inherited'][inherited_slot]['new_execution_generation'] = 'ORIGINAL_FAILED'
    with pytest.raises(ValueError,match='retained_render_lineage'):
        final_check(changed)
    changed = deepcopy(journal)
    changed['used'].add(inherited_slot)
    with pytest.raises(ValueError,match='retained_render_scope'):
        final_check(changed)
    ledger._event('RENDER_MARKET',market='us',result_sha256=digest(messages))
    assert ledger.state()['state'] == 'RENDERED_NO_SEND'
    assert original.read_bytes() == old
    reloaded = SelectedRunLedger.attach_worker(ledger.worker_binding())
    assert reloaded.state()['model_total'] == 24 and reloaded.state()['retained_models'] == state['retained_models']
    assert budget.state()['remaining_planned_slots'] == 0


@pytest.mark.parametrize('event,value',[
    ('DB_INTENT',{}),('DB_OPEN',{}),('REGISTRATION',{}),('PHYSICAL_INTENT',{}),
    ('PLAN',{}),('CAPTURE',{}),('SOURCE',{}),('INTENT',{'kind':'HTTP'}),
])
def test_model_only_campaign_rejects_every_source_database_entry(tmp_path,event,value):
    _,budget,_,_ = admitted(tmp_path)
    before = budget.run_ledger.path.read_bytes()
    with pytest.raises(ValueError,match='no_financial_or_database_authority'):
        budget.run_ledger._event(event,**value)
    assert budget.run_ledger.path.read_bytes() == before


def test_retained_wrong_payload_never_releases_live_model(tmp_path):
    plan,budget,origin,original = admitted(tmp_path)
    slot = plan.slots[0]
    request = fixture.payload_for(plan,slot)
    scope = budget.bind_stage(slot.stage,request)
    value = lineage(budget.retained_slots[slot.slot_id],plan.cohort.run_id)
    value['output_sha256'] = digest('different model bytes')
    before = budget.journal.path.read_bytes()
    with pytest.raises(ValueError,match='lineage_drift'):
        budget._journal_state('RETAINED_ACCEPT',slot_id=slot.slot_id,lineage=value)
    assert budget.journal.path.read_bytes() == before
    original.write_text('{"status":"CHANGED"}')
    with pytest.raises(ValueError,match='critical_original_bytes_changed'):
        retained.verify_retained_origin(origin)
    assert budget.run_ledger.state()['model_total'] == 0


def test_source_readmission_uses_original_packet_owner_and_new_approval(tmp_path,monkeypatch):
    from tests.test_c22ad_lifecycle import admitted_source
    from app.services.scoped_monitoring_research import readmit_retained_regular_source
    from app.services.production_source_seal import corpus_index
    from app.services.production_monitoring_session import ProductionMonitoringSession
    source,old_owner,cohort,_,old_ledger,_ = admitted_source(tmp_path,monkeypatch)
    old_ledger.stop('ORIGINAL_STOP_MUST_REMAIN')
    original_bytes = old_ledger.path.read_bytes()
    original_source_sha = digest(source)
    failed = tmp_path/'original-source'
    (failed/'source').mkdir(parents=True)
    frozen = {'generation_id':cohort.source_generation}
    seal = dict(generation_id=cohort.source_generation,source_plan_sha256=digest(frozen),files=corpus_index(failed/'source'))
    seal['receipt_sha256'] = digest(seal)
    old_acceptance = old_owner.acceptance()
    proof = dict(contract=retained.CONTRACT,market='us',original_run_id=cohort.run_id,
        source_generation=cohort.source_generation,original_child_binding={'cutoff':cohort.cutoff},
        request_plan_sha256=digest('old_request_plan'),registration_sha256=old_acceptance['registration_sha256'],
        registration_capture_sha256=old_acceptance['registration_capture_receipt_sha256'],
        models=[{'stage':'CORE','subjects':['MU'],'security_ids':[cohort.subjects[0].security_id]}])
    origin = object.__new__(retained.RetainedRegularOrigin)
    retained._ORIGINS[origin] = dict(pid=os.getpid(),proof=proof,proof_sha256=digest(proof),critical={},
        source=source,run_root=failed,seal=seal,frozen=frozen)
    now = datetime.now(timezone.utc)
    approval = registration.record_backend_approval(registration.ApprovalDecision(event_id='NEW_MODEL_ONLY',approved=True,
        user_message_sha256=digest('SYNTHETIC_NEW_CONSENT'),effective_at=now-timedelta(seconds=1),
        expires_at=now+timedelta(hours=3),subjects=('MU',)))
    for owner,name in ((socket.socket,'connect'),(sqlite3,'connect')):
        monkeypatch.setattr(owner,name,deny)
    new_source,new_owner,new_cohort = readmit_retained_regular_source(origin=origin,approval=approval,
        execution_generation='NEW_RETAINED_EXECUTION',enabled=True)
    new_cohort.verify_source_owner(new_owner)
    assert new_source['stocks'] == source['stocks']
    assert new_source['prepared']['MU']['view_receipt'] == source['prepared']['MU']['view_receipt']
    assert new_source['prepared']['MU']['initial_chain']['execution_generation_id'] == 'NEW_RETAINED_EXECUTION'
    assert new_source['source_generation_id'] == source['source_generation_id']
    assert new_cohort.cutoff == cohort.cutoff
    assert new_owner.acceptance()['retained_origin_sha256'] == digest(proof)
    # Rebuild both execution identities through the actual production model
    # input path: the source age and model-visible economic inputs stay fixed.
    old_session = ProductionMonitoringSession(tmp_path/'old-model-input',market='us',generation_id=cohort.run_id,
        source=source,source_generation_id=cohort.source_generation,frozen_cohort=cohort,cohort_source_owner=old_owner,
        batch_local_dependencies=True,compact_model_input=True,core_recovery_enabled=True)
    new_session = ProductionMonitoringSession(tmp_path/'new-model-input',market='us',generation_id=new_cohort.run_id,
        source=new_source,source_generation_id=new_cohort.source_generation,frozen_cohort=new_cohort,
        cohort_source_owner=new_owner,batch_local_dependencies=True,compact_model_input=True,core_recovery_enabled=True)
    from tests.production_entrypoint_wire_fixture import raw_schema_response
    def unref(node, root):
        if isinstance(node,dict):
            if '$ref' in node:
                target = root
                for part in node['$ref'].removeprefix('#/').split('/'):
                    target = target[part.replace('~1','/').replace('~0','~')]
                return unref(target,root)
            return {k:unref(v,root) for k,v in node.items() if k != '$defs'}
        if isinstance(node,list):
            return [unref(value,root) for value in node]
        return node
    for stage in ('MARKET','CORE','A'):
        old_requests,new_requests = old_session.build(stage),new_session.build(stage)
        assert len(old_requests) == len(new_requests)
        for old_request,new_request in zip(old_requests,new_requests,strict=True):
            if stage == 'A':
                # A carries the new owner execution identity into model input.
                # This is a new physical A request, not a metadata-rebound replay.
                assert old_request['payload'] != new_request['payload']
                old_input = deepcopy(old_request['payload']['input'])
                for ticker, row in old_input.items():
                    assert row['source_use_projection']['execution_generation_id'] == cohort.run_id
                    row['source_use_projection']['execution_generation_id'] = new_cohort.run_id
                assert old_input == new_request['payload']['input']
            else:
                assert old_request['payload'] == new_request['payload']
            schema = old_request['payload']['response_schema']
            raw_output = raw_schema_response(unref(schema,schema))
            old_session.accept(stage,old_request,raw_output)
            new_session.accept(stage,new_request,raw_output)
    assert digest(source) == original_source_sha and old_ledger.path.read_bytes() == original_bytes
    registration.revoke_approval(approval)
    with pytest.raises(ValueError,match='live_operator_approval_required'):
        new_owner.source('us')


def test_retained_raw_revalidation_writes_lineage_without_attempt_or_financial_intent(tmp_path,monkeypatch):
    for owner,name in ((socket.socket,'connect'),(sqlite3,'connect')):
        monkeypatch.setattr(owner,name,deny)
    plan,budget,origin,original = admitted(tmp_path)
    slot = plan.slots[0]
    request = fixture.payload_for(plan,slot)
    output = {'accepted':slot.slot_id}
    raw = encoded(output)
    retained_row = retained._ORIGINS[origin]
    raw_path = tmp_path/'original-runtime/raw.json'
    raw_path.parent.mkdir()
    raw_path.write_bytes(raw)
    binding = budget.retained_slots[slot.slot_id]
    retained_row['models'][binding['original_slot_id']] = dict(request=deepcopy(request),output_path=raw_path)
    retained_row['critical'][str(raw_path)] = sha256(raw).hexdigest()
    observed = []
    session = SimpleNamespace(verify_model_build=lambda s,r: observed.append(('build',s)),
        accept=lambda s,r,o: observed.append(('accept',s,o)))
    budget.bind_stage(slot.stage,request)
    result = budget.replay_retained(session=session,stage=slot.stage,request=request,directory=tmp_path/'new-model-1')
    assert result['output'] == output and result['raw_sha256'] == sha256(raw).hexdigest()
    assert observed == [('build','MARKET'),('accept','MARKET',output)]
    assert (tmp_path/'new-model-1/retained-response.raw').read_bytes() == raw
    assert json.loads((tmp_path/'new-model-1/retained-revalidation.json').read_bytes())['new_model_invocations'] == 0
    assert budget.physical_calls == budget.run_ledger.state()['model_total'] == 0
    assert budget.journal.transact('OPEN')['attempts'] == {}
    assert budget.run_ledger.state()['db_connection_attempts'] == budget.run_ledger.state()['http_total'] == 0
    assert original.read_text() == encoded(dict(status='FAILED_NO_SEND',NO_SEND=True)).decode()


def test_retained_payload_drift_fails_before_any_acceptance_or_live_call(tmp_path):
    plan,budget,origin,_ = admitted(tmp_path)
    slot = plan.slots[0]
    request = fixture.payload_for(plan,slot)
    stored = deepcopy(request)
    request['payload']['prompt'] += ' changed'
    request['payload_sha256'] = digest(request['payload'])
    row = retained._ORIGINS[origin]
    binding = budget.retained_slots[slot.slot_id]
    row['models'][binding['original_slot_id']] = {'request':stored,'output_path':tmp_path/'must-not-read.raw'}
    budget.bind_stage(slot.stage,request)
    with pytest.raises(ValueError,match='rebuilt_prompt_drift'):
        budget.replay_retained(session=SimpleNamespace(verify_model_build=deny,accept=deny),
            stage=slot.stage,request=request,directory=tmp_path/'model-1')
    assert budget.physical_calls == 0 and not budget.accepted and not budget.inherited
    assert not (tmp_path/'model-1').exists()


def test_private_current_schedule_binding_checks_consumer_and_denies_reserved_window(tmp_path,monkeypatch):
    import subprocess
    source = tmp_path/'mcp'
    module = source/'app/services/research_schedule_priority.py'
    module.parent.mkdir(parents=True)
    module.write_text('# synthetic pinned schedule owner\n')
    policy = tmp_path/'policy.json'
    policy.write_text('{"protected_calendar":[{"synthetic":true}]}')
    python = tmp_path/'python'
    python.write_text('synthetic python, never executed')
    lease = tmp_path/'shared-lease'
    lease.write_bytes(b'')
    command = b'python research_job_worker.py --shared-lease synthetic\n'
    observation = tmp_path/'consumer-observation.json'
    receipt = dict(contract='tm-consumer-runtime-observation-v1',pid=12345,
        shared_lease_path=str(lease),policy_path=str(policy),policy_sha256=retained._pin(policy),
        command_sha256=sha256(command).hexdigest())
    observation.write_text(json.dumps(receipt));observation.chmod(0o600)
    config = dict(source=str(source),commit='synthetic-clean-commit',python=str(python),policy=str(policy),
        policy_sha256=retained._pin(policy),module_sha256=retained._pin(module),
        consumer_observation=str(observation),consumer_observation_sha256=retained._pin(observation))
    now = datetime.now(timezone.utc)
    ends = now + timedelta(hours=3)
    current_boundary = [ends]
    def check_output(args, **kwargs):
        if args[0] == '/bin/ps':
            return command
        if 'rev-parse' in args:
            return config['commit']+'\n'
        if 'status' in args:
            return ''
        raise AssertionError('Unexpected process invocation')
    def run(args, **kwargs):
        assert args[:3] == [str(python),'-IB','-c']
        assert 'protected_boundary' in args[3] and kwargs['timeout'] == 20
        return SimpleNamespace(stdout=json.dumps({'boundary':current_boundary[0].isoformat()}))
    monkeypatch.setattr(subprocess,'check_output',check_output)
    monkeypatch.setattr(subprocess,'run',run)
    result = retained._check_schedule(config,now,ends,shared_lease=lease)
    assert result['boundary'] == ends.isoformat()
    current_boundary[0] = now
    with pytest.raises(ValueError,match='installed_schedule_window_blocked'):
        retained._check_schedule(config,now,ends,shared_lease=lease)
    current_boundary[0] = ends
    with pytest.raises(ValueError,match='consumer_actual_lease_or_policy_mismatch'):
        retained._check_schedule(config,now,ends,shared_lease=tmp_path/'different-lease')
    policy.write_text('{"protected_calendar":[]}')
    with pytest.raises(ValueError,match='installed_schedule_file_pin_changed'):
        retained._check_schedule(config,now,ends,shared_lease=lease)
