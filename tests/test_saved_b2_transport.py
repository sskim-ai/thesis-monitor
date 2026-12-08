"""Offline checks of the saved B2 worker, journal, raw recovery and limits."""
import asyncio
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import errno
import json
from pathlib import Path
from types import SimpleNamespace
import subprocess

import pytest

from app.services import production_model_transport as wire
from app.services.production_b2_execution import ModelTransportError, authorize_b2, execute_b2, recover_saved_b2
from app.services.vnext_execution_profile import SOL_HIGH_V1
from app.services.unified_run_artifacts import durable_json
from app.services.unified_snapshot_contract import digest
from tests.test_c22bf_timeout import FixtureWorker
from tests.test_c22y_sol_high_contract import installation
from tests.test_production_b2_execution import request_and_auth, body


def setup_model(tmp_path, binding, seconds=900):
    request, _, current = request_and_auth()
    auth = authorize_b2(request, **current, execution_profile=SOL_HIGH_V1)
    root = tmp_path / 'runtime'
    model = wire.saved_b2_transport(binding=json.loads(json.dumps(asdict(binding),default=str)),
        runtime_root=root, market='us', opening_session='2026-12-01',
        invocation_run_id='preopen-fixture', base_terminal_sha256=digest('unchanged-terminal'),
        candidates=[(request,auth,current)], collection_end=datetime.now(timezone.utc)+timedelta(seconds=seconds))
    return model,request,auth,current


def test_original_saved_wire_success_and_accepted_crash_recovery(installation,tmp_path):
    model,request,auth,current=setup_model(tmp_path, installation[1])
    calls=[]
    async def worker(*args,**kwargs):
        return FixtureWorker(body(request),calls)
    model.worker_factory=worker
    path=tmp_path/'opening'
    result=asyncio.run(execute_b2(request,auth,current_binding=current,transport=model,directory=path))
    assert len(calls)==1 and calls[0]['run_id']=='preopen-fixture' and calls[0]['maximum']==1
    assert result['generation_id']==auth.generation_id!='preopen-fixture'
    assert (path/'attempt-1/receipt.json').is_file()
    assert result['attempts'][0]['execution_observation']['worker_dispatched'] is True
    observation=wire.saved_b2_observation(model.runtime_root,'preopen-fixture',auth.ticker)
    assert observation==model.observations[auth.ticker]
    assert observation['cli_started'] is None and observation['remote_completion_and_billing']=='UNOBSERVED'
    (path/'accepted.json').unlink()
    assert recover_saved_b2(request,auth,current_binding=current,directory=path)==result
    raw=path/'attempt-1/response.raw'
    raw.write_bytes(raw.read_bytes()+b' ')
    with pytest.raises(ValueError,match='incomplete_or_unbound'):
        recover_saved_b2(request,auth,current_binding=current,directory=path)
    # Reconstruct the budget against its frozen ledger rather than resetting slots.
    model.call_budget.journal.__init__(model.runtime_root,model.saved_plan)
    with pytest.raises((FileExistsError,ValueError)):
        model.call_budget.journal.reserve(auth.ticker, 'another-attempt')


@pytest.mark.parametrize('extra', [0, 1])
def test_saved_output_limit_uses_exact_wire_bytes(installation, tmp_path, extra):
    model, request, auth, current = setup_model(tmp_path, installation[1])
    calls = []
    raw = body(request).ljust(128 * 1024 + extra, b' ')

    async def worker(*args, **kwargs):
        return FixtureWorker(raw, calls)

    model.worker_factory = worker
    path = tmp_path / 'opening'
    run = execute_b2(request, auth, current_binding=current, transport=model, directory=path)
    if extra:
        with pytest.raises(ValueError, match='sol_high_worker_receipt_drift_or_output_limit'):
            asyncio.run(run)
        assert not (path / 'accepted.json').exists()
    else:
        assert asyncio.run(run)['status'] == 'PASS'
        assert (path / 'attempt-1/response.raw').read_bytes() == raw
    assert len(calls) == model.total == 1


