"""New-profile parent interruption uses real local, isolated process groups."""

import asyncio
from dataclasses import asdict
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys

import pytest

from app.services import production_model_transport as wire
from app.services import research_no_send_run as research
from app.services.model_execution_plan import FrozenCohort
from app.services.model_invocation_journal import read_invocation_journal
from app.services.vnext_execution_profile import SOL_HIGH_V2
from tests import test_model_retry_v2 as fixtures
from tests.test_preopen_worker_group import reap_fixture_descendants


def local_worker():
    """Validate the actual V2 frame, then hang without launching a model."""
    frame = json.loads(sys.stdin.buffer.read())
    request = wire.request_from_frame(frame)
    assert wire.request_profile(request) == SOL_HIGH_V2
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(20)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    (Path(frame["directory"]) / "child.pid").write_text(str(child.pid))
    asyncio.run(asyncio.sleep(20))


@pytest.mark.parametrize("mode", ["parent_timeout", "parent_cancel"])
def test_v2_parent_interruption_reaps_before_spacing_release(
    tmp_path, monkeypatch, record_property, mode
):
    def no_network(*_args, **_kwargs):
        raise AssertionError("local worker fixture must not access the network")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket.socket, "connect_ex", no_network)
    plan, budget, runtime = fixtures.admitted(tmp_path, ("AAA",))
    binding = fixtures.v2_binding(tmp_path, monkeypatch)
    monkeypatch.setattr(FrozenCohort, "verify_source_owner", lambda *_args: None)
    workers, signals, wait_limits, cleanup_checks = [], [], [], []
    real_signal_group = os.killpg
    real_wait_for = asyncio.wait_for

    async def wait_for_child():
        async with asyncio.timeout(10):
            while not list(runtime.glob("*/child.pid")):
                await asyncio.sleep(0.01)

    async def spawn(*_args, **kwargs):
        assert kwargs["start_new_session"] is True
        env = dict(kwargs.pop("env"), PYTHONPATH=os.pathsep.join(sys.path))
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-B", __file__, env=env, **kwargs
        )
        workers.append(process)
        if mode == "parent_timeout":
            original_communicate = process.communicate

            async def communicate(frame):
                task = asyncio.create_task(original_communicate(frame))
                try:
                    await wait_for_child()
                    # Trigger the same parent-timeout cleanup path promptly;
                    # the real production 300/330-second limits remain intact.
                    async with asyncio.timeout(0.01):
                        await asyncio.shield(task)
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

            process.communicate = communicate
        return process

    async def capture_wait_for(awaitable, timeout):
        wait_limits.append(timeout)
        return await real_wait_for(awaitable, timeout)

    model = wire.OfficialProductionModelTransport(
        binding=json.loads(json.dumps(asdict(binding), default=str)),
        runtime_root=runtime,
        spacing_root=tmp_path / "shared-pacing",
        execution_profile=SOL_HIGH_V2,
        call_budget=budget,
        worker_factory=spawn,
    )
    model.bind_cycle(market="us", run_id=plan.cohort.run_id)
    original_release = model._release_spacing

    def release(*, completed=False):
        if completed:
            assert len(workers) == 1 and workers[0].returncode is not None
            with pytest.raises(ProcessLookupError):
                real_signal_group(workers[0].pid, 0)
            cleanup_checks.append(True)
        original_release(completed=completed)

    model._release_spacing = release

    def checked_signal(pgid, sig):
        if sig == signal.SIGKILL:
            assert pgid in {worker.pid for worker in workers}
            signals.append(pgid)
        return real_signal_group(pgid, sig)

    async def exercise():
        slot = plan.slots[0]
        row = fixtures.fixture.payload_for(plan, slot)
        scope = budget.bind_stage("MARKET", row)
        bound = research._split_stage_deadline(research.stage_deadline(plan, "MARKET"), 600)
        loop = asyncio.get_running_loop()
        timer = research._StageTimer(bound, loop, loop.time() + 16200, 2)
        token = research._stage_timer.set(timer)
        try:
            async with timer.timeout:
                request = model.request(
                    row["payload"],
                    model=SOL_HIGH_V2.model,
                    effort=SOL_HIGH_V2.effort,
                    timeout=300,
                    stage="MARKET",
                    slot_scope=scope,
                )
                if mode == "parent_cancel":
                    task = asyncio.create_task(request)
                    await wait_for_child()
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                else:
                    with pytest.raises(TimeoutError):
                        await request
        finally:
            research._stage_timer.reset(token)

    with reap_fixture_descendants(runtime, workers):
        with monkeypatch.context() as patch:
            patch.setattr(os, "killpg", checked_signal)
            patch.setattr(asyncio, "wait_for", capture_wait_for)
            asyncio.run(real_wait_for(exercise(), 15))

            assert len(workers) == model.total == budget.physical_calls == 1
            assert budget.run_ledger.state()["model_total"] == 1
            journal = read_invocation_journal(budget.journal.path.read_bytes())
            assert not journal["timeouts"]
            assert budget.retry_used == 0
            assert signals == [workers[0].pid]
            assert cleanup_checks == [True]
            assert model._spacing_lock is None
            assert model._worker_group_stop is False
            assert all(0 < limit <= 329 for limit in wait_limits)
            witness = json.loads(next(runtime.glob("*/parent-exit.json")).read_bytes())
            assert witness["worker_group_reaped"] is True
            assert witness["child_reaped"] is True
            assert witness["execution_integrity"] == "CONFIRMED"
            assert witness["original_error"] == (
                "TimeoutError" if mode == "parent_timeout" else "CancelledError"
            )
            observation = next(iter(model.observations.values()))
            assert observation["parent_limit_seconds"] == 330
            pacing = json.loads((model.spacing_root / "model-call-spacing-v2.json").read_bytes())
            assert pacing["cleanup_monotonic"] > 0

    record_property(
        "v2_local_worker_cleanup",
        json.dumps(
            dict(
                scenario=mode,
                parent_limit_seconds=observation["parent_limit_seconds"],
                requested_worker_wait_seconds=wait_limits,
                physical_calls=budget.physical_calls,
                retries=budget.retry_used,
                group_absent_before_pacing_receipt=True,
            )
        ),
    )


if __name__ == "__main__":
    local_worker()
