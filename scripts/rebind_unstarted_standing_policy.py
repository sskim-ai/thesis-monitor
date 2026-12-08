"""Local cutover helper for one authenticated, still-unfrozen latest request.

This is not a new MCP tool or an execution approval. A regular queue dispatch
still performs its ordinary current-policy check and creates its execution
plan at dispatch. Run only in a supervised, quiescent deployment window with
MCP intake and automatic dispatch paused. Default is read-only planning.
"""
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re

from app.services.common_research_policy import QUEUE_APPROVAL, STANDING_RESEARCH, common_profile


def _encoded(value):
    # Same canonical serialization as dated_research_model. Runtime also
    # checks equality with that module's encoder before writing anything.
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def _digest(value):
    return sha256(_encoded(value)).hexdigest()


def _need(condition, reason):
    if not condition:
        raise ValueError(reason)


def candidate(record, state, *, old_policy, new_policy, replanned):
    """Only change the old canonical policy digest after fresh local revalidation.

    Everything except code/location/file pins must be identical across the
    policy cutover (including every market grant and all schedule protection).
    The original selection, bound context, queue reference, and timestamp stay
    byte-equivalent as JSON data. Frozen/approved/started jobs are ineligible.
    """
    old_common, new_common = old_policy['common_research'], new_policy['common_research']
    _need({k:v for k,v in old_policy.items() if k!='common_research'} ==
          {k:v for k,v in new_policy.items() if k!='common_research'},
          'unstarted_cutover_nonengine_policy_changed')
    _need(old_common['markets'] == new_common['markets'], 'unstarted_cutover_market_scope_changed')
    selection=record['selection']
    market=selection['market'].lower()
    _need(market in {'kr','us'},'unstarted_cutover_market_invalid')
    for config in (old_common,new_common):
        profile=common_profile(config, market)
        _need(profile and profile.get('authority')==STANDING_RESEARCH,
              'unstarted_cutover_standing_authority_required')
    _need(common_profile(old_common,market)==common_profile(new_common,market),
          'unstarted_cutover_standing_scope_changed')
    old_sha,new_sha=_digest(old_policy),_digest(new_policy)
    _need(old_sha!=new_sha and record.get('policy_sha256')==old_sha,
          'unstarted_cutover_old_policy_pin_mismatch')
    public=record['public']; admission=state['queue_approval']
    reference='MODEL_JOB_'+_digest(selection)[:20].upper()
    _need('monitoring_registration' not in record and record.get('execution') is None
          and record.get('analysis_as_of') is None and selection.get('analysis_as_of') is None
          and record.get('ingress_authority')==STANDING_RESEARCH
          and public.get('status')=='QUEUED' and public.get('NO_SEND') is True
          and public.get('research_reference')==reference and 'approval_plan' not in public
          and 'admitted_plan_sha256' not in state and state==record.get('initial_queue_state')
          and admission==dict(contract=QUEUE_APPROVAL, admitted_at=record.get('deferred_at'), authority=STANDING_RESEARCH)
          and state==dict(public,queue_approval=admission)
          and all(public.get(k)==selection.get(k) for k in ('ticker','market','exchange','request_id')),
          'unstarted_cutover_deferred_latest_only')
    admitted=datetime.fromisoformat(record['deferred_at'])
    _need(admitted.utcoffset() is not None,'unstarted_cutover_intake_time_invalid')
    _need(not record.get('personal_context') or record.get('personal_context_state')=='BOUND',
          'unstarted_cutover_context_not_bound')
    # _plan(... freeze_latest=False) rechecks the stored Stock receipt and
    # personal context, without entering financial/model dispatch. Its new
    # intake timestamp is deliberately not used to replace the original one.
    _need(replanned.get('policy_sha256')==new_sha and replanned.get('execution') is None
          and replanned.get('analysis_as_of') is None,
          'unstarted_cutover_new_plan_not_deferred')
    current=deepcopy(replanned)
    fresh_time=current.get('deferred_at')
    _need(isinstance(fresh_time,str) and datetime.fromisoformat(fresh_time).utcoffset() is not None
          and current['initial_queue_state']['queue_approval']['admitted_at']==fresh_time,
          'unstarted_cutover_revalidation_time_invalid')
    current['deferred_at']=record['deferred_at']
    current['initial_queue_state']['queue_approval']['admitted_at']=record['deferred_at']
    expected=dict(record,policy_sha256=new_sha)
    _need(current==expected,'unstarted_cutover_scope_or_intake_changed')
    return expected


