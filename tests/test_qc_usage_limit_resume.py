"""Focused QC boundaries. Real archived fixture is opt-in; no network/model calls."""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.quality_comparison_failure import (USAGE_LIMIT, usage_limit_event,
    usage_limit_proof, validate_usage_limit_proof)
from app.services.quality_comparison_resume import (LINEAGE, prefix_stages,
    map_retained_bindings, validate_retained_lineage, ResumeOrigin)
from app.services.integrated_market_guidance import (MARKET_EVIDENCE_GUIDANCE,
    MACRO_TIMING_GUIDANCE, prompt_guidance)


def event(text, kind='turn.failed'):
    return (json.dumps({'type':kind,'error':{'message':text}}, ensure_ascii=False)+'\n').encode()


@pytest.mark.parametrize('text', ["You've hit your usage limit. Try again later.",
    "You’ve hit your usage limit. Try again later.", "You have hit your usage limit."])
def test_explicit_usage_limit(text):
    assert usage_limit_event(event(text))


@pytest.mark.parametrize('raw', [event('rate limit'), event('quota'),
    event("You've hit your usage limit.", 'item.completed'),
    b'{"type":"turn.completed"}\n'+event("You've hit your usage limit."),
    event("You've hit your usage limit.")[:-1], b'not json\n'])
def test_no_usage_limit_from_unconfirmed_event(raw):
    assert not usage_limit_event(raw)


def test_market_guidance_preserves_original_prefix_and_limits():
    assert prompt_guidance(retained_v1=True)==MARKET_EVIDENCE_GUIDANCE
    assert prompt_guidance()==MARKET_EVIDENCE_GUIDANCE+'\n'+MACRO_TIMING_GUIDANCE
    assert 'publication lags' in MACRO_TIMING_GUIDANCE and 'not as an established cause' in MACRO_TIMING_GUIDANCE
    assert 'export-only' in MACRO_TIMING_GUIDANCE and 'numeric-free' in MACRO_TIMING_GUIDANCE


def test_stage_resume_is_clean_prefix_not_ticker_rebinding():
    assert prefix_stages('BUSINESS_CORE')==('MARKET',)
    assert prefix_stages('INVESTMENT_DECISION')==('MARKET','BUSINESS_CORE')
    for unsupported in ('MARKET','VALIDATE','RENDER','MU'):
        with pytest.raises(ValueError): prefix_stages(unsupported)
    with pytest.raises(ValueError): ResumeOrigin({}, {}, {})


@pytest.fixture(scope='module')
def archived():
    root=os.getenv('TM_QC_REVIEW_ROOT')
    if not root: pytest.skip('TM_QC_REVIEW_ROOT not supplied')
    root=Path(root).resolve()
    p=root/'qc/model'; rows=[json.loads(l) for l in (p/'invocation-events.jsonl').read_text().splitlines()]
    binds={r['value']['slot_id']:r['value']['scope'] for r in rows if r['event']=='BIND'}
    consumes={r['value']['slot_id']:r['value']['attempt'] for r in rows if r['event']=='CONSUME'}
    scope=next(s for s in binds.values() if s['stage']=='INVESTMENT_DECISION' and s['subjects']==['MU'])
    attempt=consumes[scope['slot_id']]; directory=p/attempt['attempt_id']
    observation=json.loads((directory/'worker-observation.json').read_text())
    return root,rows,binds,consumes,scope,attempt,directory,observation


def test_actual_mu_failure_proof_and_negative_evidence(archived):
    _,_,_,_,scope,attempt,directory,observation=archived
    proof=usage_limit_proof(directory,scope=scope,attempt=attempt,observation=observation)
    assert proof['classification']==USAGE_LIMIT
    assert proof['remote_completion_and_billing']=='UNOBSERVED'
    validate_usage_limit_proof(proof,scope,attempt)
    with pytest.raises(ValueError): validate_usage_limit_proof(dict(proof,ordinal=2),scope,attempt)
    for changed in (dict(observation,worker_reaped=False),dict(observation,completed_turns=1)):
        assert usage_limit_proof(directory,scope=scope,attempt=attempt,observation=changed) is None
    assert usage_limit_proof(directory,scope=dict(scope,subjects=['OTHER']),attempt=attempt,observation=observation) is None