def test_saved_worker_denies_frame_scope_changes(installation,tmp_path):
    model,request,auth,current=setup_model(tmp_path,installation[1])
    class Tamper(FixtureWorker):
        async def communicate(self,raw):
            frame=json.loads(raw)
            frame['slot_scope']['payload_sha256']=digest('unrelated')
            with pytest.raises(ValueError,match='drift'):
                wire.request_from_frame(frame)
            return await super().communicate(raw)
    async def worker(*a,**kw):
        return Tamper('auth',[])
    model.worker_factory=worker
    with pytest.raises(ModelTransportError,match='AUTHENTICATION_FAILED'):
        asyncio.run(execute_b2(request,auth,current_binding=current,transport=model,directory=tmp_path/'opening'))
    state=json.loads(next(model.call_budget.journal.root.glob('*.outcome.json')).read_bytes())
    assert state['status']=='FAILED' and model.total==1


def test_saved_deadline_rechecked_and_no_call_without_room(installation,tmp_path,monkeypatch):
    model,request,auth,current=setup_model(tmp_path, installation[1],seconds=200)
    model.worker_factory=lambda *a,**kw: pytest.fail('worker started after admission closed')
    with pytest.raises(ValueError,match='INSUFFICIENT_PREPARATION_WINDOW'):
        asyncio.run(execute_b2(request,auth,current_binding=current,transport=model,directory=tmp_path/'opening'))
    assert model.total==0 and not list(model.call_budget.journal.root.glob('*.intent.json'))


@pytest.mark.parametrize('failure,layer', [('parent','PARENT'),('cli','CLI'),('start',None),('spawn_unknown',None)])
def test_reaps_and_reports_only_observed_events(installation,tmp_path,monkeypatch,failure,layer):
    model,request,auth,current=setup_model(tmp_path,installation[1])
    timers=[]
    wait_for=asyncio.wait_for
    async def observed_wait(coro,timeout):
        timers.append(timeout)
        return await wait_for(coro,timeout)
    monkeypatch.setattr(asyncio,'wait_for',observed_wait)
    class Failed(FixtureWorker):
        async def communicate(self,raw):
            if failure=='parent':
                raise TimeoutError()
            path=Path(json.loads(raw)['directory'])
            durable_json(path/'market-cli-exit.json',dict(process_started=True,timed_out=True,
                first_event='turn.started',last_event='turn.started',completed_turns=0))
            durable_json(path/'transport-receipt.json',dict(status='FAIL',error_code='TRANSPORT_TIMEOUT',
                process_started=True,cli_returncode=-9))
    async def worker(*a,**kw):
        if failure=='start':
            raise FileNotFoundError(errno.ENOENT, 'offline test worker missing', wire.sys.executable)
        if failure=='spawn_unknown':
            raise OSError('offline test spawn state unknown')
        return Failed(None,[])
    model.worker_factory=worker
    with pytest.raises((ModelTransportError,OSError)):
        asyncio.run(execute_b2(request,auth,current_binding=current,transport=model,directory=tmp_path/'opening'))
    observation=wire.saved_b2_observation(model.runtime_root,'preopen-fixture',auth.ticker)
    dispatched = {'parent':True, 'cli':True, 'start':False, 'spawn_unknown':None}[failure]
    assert observation['timeout_layer']==layer and observation['worker_dispatched'] is dispatched
    assert observation['transport_error_code'] == {'parent':'PARENT_TIMEOUT', 'cli':'TRANSPORT_TIMEOUT'}.get(failure)
    assert observation['remote_completion_and_billing']=='UNOBSERVED'
    assert all(600<x<=630 for x in timers)
    outcome=json.loads(next(model.call_budget.journal.root.glob('*.outcome.json')).read_bytes())
    assert outcome['status']==('OUTCOME_UNKNOWN' if failure=='parent' else 'FAILED')


@pytest.mark.parametrize('parent_completed',[True,False])
def test_only_confirmed_worker_raw_survives_before_b2_validation(installation,tmp_path,parent_completed):
    model,request,auth,current=setup_model(tmp_path,installation[1])
    class Complete(FixtureWorker):
        async def communicate(self, frame):
            value=await super().communicate(frame)
            path=Path(json.loads(frame)['directory'])/'transport-receipt.json'
            row=json.loads(path.read_bytes())
            raw=(path.parent/'raw-output.json').read_bytes()
            row['transport'].update(cli_returncode=0,input_boundary={'state':'DECLARED_INPUT_WITH_DOCUMENTED_RUNTIME_LIMITS'},
                                    raw_bytes=len(raw),raw_sha256=wire.sha256_bytes(raw))
            durable_json(path,row)
            return value
    async def worker(*a,**kw):
        return Complete(body(request),[])
    model.worker_factory=worker
    directory=tmp_path/'opening'
    result=asyncio.run(execute_b2(request,auth,current_binding=current,transport=model,directory=directory))
    (directory/'accepted.json').unlink()
    (directory/'attempt-1/response.raw').unlink()
    (directory/'attempt-1/receipt.json').unlink()
    if not parent_completed:
        next(model.runtime_root.glob('preopen-fixture-*/parent-exit.json')).unlink()
    recovered=recover_saved_b2(request,auth,current_binding=current,directory=directory,
        runtime_root=model.runtime_root,invocation_run_id='preopen-fixture')
    assert result==recovered and model.total==1
    (directory/'accepted.json').unlink()
    (directory/'attempt-1/receipt.json').unlink()
    physical=next(model.runtime_root.glob('preopen-fixture-*/raw-output.json'))
    physical.write_bytes(physical.read_bytes()+b' ')
    with pytest.raises(ValueError,match='raw_proof_drift'):
        recover_saved_b2(request,auth,current_binding=current,directory=directory,
            runtime_root=model.runtime_root,invocation_run_id='preopen-fixture')


