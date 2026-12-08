"""Exercise the real saved-B2 loop/transport with dedicated local Python workers."""
import asyncio
from contextlib import contextmanager, suppress
import ctypes
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

from app.services import preopen_b2_supplement as supplement, production_model_transport as wire
from app.services.codex_runtime_state_service import runtime_state_namespace_hash
from app.services.official_codex_production_executor import _run_observed_market
from app.services.official_codex_shadow_transport_service import OfficialShadowError
from app.services.preopen_briefing import effective_view
from app.services.production_b2_execution import authorize_b2
from app.services.unified_run_artifacts import durable_json, load_json
from app.services.unified_snapshot_contract import digest
from app.services.vnext_execution_profile import SOL_HIGH_V1
from tests import test_newbuyer_b2_v2 as shapes
from tests.test_c22bf_timeout import FixtureWorker
from tests.test_c22y_sol_high_contract import installation
from tests.test_production_b2_execution import body, request_and_auth


def local_worker(mode, success_path):
    raw = sys.stdin.buffer.read()
    frame = json.loads(raw)
    directory = Path(frame['directory'])
    request = wire.request_from_frame(frame)
    state = directory/'runtime-state'/runtime_state_namespace_hash(directory.name)
    state.mkdir(parents=True)
    if mode in {'accept', 'accept_with_descendant'}:
        if mode == 'accept_with_descendant':
            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'])
            (directory/'child.pid').write_text(str(child.pid))
        asyncio.run(FixtureWorker(Path(success_path).read_bytes(), []).communicate(raw))
        return
    cli = """
import os, subprocess, sys, time
from pathlib import Path
if sys.argv[1] == 'child':
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'])
    Path(sys.argv[2]).write_text(str(child.pid))
print('{"type":"turn.started"}', flush=True)
time.sleep(20)
"""
    command = [sys.executable, '-c', cli, mode, str(directory/'child.pid'), '--sandbox', 'read-only']
    with (directory/'events.jsonl').open('wb') as out, (directory/'events.stderr').open('wb') as err:
        try:
            _run_observed_market(command, cwd=directory/'approved-input', prompt=b'fixture',
                                 stdout=out, stderr=err, timeout=.4, options={}, request=request,
                                 receipt={'invocation_identity_sha256': digest(frame['request_id'])})
        except OfficialShadowError as exc:
            assert exc.code == 'TRANSPORT_TIMEOUT'
            durable_json(directory/'transport-receipt.json', dict(status='FAIL', error_code=exc.code,
                         process_started=True, cli_returncode=exc.cli_returncode), exclusive=True)


@contextmanager
def reap_fixture_descendants(runtime, workers):
    # Some Linux CI containers have no init reaper. Adopt only this fixture's
    # orphans and wait for their exact PIDs. macOS reaps them through launchd.
    linux = sys.platform.startswith('linux')
    if linux:
        libc = ctypes.CDLL(None, use_errno=True)
        previous = ctypes.c_int()
        assert libc.prctl(37, ctypes.byref(previous), 0, 0, 0) == 0
        assert libc.prctl(36, 1, 0, 0, 0) == 0
    done = Event()

    def wait_children():
        while not done.wait(.01):
            for f in runtime.glob('*/child.pid'):
                with suppress(ChildProcessError, ValueError):
                    os.waitpid(int(f.read_text()), os.WNOHANG)

    thread = Thread(target=wait_children, daemon=True)
    if linux:
        thread.start()
    try:
        yield
    finally:
        try:
            for worker in workers:
                with suppress(ProcessLookupError):
                    os.killpg(worker.pid, signal.SIGKILL)
            deadline = monotonic() + 3
            for worker in workers:
                while monotonic() < deadline:
                    try:
                        os.killpg(worker.pid, 0)
                    except ProcessLookupError:
                        break
                    sleep(.01)
                else:
                    pytest.fail(f'fixture group {worker.pid} survived final teardown')
        finally:
            if linux:
                done.set()
                thread.join()
                assert libc.prctl(36, previous.value, 0, 0, 0) == 0