def rebind_one(jobs, *, request_id, old_policy, expected_request_sha256, evidence_dir=None):
    """Called under the existing worker lock and pair lease with intake paused.

    No write unless an explicit new private evidence directory is supplied.
    Archive the original and planned records before a single durable replace.
    Do not rerun after an ambiguous interruption; inspect the evidence hashes.
    """
    from app.services.research_jobs import REQUEST_ID, private_file
    from app.services.dated_research_model import encoded, digest
    from app.services.unified_run_artifacts import durable_bytes, durable_json
    from scripts.research_job_worker import _active_dispatch, _waiting_for_cutoff

    _need(re.fullmatch(REQUEST_ID,request_id) is not None,'unstarted_cutover_request_id_invalid')
    path=jobs.requests/(request_id+'.json')
    state_path=jobs.states/(request_id+'.json')
    raw=private_file(path)
    _need(sha256(raw).hexdigest()==expected_request_sha256,'unstarted_cutover_request_bytes_changed')
    record=jobs.request_record(request_id)
    state=jobs.read_state(record)
    _need(record==json.loads(raw) and record['selection']['request_id']==request_id
          and _waiting_for_cutoff(record,state), 'unstarted_cutover_not_waiting_for_cutoff')
    ref=record['public']['research_reference']
    _need(re.fullmatch(r'MODEL_JOB_[A-F0-9]{20}',ref) is not None,'unstarted_cutover_reference_invalid')
    run=jobs.runs/ref
    def not_started():
        _need(_active_dispatch(jobs) is None and not run.exists() and not run.is_symlink(),
              'unstarted_cutover_active_or_started')
        catalog,_=jobs.catalog_snapshot(strict=True)
        _need(ref not in catalog.get('research',{}).get(record['selection']['ticker'],{}),
              'unstarted_cutover_result_already_exists')
    not_started()
    try:
        state_raw=private_file(state_path)
    except FileNotFoundError:
        state_raw=None
    _need(state_raw is None or json.loads(state_raw)==state,'unstarted_cutover_state_bytes_changed')
    _need(encoded(record)==_encoded(record) and digest(encoded(old_policy))==_digest(old_policy)
          and digest(encoded(jobs.policy))==_digest(jobs.policy),'unstarted_cutover_encoder_mismatch')
    # Local-only admission preview of exactly the old authenticated intent.
    replanned=jobs._plan(record['selection'],personal_context=record.get('personal_context'),
                        authenticated_ingress=True,freeze_latest=False)
    updated=candidate(record,state,old_policy=old_policy,new_policy=jobs.policy,replanned=replanned)
    new_raw=encoded(updated)+b'\n'
    receipt=dict(request_id=request_id,research_reference=ref,old_policy_sha256=record['policy_sha256'],
                 new_policy_sha256=updated['policy_sha256'],original_request_sha256=sha256(raw).hexdigest(),
                 planned_request_sha256=sha256(new_raw).hexdigest(),original_state_sha256=sha256(state_raw).hexdigest() if state_raw is not None else None,
                 original_intake_at=record['deferred_at'],execution_frozen=False,NO_SEND=True)
    def unchanged():
        not_started()
        _need(private_file(path)==raw and jobs.read_state(record)==state,'unstarted_cutover_changed_during_review')
        try: observed=private_file(state_path)
        except FileNotFoundError: observed=None
        _need(observed==state_raw,'unstarted_cutover_state_changed_during_review')
    unchanged()
    if evidence_dir is None:
        return dict(receipt,status='ELIGIBLE_UNSTARTED_POLICY_REBIND',written=False)
    directory=Path(evidence_dir)
    _need(directory.is_absolute() and '..' not in directory.parts
          and not any(p.is_symlink() for p in (directory,*directory.parents))
          and not directory.is_relative_to(jobs.root.resolve()),'unstarted_cutover_private_evidence_directory_required')
    directory.mkdir(mode=0o700,exist_ok=False)
    durable_bytes(directory/'original_request.json',raw,exclusive=True)
    if state_raw is not None:
        durable_bytes(directory/'original_state.json',state_raw,exclusive=True)
    durable_bytes(directory/'planned_request.json',new_raw,exclusive=True)
    durable_json(directory/'transition.json',receipt,exclusive=True)
    unchanged()
    durable_bytes(path,new_raw)
    _need(private_file(path)==new_raw and jobs.request_record(request_id)==updated
          and jobs.read_state(updated)==state,'unstarted_cutover_readback_failed')
    result=dict(receipt,status='REBOUND_UNSTARTED_ONLY',written=True)
    durable_json(directory/'applied.json',result,exclusive=True)
    return result


def main():
    import argparse
    import os
    from app.services.research_jobs import ResearchJobs
    from app.services.stock_chart_saved_research import read_pinned
    from scripts.research_job_worker import SharedResearchLease, _worker_lock

    os.umask(0o077)
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('job-root','receipt-dir','base-catalog','old-policy','new-policy','shared-lease'):
        p.add_argument('--'+name,type=Path,required=True)
    for name in ('base-catalog-sha256','old-policy-sha256','new-policy-sha256','request-id','expected-request-sha256'):
        p.add_argument('--'+name,required=True)
    p.add_argument('--apply-evidence-dir',type=Path,help='Explicit apply, archive originals here; must be new')
    a=p.parse_args()
    _need(all(x.is_absolute() for x in (a.job_root,a.receipt_dir,a.base_catalog,a.old_policy,a.new_policy,a.shared_lease)),
          'unstarted_cutover_absolute_paths_required')
    _need(a.job_root.is_dir() and all((a.job_root/d).is_dir() for d in ('requests','states','runs','publications'))
          and a.receipt_dir.is_dir(),'unstarted_cutover_existing_runtime_required')
    old=read_pinned(dict(path=str(a.old_policy),sha256=a.old_policy_sha256))
    new=read_pinned(dict(path=str(a.new_policy),sha256=a.new_policy_sha256))
    jobs=ResearchJobs(a.job_root,base_catalog=dict(path=str(a.base_catalog),sha256=a.base_catalog_sha256),
                      policy=new,receipt_dir=a.receipt_dir)
    with _worker_lock(jobs), SharedResearchLease(a.shared_lease).acquire() as acquired:
        _need(acquired,'unstarted_cutover_shared_lease_busy')
        result=rebind_one(jobs,request_id=a.request_id,old_policy=old,
                          expected_request_sha256=a.expected_request_sha256,evidence_dir=a.apply_evidence_dir)
    print(json.dumps(result,ensure_ascii=False,sort_keys=True))


if __name__=='__main__':
    main()