@pytest.mark.parametrize('seconds,count', [(630,1),(629.999,0)])
def test_admission_boundary(installation,tmp_path,monkeypatch,seconds,count):
    model,request,auth,current=setup_model(tmp_path,installation[1])
    monkeypatch.setattr(wire,'monotonic',lambda:400.)
    model.collection_deadline=400.+seconds
    calls=[]
    async def worker(*a,**kw):
        return FixtureWorker(body(request),calls)
    model.worker_factory=worker
    run=execute_b2(request,auth,current_binding=current,transport=model,directory=tmp_path/'opening')
    if count:
        assert asyncio.run(run)['status']=='PASS'
    else:
        with pytest.raises(ValueError,match='INSUFFICIENT_PREPARATION_WINDOW'):
            asyncio.run(run)
    assert len(calls)==model.total==count


def test_saved_budget_m_slots_terminal_outcomes_do_not_block_next(installation,tmp_path):
    model,_,_,_=setup_model(tmp_path,installation[1])
    base=model.saved_plan
    tuples=[base.targets[0].model_copy(update={'ticker':f'EXAMPLE{i}','security_id':f'EXAMPLE-{i}'}) for i in range(4)]
    plan=wire.SavedB2InvocationPlan.model_validate(dict(base.model_dump(),targets=tuples,invocation_run_id='preopen-many'))
    budget=wire.SavedB2CallBudget(plan,model.runtime_root)
    assert budget.maximum==4
    for i,target in enumerate(tuples):
        slot=plan.slot(target.ticker)
        physical=budget.consume(target.ticker,'B2',slot['payload_sha256'],slot_scope=slot,attempt=plan.invocation_run_id+f'-{i:032x}')
        assert physical==i+1
        budget.journal.finish(target.ticker,'OUTCOME_UNKNOWN' if i==0 else 'FAILED')
        with pytest.raises((ValueError,FileExistsError)):
            budget.consume(target.ticker,'B2',slot['payload_sha256'],slot_scope=slot,attempt=plan.invocation_run_id+'-other')


def test_post_admission_work_reduces_parent_deadline(installation,tmp_path,monkeypatch):
    model,request,auth,current=setup_model(tmp_path,installation[1])
    ticks=iter((200.,205.,211.,212.))
    monkeypatch.setattr(wire,'monotonic',lambda:next(ticks, 212.))
    model.collection_deadline=830.
    limits=[]
    wait_for=asyncio.wait_for
    async def measured(coroutine,timeout):
        limits.append(timeout)
        return await wait_for(coroutine,timeout)
    monkeypatch.setattr(asyncio,'wait_for',measured)
    async def worker(*args,**kwargs):
        return FixtureWorker(body(request),[])
    model.worker_factory=worker
    accepted=asyncio.run(execute_b2(request,auth,current_binding=current,transport=model,directory=tmp_path/'opening'))
    # Setup consumes the same hard deadline; one second of existing slack
    # remains reserved for process-group observation.
    assert accepted['status']=='PASS' and limits==[618.,617.]