def contexts(monkeypatch):
    result = {}
    inherited = shapes.base_subject
    for ticker in ('ONE', 'TWO'):
        symbol = dict(ticker=ticker, security_id='security-'+ticker)
        sub = inherited()
        sub.update(symbol)
        sub['tactical_catalog'][0].update(symbol)
        with monkeypatch.context() as m:
            m.setattr(shapes, 'base_subject', lambda: sub)
            request, _, binding = request_and_auth()
        auth = authorize_b2(request, **binding, execution_profile=SOL_HIGH_V1)
        result[ticker] = SimpleNamespace(authorization=auth, current_binding=binding, request=request,
                                          descriptor_sha256=digest(ticker))
    return result


@pytest.mark.parametrize('mode', ['descendant_timeout', 'cleanup_denied', 'clean_timeout', 'success_cleanup_denied'])
def test_local_saved_worker_lifetime(tmp_path, monkeypatch, installation, record_property, mode):
    from app.services import stock_render_context

    clock = lambda: datetime.now(timezone.utc)
    tickers = ('ONE', 'TWO')
    saved = contexts(monkeypatch)
    base = SimpleNamespace(is_current=True, status='PARTIAL', subjects=(*tickers, 'HEALTHY'), generation_id='fictional-generation',
        source_generation_id='fictional-generation', cutoff=clock()-timedelta(days=1), terminal={'child_binding':{'include_summary':True}},
        omitted={t:{'status':'B2_UNISSUED_TIMEOUT'} for t in tickers}, rows=(),
        messages=({'message_id':'MARKET_US','text':'시장 원문'}, {'message_id':'SUMMARY_US','text':'저장 Summary'},
                  {'message_id':'HEALTHY','text':'완료 종목 원문'}))
    opening = tmp_path/'opening'/'2026-12-01'
    opening.mkdir(parents=True)
    window = SimpleNamespace(opening_session=datetime.fromisoformat(opening.name).date(),
                             collection_end=clock()+timedelta(minutes=15))
    monkeypatch.setattr(stock_render_context, 'load_saved_render_context', lambda *,ticker, **_: saved[ticker])
    plan = supplement.prepare_supplement(opening, 'us', window, base, tmp_path)
    first, second = plan.contexts
    reply = tmp_path/'valid-fixture-response'
    denied = mode in {'cleanup_denied', 'success_cleanup_denied'}
    success_with_denied_cleanup = mode == 'success_cleanup_denied'
    reply.write_bytes(body(saved[first if success_with_denied_cleanup else second].request))
    monkeypatch.setattr(supplement, '_finish', lambda p,c,a: ('RENDERED_COMPLETED', {'message_id':c.authorization.ticker}))
    runtime = tmp_path/'runtime'
    binding = json.loads(json.dumps(asdict(installation[1]), default=str))
    workers = []
    dispatched = []
    spawned = []
    observed_absent_before_next = []
    cleanup_signals = []
    original_transport = wire.saved_b2_transport
    settings = dict(binding=binding, runtime_root=runtime)
    killpg = os.killpg

    async def worker_factory(*args, **kwargs):
        if workers:
            with pytest.raises(ProcessLookupError):
                killpg(workers[-1].pid, 0)
            observed_absent_before_next.append(clock().isoformat())
        action = ('accept_with_descendant' if success_with_denied_cleanup else
                  'child' if mode != 'clean_timeout' else 'accept' if workers else 'plain')
        env = dict(kwargs.pop('env'), PYTHONPATH=os.pathsep.join(sys.path))
        dispatched.append(clock().isoformat())
        worker = await asyncio.create_subprocess_exec(sys.executable, '-B', __file__, action, str(reply),
                                                       env=env, **kwargs)
        spawned.append(clock().isoformat())
        workers.append(worker)
        return worker

    def make(**kwargs):
        model = original_transport(**kwargs)
        model.worker_factory = worker_factory
        return model

    monkeypatch.setattr(wire, 'saved_b2_transport', make)
    with reap_fixture_descendants(runtime, workers):
        with monkeypatch.context() as m:
            def signal_group(pgid, sig):
                if sig == signal.SIGKILL and any(w.pid == pgid for w in workers):
                    active_children = []
                    for child in runtime.glob('*/child.pid'):
                        pid = int(child.read_text())
                        with suppress(ProcessLookupError):
                            if os.getpgid(pid) == pgid:
                                active_children.append(pid)
                    cleanup_signals.append(dict(at=clock().isoformat(), group=pgid,
                                                active_descendants=active_children))
                    if denied:
                        raise PermissionError('fixture refused group cleanup')
                return killpg(pgid, sig)
            m.setattr(os, 'killpg', signal_group)
            rows, report = asyncio.run(supplement.complete_supplement(plan, clock=clock, runtime=settings))
            proof = {}
            for t in plan.contexts:
                outcome = supplement._outcome_path(plan,t)/'outcome.json'
                if outcome.exists():
                    proof[t] = load_json(outcome)['observation']
            assert rows[first]['status'] == ('OUTCOME_UNKNOWN' if success_with_denied_cleanup else 'TRANSPORT_TIMEOUT')
            assert proof[first]['worker_reaped'] and proof[first]['worker_returncode'] == 0
            if success_with_denied_cleanup:
                from app.services.unified_run_artifacts import sha256_bytes

                assert proof[first]['raw_sha256'] == sha256_bytes(reply.read_bytes())
                assert not any((parent/'accepted.json').exists() for parent in opening.rglob('execution'))
                with pytest.raises(ValueError, match='saved_b2_worker_raw_proof_drift'):
                    wire.saved_b2_completed_raw(runtime, plan.frozen['invocation_run_id'], saved[first].authorization)
            else:
                assert proof[first]['cli_returncode'] == -signal.SIGKILL
            if denied:
                assert rows[second]['status'] == 'WORKER_GROUP_CLEANUP_UNCONFIRMED'
                assert proof[first]['worker_group_reaped'] is not True
                assert report['worker_dispatched'] == report['reserved'] == 1
                del plan.contexts[first]  # Restart even when the stopped ticker loses its context.
            else:
                assert len(observed_absent_before_next) == 1
                assert proof[first]['worker_group_reaped'] is True and proof[second]['worker_group_reaped'] is True
                assert proof[first]['worker_group_checked_at'] <= dispatched[1]
                assert report['worker_dispatched'] == report['reserved'] == 2
                with pytest.raises(ProcessLookupError):
                    killpg(workers[-1].pid, 0)
            if mode != 'clean_timeout':
                assert effective_view('us',base,rows).messages == base.messages
                assert {w.pid for w in workers} == {r['group'] for r in cleanup_signals if r['active_descendants']}
            assert report['model_accepted'] == report['rendered_completed'] == int(mode=='clean_timeout')
            before = len(workers)
            _, again = asyncio.run(supplement.complete_supplement(plan, clock=clock, runtime=settings))
            assert len(workers) == before
            if denied:
                assert again['statuses'][second] == 'WORKER_GROUP_CLEANUP_UNCONFIRMED'
            assert len(list((runtime/'saved-b2-journal').rglob('*.intent.json'))) == before
        assert len(list(runtime.glob('*/child.pid'))) == (0 if mode=='clean_timeout' else before)
    keys = ('worker_reaped','worker_group_reaped','worker_group_checked_at','worker_returncode','cli_returncode',
            'timeout_layer','cleanup_status','remote_completion_and_billing')
    record_property('process_lifetime', json.dumps(dict(mode=mode, worker_spawn_requested_utc=dispatched, worker_spawn_confirmed_utc=spawned,
        cleanup_signals=cleanup_signals, prior_group_absent_utc=observed_absent_before_next, outcomes={t:{k:o.get(k) for k in keys} for t,o in proof.items()},
        statuses=report['statuses'], on_reentry=again['statuses'], reentry_dispatch=0, final_groups_absent=True,
        counts={k:report[k] for k in ('reserved','worker_dispatched','model_accepted','rendered_completed')})))


if __name__ == '__main__':
    local_worker(*sys.argv[1:])
