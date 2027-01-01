"""Clean integrated QC prefix replay through the existing model/campaign owners.

A new QC generation retains completed MARKET/BUSINESS_CORE model bytes only.
Never reopen a consumed ID, synthesize old authorizations, or reuse a DECISION
whose prompt is bound to the old execution generation. No dispatch port here.
"""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import re

_ISSUE = object()
ORDER = ('MARKET', 'BUSINESS_CORE', 'INVESTMENT_DECISION')
LINEAGE = 'retained-model-revalidated-v1'
_FIELDS = {'stage','batch_id','subjects','security_ids','original_slot_id','original_attempt_id',
           'original_payload_sha256','output_sha256','original_prompt_sha256','original_schema_sha256',
           'original_status','source_generation'}


def require(condition, reason):
    if not condition:
        raise ValueError('qc_resume_' + reason)


def prefix_stages(stage):
    require(stage in ORDER[1:], 'only_business_or_investment_stage_supported')
    return ORDER[:ORDER.index(stage)]


def validate_retained_slots(slots):
    require(isinstance(slots,dict) and bool(slots), 'retained_slots_required')
    for slot, value in slots.items():
        require(isinstance(value,dict) and set(value)==_FIELDS and value['stage'] in ORDER[:2]
                and value['original_status']=='ACCEPTED'
                and isinstance(value['subjects'],list) and len(value['subjects'])==len(value['security_ids'])
                and len(set(value['subjects']))==len(value['subjects'])
                and (bool(value['subjects']) if value['stage']=='BUSINESS_CORE' else value['subjects']==[])
                and all(isinstance(pin,str) and re.fullmatch('[a-f0-9]{64}',pin)
                    for pin in (slot,*(value[k] for k in ('original_slot_id','original_payload_sha256',
                        'output_sha256','original_prompt_sha256','original_schema_sha256')))), 'retained_binding_invalid')


def map_retained_bindings(plan, models):
    result = {}
    for model in models:
        matches = [s for s in plan.slots if s.stage==model['stage'] and s.batch_id==model['batch_id']
            and list(s.subjects)==model['subjects'] and list(s.security_ids)==model['security_ids']
            and s.source_generation==model['source_generation']]
        require(len(matches)==1 and matches[0].slot_id not in result, 'new_plan_prefix_scope_changed')
        result[matches[0].slot_id]=deepcopy(model)
    validate_retained_slots(result)
    return result


def validate_retained_lineage(lineage, binding, scope):
    validate_retained_slots({scope['slot_id']:binding})
    expected=dict(contract=LINEAGE, original_slot_id=binding['original_slot_id'],
        original_attempt_id=binding['original_attempt_id'], original_status='ACCEPTED',
        payload_sha256=binding['original_payload_sha256'], output_sha256=binding['output_sha256'],
        source_generation=binding['source_generation'], new_model_invocations=0,
        current_validation='PASS', new_execution_generation=lineage.get('new_execution_generation'))
    require(lineage==expected and bool(expected['new_execution_generation'])
            and all(scope.get(k)==binding[k] for k in ('stage','subjects','security_ids','source_generation'))
            and scope['payload_sha256']==binding['original_payload_sha256'], 'retained_lineage_changed')


class ResumeOrigin:
    def __init__(self, proof, critical, models, *, issuance=None):
        require(issuance is _ISSUE, 'verified_parent_required')
        self.pid=os.getpid()
        from app.services.unified_snapshot_contract import digest
        self.proof, self.critical, self.models=proof,critical,models
        self.proof_sha256=digest(proof)

    def verify(self):
        from app.services.quality_comparison_origin import _pin
        from app.services.unified_snapshot_contract import digest
        require(self.pid==os.getpid() and digest(self.proof)==self.proof_sha256, 'proof_changed')
        require(all(_pin(Path(p))==h for p,h in self.critical.items()), 'original_bytes_changed')
        return deepcopy(self.proof)


def _retained_prompt_proof_fields(rows, *, kis_night_policy):
    from app.services.integrated_market_guidance import (COMPACT_MARKET_PROMPT_REVISIONS,
        retained_market_prompt_revision)
    fields={'retained_market_v1':False}
    core_prompt_revisions=set()
    for row in rows:
        if row['stage']=='MARKET':
            payload=row['request']['payload']
            prose=payload['prompt'].rsplit('\nFROZEN_CONTEXT:\n',1)[0]
            revision=retained_market_prompt_revision(prose,payload['input'],
                kis_night_policy=kis_night_policy)
            require(revision in ('legacy-v1','legacy-v2',*COMPACT_MARKET_PROMPT_REVISIONS),
                'market_prompt_revision_unknown')
            fields['retained_market_v1']=revision=='legacy-v1'
            if revision in COMPACT_MARKET_PROMPT_REVISIONS:
                fields['retained_market_prompt_revision']=revision
        elif row['stage']=='BUSINESS_CORE':
            from app.services.integrated_business_core import retained_core_prompt_revision
            revision=retained_core_prompt_revision(row['request']['payload']['prompt'])
            require(revision in ('pre-s0','s0','s1','s1.1','s1.2'), 'core_prompt_revision_unknown')
            core_prompt_revisions.add(revision)
    require(len(core_prompt_revisions)<=1, 'mixed_core_prompt_revisions')
    # Preserve the exact proof layout/digest for preexisting MARKET/CORE revisions.
    if core_prompt_revisions and core_prompt_revisions!={'pre-s0'}:
        fields['retained_core_prompt_revision']=next(iter(core_prompt_revisions))
    return fields