def test_real_archive_local_failure_journal_closure(archived):
    from app.services.model_invocation_journal import read_invocation_journal, _apply, running_slots
    root,rows,_,_,scope,attempt,directory,observation=archived
    raw=(root/'qc/model/invocation-events.jsonl').read_bytes()
    first_stop=next(i for i,r in enumerate(rows) if r['event']=='STOP')
    state=read_invocation_journal(b''.join(raw.splitlines(keepends=True)[:first_stop]))
    assert state['physical_calls']==15 and len(state['accepted'])==14
    assert running_slots(state,rows[0]['identity']['b2_retry_policy'])=={scope['slot_id']}
    proof=usage_limit_proof(directory,scope=scope,attempt=attempt,observation=observation)
    identity=dict(rows[0]['identity'],quality_comparison=True)
    _apply(state,'STOP',{'local_failure':proof},identity)
    assert state['stopped'] and not running_slots(state,identity['b2_retry_policy'])
    assert state['physical_calls']==15 and len(state['accepted'])==14 and not state['timeouts']
    assert state['local_failures'][scope['slot_id']]==proof
    with pytest.raises(ValueError): _apply(state,'CONSUME',{'slot_id':scope['slot_id']},identity)


def test_archived_prefix_plan_and_journal_replay(archived):
    from app.services.model_invocation_journal import _empty, _apply, read_invocation_journal
    from app.services.model_execution_plan import ModelExecutionPlan, compile_model_plan
    from app.services.model_timeout_retry import b2_retry_binding
    from dataclasses import replace
    root,rows,binds,consumes,*_=archived
    parent=ModelExecutionPlan.from_dict(json.loads((root/'qc/run/comparison-plan.json').read_text())['model_plan'])
    new=compile_model_plan(replace(parent.cohort,run_id='qc-test-local-new-generation'),topology=parent.topology,
        batch_local_dependencies=parent.batch_local_dependencies,core_timeout_retry_mode=parent.core_timeout_retry_mode,
        execution_profile=parent.execution_profile)
    old=read_invocation_journal((root/'qc/model/invocation-events.jsonl').read_bytes())
    prefix=[s for s in parent.slots if s.stage in prefix_stages('INVESTMENT_DECISION')]
    models=[]
    for slot in prefix:
        scope=binds[slot.slot_id]; attempt=consumes[slot.slot_id]
        models.append(dict(stage=slot.stage,batch_id=slot.batch_id,subjects=list(slot.subjects),
            security_ids=list(slot.security_ids),original_slot_id=slot.slot_id,original_attempt_id=attempt['attempt_id'],
            original_payload_sha256=scope['payload_sha256'],output_sha256=old['accepted'][slot.slot_id],
            original_prompt_sha256=attempt['prompt_sha256'],original_schema_sha256=attempt['schema_sha256'],
            original_status='ACCEPTED',source_generation=slot.source_generation))
    retained=map_retained_bindings(new,models)
    assert len(retained)==8 and len(new.slots)-len(retained)==13
    assert set(retained).isdisjoint({m['original_slot_id'] for m in models})
    policy=b2_retry_binding(new,rows[0]['identity']['b2_retry_policy']['policy'])
    identity=dict(rows[0]['identity'],plan_sha256=new.sha256,b2_retry_policy=policy,
                  quality_comparison=True,retained_slots=retained)
    state=_empty(); _apply(state,'OPEN',{},identity)
    for slot in new.slots:
        if slot.slot_id not in retained: continue
        m=retained[slot.slot_id]; orig=binds[m['original_slot_id']]
        scope=dict(orig,plan_sha256=new.sha256,cohort_sha256=new.cohort.sha256,
            slot_id=slot.slot_id,dependency_outputs={d:state['accepted'][d] for d in slot.dependencies})
        _apply(state,'BIND',{'slot_id':slot.slot_id,'scope':scope},identity)
        lineage=dict(contract=LINEAGE, original_slot_id=m['original_slot_id'],original_attempt_id=m['original_attempt_id'],
            original_status='ACCEPTED',payload_sha256=m['original_payload_sha256'],output_sha256=m['output_sha256'],
            source_generation=m['source_generation'],new_model_invocations=0,current_validation='PASS',new_execution_generation=new.cohort.run_id)
        validate_retained_lineage(lineage,m,scope)
        _apply(state,'RETAINED_ACCEPT',{'slot_id':slot.slot_id,'lineage':lineage},identity)
    assert len(state['accepted'])==len(state['inherited'])==8 and state['physical_calls']==0
    slot=next(s for s in new.slots if s.stage=='INVESTMENT_DECISION')
    orig=next(s for s in parent.slots if s.stage==slot.stage and s.subjects==slot.subjects)
    scope=dict(binds[orig.slot_id],plan_sha256=new.sha256,cohort_sha256=new.cohort.sha256,
        slot_id=slot.slot_id,dependency_outputs={d:state['accepted'][d] for d in slot.dependencies})
    _apply(state,'BIND',{'slot_id':slot.slot_id,'scope':scope},identity)
    attempt=dict(consumes[orig.slot_id],attempt_id='qc-test-local-new-generation-'+'a'*32)
    _apply(state,'CONSUME',{'slot_id':slot.slot_id,'attempt':attempt},identity)
    assert state['physical_calls']==1 and len(state['accepted'])==8


