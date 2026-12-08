from copy import deepcopy
import pytest
from app.services.common_research_policy import QUEUE_APPROVAL,STANDING_RESEARCH
from scripts.rebind_unstarted_standing_policy import candidate,_digest


def policy(n):
    return dict(protected_calendar=[dict(hour=17,minute=0,reservation_seconds=300)],common_research=dict(
        root='/engine'+str(n),python=dict(path='/python',sha256='1'*64),
        entry=dict(path='/engine'+str(n)+'/scripts/run.py',sha256=str(n)*64),
        engine_policy=dict(path='/policy'+str(n),sha256=str(n)*64),commit=str(n)*40,tree=str(n)*40,
        markets={'kr':dict(providers=['kiwoom','opendart'],identity_discovery=True,model_execution_policy='ALL_MODEL_STAGE_TWO_RETRY_V2')}))


def record(p,when='2026-12-08T09:29:53+09:00'):
    s=dict(ticker='437730',market='KR',exchange='KOSDAQ',request_id='synthetic-queued',analysis_as_of=None,
           stock_receipt_reference='fixture',personal_context_sha256='p',reuse_existing=True,request_fresh=False)
    public=dict(ticker=s['ticker'],market=s['market'],exchange=s['exchange'],request_id=s['request_id'],
                status='QUEUED',research_reference='MODEL_JOB_'+_digest(s)[:20].upper(),missing=[],NO_SEND=True)
    return dict(selection=s,public=public,execution=None,analysis_as_of=None,policy_sha256=_digest(p),
        personal_context={'sha256':'p','payload':{'stock':'fixture'}},personal_context_state='BOUND',
        ingress_authority=STANDING_RESEARCH,deferred_at=when,
        initial_queue_state=dict(public,queue_approval=dict(contract=QUEUE_APPROVAL,authority=STANDING_RESEARCH,admitted_at=when)))


def fixtures():
    a,b=policy(1),policy(2);r=record(a);return r,deepcopy(r['initial_queue_state']),a,b,record(b,'2026-12-08T10:40:00+09:00')


def apply(f):
    r,s,a,b,n=f;return candidate(r,s,old_policy=a,new_policy=b,replanned=n)


def test_rebind_same_selection_authority_state_and_admission():
    f=fixtures();old=deepcopy(f[0]);out=apply(f)
    assert out==dict(old,policy_sha256=_digest(f[3]))
    assert f[0]==old and out['initial_queue_state']==f[1]


@pytest.mark.parametrize('changed',[{'execution':{'run_id':'started'}},{'analysis_as_of':'2026-12-08T10:00:00+09:00'},
    {'policy_sha256':'wrong'},{'personal_context_state':'STORED'},{'ingress_authority':'OTHER'},
    {'monitoring_registration':{}},{'deferred_at':'wrong'}])
def test_existing_record_must_be_exactly_unfrozen(changed):
    f=fixtures();f[0].update(changed)
    with pytest.raises((ValueError,KeyError)):apply(f)


@pytest.mark.parametrize('key,value',[('status','RUNNING'),('admitted_plan_sha256','old'),('NO_SEND',False),('research_reference','other')])
def test_started_or_changed_state_not_rebound(key,value):
    f=fixtures();f[1][key]=value
    with pytest.raises(ValueError):apply(f)


@pytest.mark.parametrize('kind',['schedule','providers','model','other_market','legacy'])
def test_changed_policy_authority_or_protection_never_rebound(kind):
    f=fixtures();p=f[3]
    if kind=='schedule':p['protected_calendar'][0]['reservation_seconds']=0
    elif kind=='providers':p['common_research']['markets']['kr']['providers'].append('sec_edgar')
    elif kind=='model':del p['common_research']['markets']['kr']['model_execution_policy']
    elif kind=='other_market':p['common_research']['markets']['us']={}
    else:p['common_research']['markets']['kr']['maximum_model_attempts']=15
    with pytest.raises(ValueError):apply(f)


@pytest.mark.parametrize('kind',['selection','personal_context','reference','missing','execution','NO_SEND','authority','time'])
def test_local_revalidation_must_reproduce_exact_intent(kind):
    f=fixtures();n=f[4]
    if kind=='selection':n['selection']['stock_receipt_reference']='another'
    elif kind=='personal_context':n['personal_context']['sha256']='another'
    elif kind=='reference':n['public']['research_reference']='another'
    elif kind=='missing':n['public']['missing']=['STORED_STOCK_RECEIPT']
    elif kind=='execution':n['execution']={'run_id':'not-deferred'}
    elif kind=='NO_SEND':n['public']['NO_SEND']=False
    elif kind=='authority':n['initial_queue_state']['queue_approval']['authority']='OTHER'
    else:n['deferred_at']='2026-12-08T10:00:00+09:00'
    with pytest.raises(ValueError):apply(f)