def apply_verified_prompt_revisions(session, proof):
    """Set selectors only on an existing verified resume path, never fresh calls."""
    from app.services.integrated_market_guidance import COMPACT_MARKET_PROMPT_REVISIONS
    session.retained_market_v1=proof['retained_market_v1']
    require(type(session.retained_market_v1) is bool, 'market_prompt_revision_unknown')
    if 'retained_market_prompt_revision' in proof:
        revision=proof['retained_market_prompt_revision']
        require(revision in COMPACT_MARKET_PROMPT_REVISIONS and session.retained_market_v1 is False,
            'market_prompt_revision_unknown')
        session.retained_market_prompt_revision=revision
    if any(model['stage']=='BUSINESS_CORE' for model in proof['models']):
        revision=proof.get('retained_core_prompt_revision','pre-s0')
        require(revision in ('pre-s0','s0','s1','s1.1','s1.2'), 'core_prompt_revision_unknown')
        session.retained_core_prompt_revision=revision
    else:
        require('retained_core_prompt_revision' not in proof, 'core_prompt_revision_without_core')


def inspect_parent(parent_root, restart_stage, *, origin, selected_subjects):
    """Read exact local originals under the current QC lease, not review ZIPs."""
    from app.services.quality_comparison_origin import (_path,_json,_raw,_pin,_chain,_one,
        _consumer_snapshot,_models,origin_record)
    from app.services.model_invocation_journal import read_invocation_journal, running_slots
    from app.services.model_execution_plan import ModelExecutionPlan
    from app.services.unified_snapshot_contract import digest
    from app.services.quality_comparison_failure import usage_limit_proof
    from app.services.kis_night_rest import KIS_NIGHT_POLICY
    stages=prefix_stages(restart_stage)
    parent=_path(parent_root)
    intent,terminal,finish,receipt=(_json(parent/name) for name in
        ('intent.json','terminal.json','runtime-finish.json','comparison-plan.json'))
    q=terminal['quality_comparison']; accounting=finish['accounting']; binding=terminal['child_binding']
    original=origin_record(origin)
    require(terminal['status']=='QUALITY_TEST_FAILED_NO_SEND' and terminal['engine_status']=='FAILED_NO_SEND'
        and terminal.get('NO_SEND') is True and terminal.get('normal_messages_sent') is False
        and q['mode']=='FULL' and q.get('through_stage') is None and q['operational_result'] is False
        and q['parent_shared_lease_released'] is True and q['original_bytes_unchanged'] is True
        and q['origin_sha256']==original['proof_sha256']
        and q['accounting']==accounting and accounting['worker_cleanup']=='CONFIRMED_REAPED'
        and accounting['ledger_observation']=='OBSERVED' and accounting['ledger_state']=='STOPPED_NO_SEND'
        and accounting['http_total']==accounting['db_connection_attempts']==0
        and accounting['runtime_pending'] is None and receipt['old_model_acceptances_inherited']==0 and not receipt.get('quality_resume')
        and intent['selected_subjects']==list(selected_subjects)
        and receipt['child_binding']==binding and binding.get('analysis_topology')=='INTEGRATED_ANALYSIS_V1'
        and binding['source_generation']==original['proof']['source_generation']
        and binding['cutoff']==original['proof']['cutoff']
        and binding.get('include_summary') is True
        and receipt.get('execution_profile')=='SOL_62_HIGH_EXECUTION_V1'
        and terminal['first_failure']['stage'] in ORDER[ORDER.index(restart_stage):], 'parent_scope_or_cleanup_unconfirmed')
    plan=ModelExecutionPlan.from_dict(receipt['model_plan']); plan.validate()
    require(plan.sha256==binding['plan_sha256'] and plan.cohort.run_id==binding['run_id'], 'parent_plan_changed')
    snapshot,consumer=_consumer_snapshot(parent)
    child_terminal=_json(consumer/'terminal.json'); snapshot_value=_json(snapshot)
    require(child_terminal['child_binding']==binding and child_terminal['status']=='FAILED_NO_SEND'
        and child_terminal['stage_receipts']==terminal['stage_receipts']
        and snapshot_value['child_binding']==binding
        and digest(snapshot_value['collection']['monitoring_input'])==binding['consumed_source_sha256'], 'parent_child_or_snapshot_changed')
    runtime=_path(parent/'model-runtime')
    require(str(runtime)==receipt['model_runtime'], 'parent_runtime_location_changed')
    journal=runtime/'invocation-ledger'/binding['run_id']/'events.jsonl'
    journal_raw=_raw(journal); identity=json.loads(journal_raw.splitlines()[0])['identity']
    state=read_invocation_journal(journal_raw)
    require(identity['plan_sha256']==plan.sha256 and state['stopped']
            and not state['inherited'] and not state['timeouts'] and not state['subject_partitions']
            and not state['semantic_rejected'] and not state['format_rejected']
            and state['physical_calls']==accounting['model_total'], 'parent_journal_scope')
    campaign_identity,campaign=_chain(parent/'campaign.jsonl')
    source_binding=campaign_identity['quality_source']
    require(campaign_identity['master_id']==q['test_id'] and campaign_identity['send'] is False
        and source_binding['origin_sha256']==q['origin_sha256']
        and source_binding['selected_subjects']==list(selected_subjects)
        and _one(campaign,'MODEL_PLAN')['sha256']==plan.sha256
        and campaign[-1]['event']=='STOP', 'parent_campaign_scope')
    calls={r['value']['key']:r['value'] for r in campaign if r['event']=='INTENT'}
    results={r['value']['key']:r['value'] for r in campaign if r['event']=='RESULT'}
    require(len(calls)==state['physical_calls'] and all(v['kind']=='MODEL' for v in calls.values()), 'parent_physical_count')
    pending=set(calls)-set(results)
    critical={parent/n for n in ('intent.json','terminal.json','runtime-finish.json','comparison-plan.json','campaign.jsonl')}
    critical.update((journal,snapshot,consumer/'terminal.json'))
    # Historical pre-fix case: do not rewrite the pending ledger. Only permit a
    # new generation after proving the one unresolved attempt really ended at a usage limit.
    if pending:
        require(pending=={accounting['pending']} and len(pending)==1, 'unresolved_original_dispatch')
        call=calls[next(iter(pending))]; attempt=call['attempt']; scope=call['slot_scope']
        directory=runtime/attempt['attempt_id']; obs=_json(directory/'worker-observation.json')
        proof=usage_limit_proof(directory,scope=scope,attempt=attempt,observation=obs)
        require(proof is not None and running_slots(state,identity.get('b2_retry_policy'))=={scope['slot_id']}, 'unresolved_original_dispatch')
        critical.update(directory/n for n in proof['evidence_sha256'])
    else:
        require(accounting['pending'] is None and not running_slots(state,identity.get('b2_retry_policy')), 'unresolved_original_dispatch')
    prefix={s.slot_id for s in plan.slots if s.stage in stages}
    # A clean complete prefix only: if partitioned or recovered, restart earlier.
    require(prefix<=set(state['accepted']) and not prefix & (set(state['timeouts'])|set(state['subject_partitions']))
        and all(len(state['attempts'][slot])==1 for slot in prefix), 'prefix_not_cleanly_accepted')
    from app.services.research_request_storage import load_stage_request, load_stage_response
    completed={}
    stage_receipts={r['stage']:r for r in child_terminal['stage_receipts']}
    for stage in stages:
        path=consumer/stage.lower()/'response.json'
        request_path=path.with_name('request.json'); rec=stage_receipts[stage]
        req=load_stage_request(request_path, expected_logical_sha256=rec['logical_request_sha256'],
                               expected_storage_sha256=rec['storage_record_sha256'])
        require(req['snapshot']==snapshot_value and req['inputs']=={k:r['value'] for k,r in completed.items()},
                'prefix_stage_request_changed')
        value=load_stage_response(path,req)
        critical.add(request_path)
        require(value['stage']==stage and value['status']=='PASS' and value['run_id']==binding['run_id']
            and value['snapshot_sha256']==digest(snapshot_value)
            and stage_receipts[stage]['status']=='PASS' and stage_receipts[stage]['response_sha256']==digest(value)
            and not value['output'].get('unissued') and not value['output'].get('core_completed'), 'prefix_stage_not_complete')
        critical.add(path); completed[stage]={'value':value}
    sliced=dict(state,attempts={s:state['attempts'][s] for s in prefix},physical_calls=len(prefix))
    rows,_=_models(runtime,consumer,sliced,binding,completed,critical)
    models=[]; artifacts={}
    for row in rows:
        model={k:row[k] for k in _FIELDS}; models.append(model); artifacts[row['original_slot_id']]=row
        key='MODEL:'+row['original_attempt_id']
        require(results[key]['ok'] is True and results[key]['model_output_sha256']==model['output_sha256'], 'parent_campaign_acceptance_changed')
    prompt_fields=_retained_prompt_proof_fields(rows,kis_night_policy=KIS_NIGHT_POLICY)
    models.sort(key=lambda r:(ORDER.index(r['stage']),r['batch_id'] or 0))
    validate_retained_slots({r['original_slot_id']:r for r in models})
    proof=dict(parent_root=str(parent), parent_run_id=binding['run_id'], parent_plan_sha256=plan.sha256,
        parent_source_sha256=binding['consumed_source_sha256'], original_origin_sha256=q['origin_sha256'],
        restart_stage=restart_stage, models=models, retained_market_v1=prompt_fields.pop('retained_market_v1'),
        original_physical_calls=state['physical_calls'], original_accepted=len(state['accepted']),
        retained_count=len(models), new_first_attempts=len(plan.slots)-len(models),
        selected_subjects=list(selected_subjects), source_generation=binding['source_generation'],
        execution_profile=plan.execution_profile, remote_completion_and_billing='UNOBSERVED', NO_SEND=True,
        critical_sha256={str(p):_pin(p) for p in sorted(critical)})
    # New metadata is optional and only present for known new prompt revisions.
    proof.update(prompt_fields)
    return ResumeOrigin(proof,proof['critical_sha256'],artifacts,issuance=_ISSUE)


