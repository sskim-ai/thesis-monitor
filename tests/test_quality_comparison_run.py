"""Changed orchestration boundaries, using no real Mac/model/finance ports."""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import socket
import sqlite3
from types import SimpleNamespace

import pytest

from app.services import quality_comparison_run as qc
from app.services.unified_snapshot_contract import digest


@pytest.fixture(autouse=True)
def no_network_or_operating_database(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('comparison tests never call finance/models or an operating database')
    monkeypatch.setattr(socket.socket,'connect',denied)
    monkeypatch.setattr(sqlite3,'connect',denied)


def test_window_uses_actual_protected_boundary_and_reserves_cleanup():
    begins = datetime.fromisoformat('2026-12-10T19:20:00+09:00')
    requested = begins + timedelta(hours=1)
    protected = begins.replace(hour=20, minute=0)
    observed = dict(starts_at=begins.isoformat(), ends_at=requested.isoformat(),boundary=protected.isoformat())
    assert qc._window(begins,requested,observed,now=begins) == protected-timedelta(seconds=30)


def test_shorter_requested_deadline_stays_exact_and_does_not_need_full_retry_ceiling():
    begins = datetime.now(timezone.utc)
    requested = begins + timedelta(minutes=27)
    observed = dict(starts_at=begins.isoformat(),ends_at=requested.isoformat(),
                    boundary=(requested+timedelta(seconds=30)).isoformat())
    assert qc._window(begins,requested,observed,now=begins) == requested


@pytest.mark.parametrize('case',['missed','naive','busy','too_short','over_max'])
def test_unavailable_or_expired_window_never_rolls_forward(case):
    begins = datetime.now(timezone.utc)
    end = begins+timedelta(hours=1)
    now, boundary = begins, end+timedelta(seconds=30)
    if case == 'missed': now=end
    elif case == 'naive': begins=begins.replace(tzinfo=None)
    elif case == 'busy': boundary=now
    elif case == 'too_short': boundary=now+timedelta(minutes=20)
    elif case == 'over_max': end=now+timedelta(hours=5);boundary=end
    observed = dict(starts_at=now.isoformat(),ends_at=end.isoformat(),boundary=boundary.isoformat())
    with pytest.raises(ValueError): qc._window(begins,end,observed,now=now)


def test_us_missing_limited_seed_never_silently_changes_the_selected_universe():
    proof = dict(subjects=['AAA','BBB','WRD'],missing_limitation_seeds=['WRD'])
    with pytest.raises(ValueError,match='exact_limitation_seed_missing:WRD'):
        qc._selection(proof,None)
    assert qc._selection(proof,['BBB','AAA']) == ['AAA','BBB']
    assert proof['subjects'] == ['AAA','BBB','WRD']
    for selected in ([],['AAA','AAA'],['UNKNOWN']):
        with pytest.raises(ValueError): qc._selection(proof,selected)


def test_output_cannot_overlap_original_operating_tree_or_consumed_trial(tmp_path):
    original, operating = tmp_path/'original',tmp_path/'Operating'
    original.mkdir();operating.mkdir()
    for output in (original/'nested',operating/'run',tmp_path):
        with pytest.raises(ValueError): qc._isolation(output,originals=(original,),protected=(operating,))
    link=tmp_path/'link';link.symlink_to(original,target_is_directory=True)
    with pytest.raises(ValueError): qc._isolation(link/'trial')
    output=tmp_path/'new'
    assert qc._isolation(output,originals=(original,),protected=(operating,)) == output
    output.mkdir()
    with pytest.raises(ValueError,match='already_consumed'):qc._isolation(output)


def test_cli_execute_requires_explicit_model_flag():
    from scripts.quality_comparison import parser
    with pytest.raises(SystemExit):
        parser().parse_args(['execute','--configuration','/a','--configuration-sha256','0'*64])
    args=parser().parse_args(['preflight','--configuration','/a','--configuration-sha256','0'*64])
    assert not hasattr(args,'enable_model_calls')


def test_cli_returns_failure_exit_for_common_runner_failure(monkeypatch,capsys):
    from scripts.quality_comparison import main
    async def failed(*a,**kw):
        return dict(status='QUALITY_TEST_FAILED_NO_SEND',model_calls=3,NO_SEND=True)
    monkeypatch.setattr(qc,'execute',failed)
    code=main(['execute','--configuration','/private/config','--configuration-sha256','0'*64,'--enable-model-calls'])
    assert code==2
    assert json.loads(capsys.readouterr().out)['model_calls']==3


def _guard_fixture(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from app.jobs import unified_market_snapshot as regular
    from app.services import exact_research_lease, one_shot_window, quality_comparison_origin
    starts=datetime.now(timezone.utc)-timedelta(seconds=1)
    end=starts+timedelta(hours=1)
    cfg=dict(not_before=starts.isoformat(),deadline=end.isoformat(),schedule={},queue={},candidate={'commit':'candidate'})
    config=SimpleNamespace(shared_lease_path=str(tmp_path/'pair.lease'),code_commit='OPERATING_OLD_PIN')
    manifest={}
    record={'proof':{'cutoff':'2026-12-09T21:00:00+00:00'}}
    origin=object()
    base=tmp_path/'existing-private-model-runtime';base.mkdir()
    (base/'model-call-pacing').mkdir()
    sequence=[]
    @contextmanager
    def lease(path,**kw):
        assert kw == {'existing':True};sequence.append('lease acquired')
        try:yield 7
        finally:sequence.append('lease released')
    @contextmanager
    def inherited(fd,path):
        assert fd==7;sequence.append('lease inherited');yield
    def boundary(*args,**kw):
        sequence.append('actual installed calendar')
        return dict(starts_at=starts.isoformat(),ends_at=end.isoformat(),boundary=(end+timedelta(seconds=30)).isoformat())
    def idle(*args):
        sequence.append('actual queue')
        return dict(state='IDLE')
    monkeypatch.setattr(qc,'_read_live',lambda *a:(cfg,config,manifest))
    monkeypatch.setattr(qc,'_origin',lambda x:origin)
    monkeypatch.setattr(quality_comparison_origin,'origin_record',lambda x:record)
    monkeypatch.setattr(regular,'_local_model_runtime_preflight',lambda **kw:(base,{}))
    monkeypatch.setattr(regular,'_local_lock',lease)
    monkeypatch.setattr(exact_research_lease,'inherited_schedule_lease',inherited)
    monkeypatch.setattr(one_shot_window,'observe_boundary',boundary)
    monkeypatch.setattr(qc,'_queue_idle',idle)
    monkeypatch.setattr(regular,'_local_model_binding',lambda c:dict(existing_binding=True))
    monkeypatch.setattr(regular,'_local_execution_profile',lambda c:SimpleNamespace(contract='SOL_61_HIGH_EXECUTION_V2'))
    def source_read(*args):
        sequence.append('archived source and plan verified')
        return dict(status='SYNTHETIC_SOURCE_ONLY')
    monkeypatch.setattr(qc,'_source_preflight',source_read)
    return cfg,config,base,sequence


def test_preflight_uses_existing_lease_calendar_queue_and_global_pacing_without_execution(tmp_path,monkeypatch):
    cfg,config,base,sequence=_guard_fixture(tmp_path,monkeypatch)
    async def forbidden(*a,**kw):raise AssertionError('preflight dispatched')
    monkeypatch.setattr(qc,'_execute_prepared',forbidden)
    result=asyncio.run(qc.execute('/private/config',expected_configuration_sha256='0'*64,preflight_only=True))
    assert result['status']=='PREFLIGHT_PASS_NOT_EXECUTED'
    assert result['model_calls']==result['financial_calls']==0
    assert result['guards']['spacing_root']==str(base/'model-call-pacing')
    assert result['guards']['operating_code_commit']=='OPERATING_OLD_PIN'
    assert result['guards']['candidate']=={'commit':'candidate'}
    assert sequence==['lease acquired','lease inherited','actual installed calendar','actual queue',
                      'archived source and plan verified','lease released']


@pytest.mark.parametrize('blocked',['calendar','queue','pacing'])
def test_guard_failure_cannot_call_executor(tmp_path,monkeypatch,blocked):
    from app.services import one_shot_window
    cfg,config,base,sequence=_guard_fixture(tmp_path,monkeypatch)
    async def forbidden(*a,**kw):raise AssertionError('model-only runner must not start')
    monkeypatch.setattr(qc,'_execute_prepared',forbidden)
    def reject(*a,**kw):raise ValueError('observed busy')
    if blocked=='calendar':monkeypatch.setattr(one_shot_window,'observe_boundary',reject)
    elif blocked=='queue':monkeypatch.setattr(qc,'_queue_idle',reject)
    else:(base/'model-call-pacing').rmdir()
    with pytest.raises(ValueError):asyncio.run(qc.execute('/private/config',expected_configuration_sha256='0'*64))
    if blocked!='pacing':assert sequence[-1]=='lease released'


def test_live_runner_receives_shared_pacing_not_output_parent(tmp_path,monkeypatch):
    cfg,config,base,sequence=_guard_fixture(tmp_path,monkeypatch)
    seen=[]
    async def execute(*args, resume=None):
        assert resume is None  # initial run, not a resumed invocation
        seen.append(args)
        assert sequence[-1]=='actual queue'
        return dict(status='SYNTHETIC_ONLY')
    monkeypatch.setattr(qc,'_execute_prepared',execute)
    def finish(*args):
        assert sequence[-1]=='lease released'
        sequence.append('postprocessing after release')
        return args[-1]
    monkeypatch.setattr(qc,'_finish_comparison',finish)
    result=asyncio.run(qc.execute('/private/config',expected_configuration_sha256='0'*64))
    assert result['status']=='SYNTHETIC_ONLY' and len(seen)==1
    assert seen[0][4]==base/'model-call-pacing'
    assert seen[0][3]=={'existing_binding':True}
    assert sequence[-2:]==['lease released','postprocessing after release']


@pytest.mark.parametrize('through',['MARKET','A','B2'])
def test_common_runner_stops_exactly_after_newly_executed_prefix(tmp_path,monkeypatch,through):
    """Synthetic stage responses exercise the real envelope/order and ledger.

    Source issuance itself is tested separately. No worker or source authority
    is claimed by this loop boundary fixture.
    """
    from tests.test_quality_comparison_admission import _accounting,_accept
    from app.services import research_no_send_run as common
    from app.services.unified_runtime_v2 import StageResultV2
    origin,original,approval,plan,ledger,budget=_accounting(tmp_path,through=through)
    receipt={'synthetic':'source acceptance'}
    state=ledger.state()
    # Match the receipt that the synthetic accounting fixture already admitted.
    raw=json.loads(ledger.path.read_text().splitlines()[1])
    receipt=raw['value']['receipt']
    owner=SimpleNamespace(acceptance=lambda:receipt)
    child=common.MarketResearchChild(plan,owner)
    monkeypatch.setattr(common.MarketResearchChild,'verify',lambda self:None)
    child_binding=dict(run_id=plan.cohort.run_id,market='us',source_generation=plan.cohort.source_generation)
    bridge=SimpleNamespace(child=child,child_binding=child_binding,model=SimpleNamespace(call_budget=budget))
    bridge.snapshot=lambda:dict(child_binding=child_binding,collection=dict(market='us',
        monitoring_input=dict(source_generation_id=plan.cohort.source_generation),
        production_envelope=dict(generation_id=plan.cohort.run_id)))
    calls=[]
    async def stage(request,directory):
        calls.append(request['stage'])
        for slot in plan.slots:
            if slot.stage==request['stage']:
                _accept(budget,slot,len(calls)*100+list(plan.slots).index(slot))
        return StageResultV2(run_id=request['run_id'],generation_id=request['run_id'],
            snapshot_sha256=request['snapshot_sha256'],request_sha256=digest(request),stage=request['stage'],
            status='PASS',output={'synthetic':True})
    bridge.stage=stage
    artifact=SimpleNamespace(measure=lambda:{'synthetic_bytes':0})
    before=original.read_bytes()
    result=asyncio.run(common._run(bridge,tmp_path/'result',local_output_rejection=False,
        artifacts=artifact,stop_after_stage=through))
    expected=list(qc.MODEL_STAGES[:qc.MODEL_STAGES.index(through)+1])
    assert result['status']=='QUALITY_STAGE_COMPLETE_NO_SEND',result
    assert calls==expected and [r['stage'] for r in result['stage_receipts']]==expected
    assert 'messages' not in result and not (tmp_path/'result'/'render').exists()
    assert ledger.state()['state']=='QUALITY_STAGE_COMPLETE_NO_SEND'
    assert ledger.state()['rendered_markets']=={}
    assert original.read_bytes()==before


def test_stage_stop_is_rejected_on_ordinary_operating_ledger(tmp_path):
    from app.services import research_no_send_run as common
    bridge=object.__new__(common.PreparedResearchBridge)
    bridge.model=SimpleNamespace(call_budget=SimpleNamespace(run_ledger=SimpleNamespace(identity={})))
    with pytest.raises(ValueError,match='bound_comparison_ledger'):
        asyncio.run(common.run_prepared_research(bridge,root=tmp_path,enabled=True,stop_after_stage='B'))


@pytest.mark.parametrize('original_boundary',['original_run','request_path'])
def test_control_files_cannot_be_written_beside_source_or_sdi_request(tmp_path,monkeypatch,original_boundary):
    from app.jobs import unified_market_snapshot as regular
    originals=dict(original_run=str(tmp_path/'original'),original_runtime=str(tmp_path/'runtime'),
        request_path=str(tmp_path/'requests'/'original.json'))
    manifest=tmp_path/'manifest.json'
    manifest.write_text(json.dumps(dict(contract=qc.CONTRACT,model_dispatch_authority=False,
        origin=dict(market='kr',subjects=['000001']),original=originals)))
    monkeypatch.setattr(regular,'read_local_configuration',lambda *a:SimpleNamespace(run_root=tmp_path/'Operating'))
    def capture_forbidden(**kw): raise AssertionError('must reject before observation write')
    monkeypatch.setattr(qc,'capture_schedule',capture_forbidden)
    parent=Path(originals[original_boundary])
    if original_boundary=='request_path':parent=parent.parent
    now=datetime.now(timezone.utc)
    with pytest.raises(ValueError,match='separate_from_original'):
        qc.prepare_live(manifest_path=manifest,configuration_path=parent/'trial.json',
            regular_configuration=str(tmp_path/'operating-config.json'),output_root=tmp_path/'trial',
            test_id='qc-control-boundary',not_before=now.isoformat(),deadline=(now+timedelta(hours=1)).isoformat(),
            mcp_source=str(tmp_path/'MCP'),mcp_python='/unused/python',policy=str(tmp_path/'policy'),
            consumer_pid=42,job_root=tmp_path/'jobs',base_catalog=tmp_path/'catalog')
    assert not (parent/'trial.json').exists()


def test_preflight_cannot_pass_when_archived_source_admission_fails(tmp_path,monkeypatch):
    _,_,_,sequence=_guard_fixture(tmp_path,monkeypatch)
    def reject(*a):raise ValueError('archived payload mismatch')
    monkeypatch.setattr(qc,'_source_preflight',reject)
    with pytest.raises(ValueError,match='archived payload mismatch'):
        asyncio.run(qc.execute('/private/config',expected_configuration_sha256='0'*64,preflight_only=True))
    assert sequence[-1]=='lease released'


def test_failed_accounting_never_reports_zero_model_calls_or_confirmed_cleanup():
    def unreadable():raise ValueError('corrupt journal')
    bridge=SimpleNamespace(model=SimpleNamespace(_worker_group_stop=True,observations={
        'B2-AAA':dict(worker_dispatched=True,worker_group_reaped=None)}))
    observed=qc._cleanup_observation(SimpleNamespace(state=unreadable),bridge)
    assert observed['ledger_observation']=='UNOBSERVED'
    assert observed['model_total'] is None and observed['http_total'] is None
    assert observed['worker_cleanup']=='UNCONFIRMED'


def test_finish_reports_actual_failed_counts_after_lease_release(tmp_path,monkeypatch):
    from app.services import quality_comparison_origin as origins
    output=tmp_path/'trial';output.mkdir()
    origin=object()
    row=dict(proof_sha256='f'*64,proof=dict(subjects=['AAA'],cutoff='2026-12-09T21:00:00+00:00'))
    monkeypatch.setattr(origins,'origin_record',lambda o:row)
    monkeypatch.setattr(origins,'verify_origin',lambda o,**kw:row['proof'])
    monkeypatch.setattr(qc,'_git_identity',lambda:dict(commit='candidate',tree='tree'))
    cfg=dict(output_root=str(output),candidate=dict(commit='candidate',tree='tree'),mode='STAGE',
        through_stage='B2',test_id='qc-failed')
    accounting=dict(model_total=3,http_total=0,db_connection_attempts=0,worker_cleanup='CONFIRMED_REAPED')
    error=ValueError('original failure')
    with pytest.raises(ValueError,match='original failure'):
        qc._finish_comparison(cfg,origin,dict(result=None,error=error,accounting=accounting,
            selected_subjects=['AAA'],execution_profile='SYNTHETIC'))
    terminal=json.loads((output/'terminal.json').read_text())
    assert terminal['status']=='QUALITY_TEST_FAILED_NO_SEND'
    assert terminal['quality_comparison']['new_model_calls']==3
    assert terminal['quality_comparison']['new_financial_calls']==0
    assert terminal['quality_comparison']['parent_shared_lease_released'] is True


def test_end_code_drift_prevents_quality_success(tmp_path,monkeypatch):
    from app.services import quality_comparison_origin as origins
    output=tmp_path/'trial';output.mkdir()
    row=dict(proof_sha256='f'*64,proof=dict(subjects=['AAA'],cutoff='2026-12-09T21:00:00+00:00'))
    monkeypatch.setattr(origins,'origin_record',lambda o:row)
    monkeypatch.setattr(origins,'verify_origin',lambda o,**kw:row['proof'])
    monkeypatch.setattr(qc,'_git_identity',lambda:dict(commit='changed'))
    cfg=dict(output_root=str(output),candidate=dict(commit='expected'),mode='FULL',through_stage=None,test_id='qc-drift')
    accounting=dict(model_total=5,http_total=0,db_connection_attempts=0,worker_cleanup='CONFIRMED_REAPED')
    with pytest.raises(ValueError,match='candidate_code_changed_during_execution'):
        qc._finish_comparison(cfg,object(),dict(result=dict(status='RENDER_VERIFIED_NO_SEND'),error=None,
            accounting=accounting,selected_subjects=['AAA'],execution_profile='SYNTHETIC'))
    terminal=json.loads((output/'terminal.json').read_text())
    assert terminal['status']=='QUALITY_TEST_FAILED_NO_SEND'
    assert terminal['engine_status']=='RENDER_VERIFIED_NO_SEND'