@pytest.fixture
def local_job(tmp_path,monkeypatch):
    """Exercise maintenance file writes; existing service dependencies are stubs.

    Production _plan, private_file, worker lock and catalog checks require the
    actual Mac checkout. These tests verify orchestration/readback, not those
    services' authenticity or standing ingress authority.
    """
    from hashlib import sha256
    import json
    from pathlib import Path
    import sys
    from types import SimpleNamespace
    from scripts import rebind_unstarted_standing_policy as rb
    r,state,old,new,planned=fixtures()
    root=tmp_path.resolve()/'jobs';root.mkdir()
    dirs={key:root/key for key in ('requests','states','runs','publications')}
    for d in dirs.values():d.mkdir()
    name=r['selection']['request_id']+'.json';path=dirs['requests']/name;sp=dirs['states']/name
    raw=rb._encoded(r)+b'\n';state_bytes=rb._encoded(state)+b'\n';path.write_bytes(raw);sp.write_bytes(state_bytes)
    def write(path,content,exclusive=False):
        if exclusive and path.exists():raise FileExistsError(path)
        path.write_bytes(content)
    monkeypatch.setitem(sys.modules,'app.services.research_jobs',SimpleNamespace(REQUEST_ID=r'^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$',private_file=lambda p:Path(p).read_bytes()))
    monkeypatch.setitem(sys.modules,'app.services.dated_research_model',SimpleNamespace(encoded=rb._encoded,digest=lambda raw:sha256(raw).hexdigest()))
    monkeypatch.setitem(sys.modules,'app.services.unified_run_artifacts',SimpleNamespace(durable_bytes=write,durable_json=lambda p,x,exclusive=False:write(p,rb._encoded(x)+b'\n',exclusive=exclusive)))
    active=[None]
    monkeypatch.setitem(sys.modules,'scripts.research_job_worker',SimpleNamespace(_active_dispatch=lambda jobs:active[0],_waiting_for_cutoff=lambda r,s:r['execution'] is None and s==r['initial_queue_state']))
    jobs=SimpleNamespace(root=root,policy=new,**dirs,request_record=lambda rid:json.loads((dirs['requests']/(rid+'.json')).read_bytes()),read_state=lambda r:json.loads(sp.read_bytes()),catalog_snapshot=lambda strict:(dict(research={}),None),_plan=lambda *args,**kw:deepcopy(planned))
    args=dict(request_id=r['selection']['request_id'],old_policy=old,expected_request_sha256=sha256(raw).hexdigest())
    return SimpleNamespace(rb=rb,jobs=jobs,path=path,sp=sp,raw=raw,state_bytes=state_bytes,args=args,active=active,archive=tmp_path.resolve()/'evidence',r=r)


def test_local_dry_run_and_one_explicit_apply_preserve_original_and_state(local_job):
    f=local_job
    r=f.rb.rebind_one(f.jobs,**f.args)
    assert not r['written'] and f.path.read_bytes()==f.raw and f.sp.read_bytes()==f.state_bytes and not f.archive.exists()
    r=f.rb.rebind_one(f.jobs,**f.args,evidence_dir=f.archive)
    assert r['written'] and (f.archive/'original_request.json').read_bytes()==f.raw
    assert (f.archive/'original_state.json').read_bytes()==f.state_bytes
    assert f.path.read_bytes()==(f.archive/'planned_request.json').read_bytes() and f.sp.read_bytes()==f.state_bytes
    assert f.jobs.request_record(f.args['request_id'])==dict(f.r,policy_sha256=f.rb._digest(f.jobs.policy))
    assert (f.archive/'applied.json').exists()
    with pytest.raises(ValueError,match='request_bytes_changed'):
        f.rb.rebind_one(f.jobs,**f.args,evidence_dir=f.archive)


@pytest.mark.parametrize('failure',['active','run','state','changed_raw','inside_runtime'])
def test_local_cutover_blockers_do_not_change_original(local_job,failure):
    f=local_job
    if failure=='active':f.active[0]={'request_id':'other'}
    if failure=='run':(f.jobs.runs/f.r['public']['research_reference']).mkdir()
    if failure=='state':f.sp.write_bytes(b'{"status":"RUNNING"}')
    if failure=='changed_raw':f.path.write_bytes(f.raw+b' ')
    if failure=='inside_runtime':f.archive=f.jobs.root/'bad-evidence'
    before=f.path.read_bytes();state_before=f.sp.read_bytes()
    with pytest.raises((ValueError,KeyError)):
        f.rb.rebind_one(f.jobs,**f.args,evidence_dir=f.archive)
    assert f.path.read_bytes()==before and f.sp.read_bytes()==state_before and not f.archive.exists()