def retained_slot_bindings(origin,plan,ledger):
    from app.services.unified_snapshot_contract import digest
    proof=origin.verify()
    require(ledger.identity.get('quality_resume')==proof and plan.execution_profile==proof['execution_profile']
        and plan.cohort.run_id!=proof['parent_run_id'], 'new_resume_plan_scope')
    mapped=map_retained_bindings(plan,proof['models'])
    require(set(mapped)=={s.slot_id for s in plan.slots if s.stage in prefix_stages(proof['restart_stage'])}
        and ledger.state()['models'][next(iter(plan.cohort.market_subjects))]['retained_slots']==mapped,
        'new_resume_plan_prefix_changed')
    return mapped


def replay_retained_response(origin,*,session,stage,request,scope,binding,directory):
    from app.services.unified_snapshot_contract import digest
    from app.services.unified_run_artifacts import durable_json,durable_bytes
    from app.services.quality_comparison_origin import _raw,_path
    from app.services.core_business_facets_wire import decode_response
    proof=origin.verify(); item=origin.models[binding['original_slot_id']]
    require(stage==binding['stage'] and request['payload']==item['request']['payload']
        and digest(request['payload'])==binding['original_payload_sha256']
        and request['execution_generation_id']!=proof['parent_run_id'], 'rebuilt_prefix_payload_drift')
    raw=_raw(item['output_path'])
    require(sha256(raw).hexdigest()==binding['output_sha256'], 'original_response_changed')
    output=decode_response(raw,stage=stage,output_projection=request.get('output_projection'))
    session.verify_model_build(stage,request)
    result=dict(batch=request['batch'],subjects=list(request['subjects']),output=output,
                payload_sha256=digest(request['payload']),raw_sha256=binding['output_sha256'])
    directory=_path(directory); require(not directory.is_relative_to(Path(proof['parent_root'])), 'write_inside_parent')
    if stage=='BUSINESS_CORE':
        report=session.accept(stage,request,output,isolate_output=True)
        require(report['accepted_subjects']==request['subjects'] and report['rejected']=={}, 'prefix_revalidation_failed')
        durable_json(directory/'retained-validation.json',report,exclusive=True)
        result.update(subject_validation_sha256=digest(report),response_form_failure=False)
    else:
        session.accept(stage,request,output)
    for key in ('wire_projection_sha256','output_projection'):
        if key in request: result[key]=deepcopy(request[key])
    lineage=dict(contract=LINEAGE,original_slot_id=binding['original_slot_id'],original_attempt_id=binding['original_attempt_id'],
        original_status='ACCEPTED',payload_sha256=binding['original_payload_sha256'],output_sha256=binding['output_sha256'],
        source_generation=binding['source_generation'],new_model_invocations=0,current_validation='PASS',
        new_execution_generation=request['execution_generation_id'])
    validate_retained_lineage(lineage,binding,scope)
    durable_bytes(directory/'retained-response.raw',raw,exclusive=True)
    durable_json(directory/'retained-revalidation.json',dict(status='RETAINED_REVALIDATED',lineage=lineage,
        lineage_sha256=digest(lineage),raw_sha256=binding['output_sha256'],new_model_invocations=0),exclusive=True)
    return result,lineage
