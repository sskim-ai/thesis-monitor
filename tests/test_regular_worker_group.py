"""Exercise real local regular workers with pinned synthetic model evidence."""

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from types import SimpleNamespace

import pytest

from app.services import production_model_transport as wire, research_no_send_run as research
from app.services.production_b2_execution import ModelTransportError
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import digest
from app.services.vnext_execution_profile import SOL_HIGH_V1
from tests import test_c22bf_timeout as fixture
from tests.test_c59_all_stage_retry import admitted
from tests.test_preopen_worker_group import reap_fixture_descendants


def local_worker(action):
    raw = sys.stdin.buffer.read()
    frame = json.loads(raw)
    directory = Path(frame['directory'])
    if action != 'clean':
        pipes = {} if action == 'inherited_pipes' else dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                                 stdin=subprocess.DEVNULL, **pipes)
        (directory / 'child.pid').write_text(str(child.pid))
    if action == 'hang':
        asyncio.run(asyncio.sleep(30))
    else:
        reply = 'timeout' if action == 'cli_timeout' else b'{}'
        asyncio.run(fixture.FixtureWorker(reply, []).communicate(raw))
    if action == 'nonzero':
        raise SystemExit(1)


@pytest.mark.parametrize('mode', [
    'success', 'inherited_pipes', 'already_absent', 'cli_timeout', 'worker_nonzero',
    'cleanup_denied', 'timeout_cleanup_denied', 'parent_timeout', 'parent_cancel', 'parent_exception',
])
def test_regular_local_worker_group_boundary(tmp_path, monkeypatch, record_property, mode):
    plan, budget, runtime = admitted(tmp_path, 'us', ('AAA',), batch_local=True)
    model = fixture.transport(tmp_path, monkeypatch, budget, runtime, iter(()), [])
    timer = SimpleNamespace(check=lambda: None, switch=lambda _: None, deadline={'overhead_seconds': 30})
    monkeypatch.setattr(research, 'current_stage_timer', lambda: timer)
    workers, prior_absent_at, signals = [], [], []
    signal_group = os.killpg
    denied = mode in {'cleanup_denied', 'timeout_cleanup_denied'}
    action = {
        'success': 'descendant', 'inherited_pipes': 'inherited_pipes', 'already_absent': 'clean',
        'cli_timeout': 'cli_timeout', 'worker_nonzero': 'nonzero', 'cleanup_denied': 'descendant',
        'timeout_cleanup_denied': 'cli_timeout', 'parent_timeout': 'hang', 'parent_cancel': 'hang',
        'parent_exception': 'hang',
    }[mode]

    async def wait_for_child():
        async with asyncio.timeout(10):
            while not list(runtime.glob('*/child.pid')):
                await asyncio.sleep(.01)

    async def spawn(*args, **kwargs):
        assert kwargs['start_new_session'] is True
        assert kwargs['stdout'] == kwargs['stderr'] == asyncio.subprocess.DEVNULL
        if workers:
            with pytest.raises(ProcessLookupError):
                signal_group(workers[-1].pid, 0)
            prior_absent_at.append(datetime.now(timezone.utc).isoformat())
        env = dict(kwargs.pop('env'), PYTHONPATH=os.pathsep.join(sys.path))
        process = await asyncio.create_subprocess_exec(sys.executable, '-B', __file__,
            action if not workers or mode == 'success' else 'clean', env=env, **kwargs)
        workers.append(process)
        if mode in {'parent_timeout', 'parent_exception'}:
            original_communicate = process.communicate

            async def communicate(frame):
                task = asyncio.create_task(original_communicate(frame))
                try:
                    await wait_for_child()
                    if mode == 'parent_exception':
                        raise RuntimeError('fixture communication failure')
                    async with asyncio.timeout(.01):
                        await asyncio.shield(task)
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

            process.communicate = communicate
        return process

    model.worker_factory = spawn

    def checked_signal(pgid, sig):
        if sig == signal.SIGKILL:
            assert any(pgid == worker.pid for worker in workers)
            signals.append(pgid)
            if denied:
                raise PermissionError('fixture refused group cleanup')
        signal_group(pgid, sig)

    def request(slot):
        row = fixture.req(plan, slot)
        row['payload']['prompt'] += '\nFROZEN_CONTEXT:\n{}'
        row['payload_sha256'] = digest(row['payload'])
        scope = budget.bind_stage(slot.stage, row)
        return row, dict(model=SOL_HIGH_V1.model, effort='high', timeout=600, stage=slot.stage, slot_scope=scope)

    async def exercise():
        slot = plan.slots[0]
        row, args = request(slot)
        call = model.request(row['payload'], **args)
        if mode == 'parent_cancel':
            task = asyncio.create_task(call)
            await wait_for_child()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif mode == 'parent_timeout':
            with pytest.raises(TimeoutError):
                await call
        elif mode == 'parent_exception':
            with pytest.raises(RuntimeError, match='fixture communication failure'):
                await call
        elif denied or mode == 'worker_nonzero':
            original = ('TRANSPORT_TIMEOUT' if mode == 'timeout_cleanup_denied'
                        else 'RECONCILIATION_REQUIRED' if denied else 'WORKER_NONZERO')
            with pytest.raises(ModelTransportError, match=original) as error:
                await call
            assert getattr(error.value, 'confirmed_timeout', None) is None
            if denied:
                with pytest.raises(ModelTransportError, match=wire.WORKER_GROUP_UNCONFIRMED):
                    await model.request(row['payload'], **args)
        else:
            assert await call == b'{}'
            budget.record_acceptance(slot.slot_id, payload_sha256=row['payload_sha256'],
                                     output_sha256=sha256_bytes(b'{}'))
            if mode == 'success':
                final = plan.slots[1]
                row, args = request(final)
                assert await model.request(row['payload'], **args) == b'{}'
        if not denied:
            with pytest.raises(ProcessLookupError):
                signal_group(workers[-1].pid, 0)

    with reap_fixture_descendants(runtime, workers):
        with monkeypatch.context() as patch:
            patch.setattr(os, 'killpg', checked_signal)
            asyncio.run(asyncio.wait_for(exercise(), timeout=15))
            witnesses = {row['worker_pid']: row for path in runtime.glob('*/parent-exit.json')
                         if (row := json.loads(path.read_bytes()))}
            assert len(witnesses) == model.total == len(workers)
            first = witnesses[workers[0].pid]
            assert first['worker_group_reaped'] is (None if denied else True)
            assert first['execution_integrity'] == (wire.WORKER_GROUP_UNCONFIRMED if denied else 'CONFIRMED')
            assert budget.retry_used == int(mode == 'cli_timeout')
            assert len(workers) == (2 if mode in {'success', 'cli_timeout'} else 1)
            assert len(prior_absent_at) == len(workers) - 1
            assert bool(signals) is (mode != 'already_absent')
            if mode == 'cleanup_denied':
                assert first['raw_bytes'] == 2 and first['raw_sha256'] == sha256_bytes(b'{}')
                assert first['worker_group_cleanup_status'] == 'GROUP_SIGNAL_UNAVAILABLE'
            if mode in {'parent_timeout', 'parent_cancel', 'parent_exception'}:
                assert first['status'] == 'INTERRUPTED' and first['child_reaped'] is True
                assert first['original_error'] == {'parent_timeout': 'TimeoutError', 'parent_cancel': 'CancelledError',
                                                   'parent_exception': 'RuntimeError'}[mode]
    record_property('worker_group_boundary', json.dumps(dict(
        scenario=mode, workers=len(workers), real_group_signals=signals,
        previous_group_absent_at=prior_absent_at, parent_witnesses=list(witnesses.values()),
        confirmed_retry_count=budget.retry_used, fixture_groups_absent_at_end=True)))


if __name__ == '__main__':
    local_worker(sys.argv[1])