@pytest.mark.parametrize('outcome', ['pass','timeout','start_failed'])
def test_actual_cli_observer_is_local_bounded_and_private(tmp_path,monkeypatch,outcome):
    from app.services import official_codex_production_executor as executor
    from app.services.official_codex_shadow_transport_service import OfficialShadowError
    from app.services.production_model_profile import SolHighWirePolicy
    sentinel=b'private-diagnostic-sample'
    class CLI:
        returncode=0
        def __init__(self,*args,stdout,stderr,**kwargs):
            if outcome=='start_failed':
                raise OSError('synthetic pre-start failure')
            self.stdout=stdout
            self.stderr=stderr
        def __enter__(self):
            return self
        def __exit__(self,*args):
            return False
        def communicate(self,prompt,timeout):
            assert timeout==600
            self.stderr.write(sentinel); self.stderr.flush()
            self.stdout.write(b'{"type":"turn.started"}\n'); self.stdout.flush()
            if outcome=='timeout':
                self.returncode=None
                raise subprocess.TimeoutExpired('fixture',timeout)
            self.stdout.write(b'{"type":"turn.completed"}\n'); self.stdout.flush()
        def poll(self):
            return self.returncode
        def kill(self):
            self.returncode=-9
        def wait(self):
            return self.returncode
    monkeypatch.setattr(executor.subprocess,'Popen',CLI)
    directory=tmp_path/'inputs'
    directory.mkdir()
    with (tmp_path/'events.jsonl').open('wb') as stdout,(tmp_path/'stderr').open('wb') as stderr:
        def run():
            return executor._run_observed_market(['fixture','--sandbox','read-only'],cwd=directory,prompt=b'fixture',
                stdout=stdout,stderr=stderr,timeout=600,options={},
                request=SimpleNamespace(binding=SimpleNamespace(version='fixture',executable_sha256=digest('cli')),
                                        execution_policy=SolHighWirePolicy()),
                receipt={'invocation_identity_sha256':digest('request')})
        if outcome=='pass':
            assert run().returncode==0
        else:
            with pytest.raises(OfficialShadowError if outcome=='timeout' else OSError):
                run()
    content=(tmp_path/'market-cli-exit.json').read_bytes()
    row=json.loads(content)
    assert sentinel not in content and row['observation_resolution_seconds']==.25
    assert (row['first_stdout_seconds'] is not None)==(outcome!='start_failed')
    assert (row['first_stderr_seconds'] is not None)==(outcome!='start_failed')
    assert row['completed_turns']==int(outcome=='pass') and row['timed_out']==(outcome=='timeout')


@pytest.mark.parametrize('exit_code', [0, 1])
def test_completed_worker_group_checked_after_success_or_nonzero(installation, tmp_path, monkeypatch, exit_code):
    model, request, auth, current = setup_model(tmp_path, installation[1])
    process = FixtureWorker(body(request), [])
    process.returncode = exit_code
    signals = []

    async def worker(*args, **kwargs):
        assert kwargs['start_new_session'] is True
        return process

    def signal_group(pgid, sig):
        assert pgid == process.pid
        signals.append(sig)
        # The descendant remains visible on the first poll after SIGKILL.
        if sig == 0 and signals.count(0) >= 3:
            raise ProcessLookupError

    model.worker_factory = worker
    monkeypatch.setattr(model, '_worker_session_matches', lambda pid: pid == process.pid)
    monkeypatch.setattr(wire.os, 'killpg', signal_group)
    run = execute_b2(request, auth, current_binding=current, transport=model, directory=tmp_path/'opening')
    if exit_code:
        with pytest.raises(ModelTransportError, match='WORKER_NONZERO'):
            asyncio.run(run)
    else:
        assert asyncio.run(run)['status'] == 'PASS'
    actual = wire.saved_b2_observation(model.runtime_root, model.saved_plan.invocation_run_id, auth.ticker)
    assert signals[:4] == [0, wire.signal.SIGKILL, 0, 0]
    assert actual['worker_group_reaped'] is True and actual['worker_reaped'] is True
    assert actual['worker_returncode'] == exit_code
    assert actual['transport_error_code'] == ('WORKER_NONZERO' if exit_code else None)
    assert datetime.fromisoformat(actual['worker_group_checked_at']).utcoffset() == timedelta(0)


def test_cancelled_spawn_with_no_handle_leaves_dispatch_and_group_unknown(installation, tmp_path):
    model, request, auth, current = setup_model(tmp_path, installation[1])

    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError

    model.worker_factory = cancelled
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(execute_b2(request, auth, current_binding=current, transport=model, directory=tmp_path/'opening'))
    actual = wire.saved_b2_observation(model.runtime_root, model.saved_plan.invocation_run_id, auth.ticker)
    assert actual['worker_dispatched'] is None and actual['worker_group_reaped'] is None
    assert actual['worker_group_checked_at'] is None
    assert actual['remote_completion_and_billing'] == 'UNOBSERVED'