def test_partial_report_real_archive(archived,tmp_path):
    from app.services.quality_comparison_report import write_comparison_report
    root,*_=archived
    report=write_comparison_report(baseline_root=root/'baseline/stages',candidate_root=root/'qc/stages',
        baseline_model_runtime_root=root/'baseline/model',candidate_model_runtime_root=root/'qc/model',
        output_root=tmp_path/'comparison',metadata={'mode':'FULL'})
    candidate=report['observations']['candidate']['integrated_partial_progress']
    assert candidate['accepted_subjects']==['CORZ','CPNG','CRCL','GOOGL','HUT','IBM']
    assert candidate['failed_subjects']=={'MU':USAGE_LIMIT}
    assert candidate['no_recorded_dispatch_subjects']==['RXRX','SKHY','SNDK','TSLA','TSM','WULF']
    assert not any(candidate[k] for k in ('aggregate_complete','validate_complete','render_complete'))
    assert report['observations']['candidate']['ordinary_b2_outputs']==0
    assert sum(r['stage']=='investment_decision' for r in report['comparisons'])==13


def test_real_archive_campaign_failure_closure(archived):
    from app.services.selected_run_lifecycle import SelectedRunLedger
    root,_,_,_,scope,attempt,directory,observation=archived
    campaign=[json.loads(l) for l in (root/'qc/run/campaign.jsonl').read_text().splitlines()]
    call=next(r['value'] for r in campaign if r['event']=='INTENT' and r['value'].get('attempt')==attempt)
    ledger=object.__new__(SelectedRunLedger); ledger.identity=campaign[0]['identity']
    key=call['key']; state=dict(active_markets=['us'],state='MODEL_BUDGETED',pending=key,
        used={key:call},completed=[],runtime=None,model_total=15,model_outputs={})
    proof=usage_limit_proof(directory,scope=scope,attempt=attempt,observation=observation)
    with pytest.raises(ValueError):
        ledger._apply(deepcopy(state),'RESULT',dict(key=key,ok=False,model_failure=dict(proof,ordinal=2)))
    ledger._apply(state,'RESULT',dict(key=key,ok=False,model_failure=proof))
    assert state['pending'] is None and state['state']=='STOPPED_NO_SEND' and state['model_total']==15
    assert state['local_model_failures'][key]==proof and state['completed']==[key]
