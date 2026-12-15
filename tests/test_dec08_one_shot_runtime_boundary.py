"""Narrow deadline tests; no financial requests or signed-in model executable.

The observer uses the real saved MCP calendar module in an isolated policy.
Only its Git checkout metadata is a test seam; Python invocation, policy pins,
and the local test process observation are exercised as implemented.
"""
import asyncio
from datetime import datetime
from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from zoneinfo import ZoneInfo

import pytest

from app.services import one_shot_window as window


KST = ZoneInfo("Asia/Seoul")
ROOT = Path(__file__).resolve().parents[1]


def at(hour, minute=0, second=0):
    return datetime(2026, 12, 8, hour, minute, second, tzinfo=KST)


def mcp_module_path():
    candidates = [
        Path(os.environ["TM_TEST_MCP_SOURCE"]) if "TM_TEST_MCP_SOURCE" in os.environ else ROOT,
        ROOT.parent / "integrated" / "mcp-after",
    ]
    for source in candidates:
        path = source / "app/services/research_schedule_priority.py"
        if path.is_file():
            return path
    raise AssertionError("Set TM_TEST_MCP_SOURCE to the staged MCP checkout")


@pytest.fixture
def priority():
    path = mcp_module_path()
    spec = importlib.util.spec_from_file_location("tm_boundary_calendar_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def observer(tmp_path, monkeypatch, priority):
    source = tmp_path / "isolated-mcp"
    module = source / "app/services/research_schedule_priority.py"
    module.parent.mkdir(parents=True)
    module.write_bytes(mcp_module_path().read_bytes())
    policy_path = tmp_path / "policy.json"
    observation_path = tmp_path / "consumer.json"
    lease = tmp_path / "shared.lease"
    lease.touch(mode=0o600)
    original_check_output = subprocess.check_output
    command_hash = sha256(original_check_output(
        ["/bin/ps", "-p", str(os.getpid()), "-o", "command="])).hexdigest()

    def checked_output(args, **kwargs):
        if args[:3] == ["/usr/bin/git", "-C", str(source)]:
            if args[3:] == ["rev-parse", "HEAD"]:
                return "f" * 40 + "\n"
            assert args[3:] == ["status", "--porcelain", "--", "app"]
            return ""
        return original_check_output(args, **kwargs)

    monkeypatch.setattr(subprocess, "check_output", checked_output)

    def observe(requested, *, extra_windows=()):
        policy = dict(protected_calendar=[priority.US_LISTING_MASTER_RESERVATION,
                                          priority.US_PROVIDER_MASTER_RESERVATION],
                      protected_windows=[dict(starts_at=at(22, 25).isoformat(),
                                              ends_at=at(22, 35).isoformat()), *extra_windows])
        policy_path.write_text(json.dumps(policy))
        policy_path.chmod(0o600)
        policy_hash = sha256(policy_path.read_bytes()).hexdigest()
        observation_path.write_text(json.dumps(dict(
            contract="tm-consumer-runtime-observation-v1", pid=os.getpid(),
            shared_lease_path=str(lease), policy_path=str(policy_path),
            policy_sha256=policy_hash, command_sha256=command_hash)))
        observation_path.chmod(0o600)
        config = dict(source=str(source), commit="f" * 40, python=sys.executable,
                      policy=str(policy_path), policy_sha256=policy_hash,
                      module_sha256=sha256(module.read_bytes()).hexdigest(),
                      consumer_observation=str(observation_path),
                      consumer_observation_sha256=sha256(observation_path.read_bytes()).hexdigest())
        return window.observe_boundary(config, at(18, 30), requested, shared_lease=lease)

    return observe


@pytest.mark.parametrize("requested, expected_boundary, expected_deadline", [
    (at(19, 30), at(19, 30, 30), at(19, 30)),
    (at(20), at(20, 0, 30), at(20)),
    (at(22, 25), at(22, 25), at(22, 24, 30)),
    (at(22, 24, 50), at(22, 25), at(22, 24, 30)),
])
def test_observed_calendar_keeps_operator_deadline_and_protection(
        observer, requested, expected_boundary, expected_deadline):
    observed = observer(requested)
    assert datetime.fromisoformat(observed["boundary"]) == expected_boundary
    assert datetime.fromisoformat(observed["ends_at"]) == requested
    actual = window.effective_window(scheduled=at(18, 30), requested=requested,
        observed=observed, now=at(18, 30), market="us", model_seconds=300)
    assert actual == expected_deadline
    assert actual <= requested


def test_busy_or_unresolved_calendar_cannot_admit(observer):
    observed = observer(at(20), extra_windows=[dict(
        starts_at=at(17).isoformat(), ends_at=at(20).isoformat())])
    assert datetime.fromisoformat(observed["boundary"]) == at(18, 30)
    with pytest.raises(ValueError, match="initial_safe_window_unavailable"):
        window.effective_window(scheduled=at(18, 30), requested=at(20),
            observed=observed, now=at(18, 30), market="us", model_seconds=300)


def test_boundary_outside_cleanup_observation_is_rejected():
    observed = dict(starts_at=at(18, 30).isoformat(), ends_at=at(19, 30).isoformat(),
                    boundary=at(19, 30, 31).isoformat())
    with pytest.raises(ValueError, match="boundary_observation_mismatch"):
        window.effective_window(scheduled=at(18, 30), requested=at(19, 30),
            observed=observed, now=at(18, 30), market="us", model_seconds=300)


def test_source_cancel_keeps_real_lock_until_thread_join(tmp_path):
    from app.jobs.unified_market_snapshot import _local_lock
    from app.services.production_source_backend import _source_sync

    lease = tmp_path / "isolated-source.lease"
    lease.touch(mode=0o600)

    async def scenario():
        started, finish = threading.Event(), threading.Event()

        def worker():
            started.set()
            assert finish.wait(5)

        async def owner():
            with _local_lock(lease, existing=True):
                await _source_sync(worker)

        task = asyncio.create_task(owner())
        try:
            for _ in range(200):
                if started.is_set():
                    break
                await asyncio.sleep(0.005)
            assert started.is_set()
            task.cancel()
            await asyncio.sleep(0.02)
            assert not task.done()
            with pytest.raises(BlockingIOError):
                with _local_lock(lease, existing=True):
                    pytest.fail("Source lock released before thread join")
        finally:
            finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        with _local_lock(lease, existing=True):
            pass

    asyncio.run(scenario())

def test_shortened_worker_keeps_inherited_lease_after_parent_scope(tmp_path):
    from app.jobs.unified_market_snapshot import _local_lock
    from app.services.exact_research_lease import inherited_schedule_lease, exact_research_spawn_options

    lease = tmp_path / "isolated-model.lease"
    lease.touch(mode=0o600)
    worker_code = """
import os, sys
from app.services.exact_research_lease import LEASE_ENV, native_model_lease_options
fd = int(os.environ[LEASE_ENV])
assert native_model_lease_options() == {'pass_fds': (fd,)}
assert os.fstat(fd).st_ino == int(sys.argv[1])
print('ready', flush=True)
sys.stdin.buffer.read(1)
"""

    async def scenario():
        process = None
        try:
            with _local_lock(lease, existing=True) as fd:
                with inherited_schedule_lease(fd, lease):
                    env = dict(os.environ, PYTHONPATH=str(ROOT))
                    options = exact_research_spawn_options(env)
                    assert options == dict(pass_fds=(fd,))
                    process = await asyncio.create_subprocess_exec(
                        sys.executable, "-B", "-c", worker_code, str(lease.stat().st_ino),
                        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE, env=env, **options)
                    assert await asyncio.wait_for(process.stdout.readline(), 5) == b"ready\n"
            assert process.returncode is None
            with pytest.raises(BlockingIOError):
                with _local_lock(lease, existing=True):
                    pytest.fail("Live model worker lost the original shared lease")
            process.stdin.write(b"x")
            await process.stdin.drain()
            await asyncio.wait_for(process.wait(), 5)
            assert process.returncode == 0
            with _local_lock(lease, existing=True):
                pass
        finally:
            if process is not None and process.returncode is None:
                process.kill()
                await process.wait()

    asyncio.run(scenario())

@pytest.mark.parametrize("retry_started", [False, True])
def test_v2_short_window_rejects_initial_or_retry_before_dispatch(tmp_path, monkeypatch, retry_started):
    from dataclasses import asdict
    import socket

    from app.services import production_model_transport as wire
    from app.services import research_no_send_run as research
    from app.services.model_execution_plan import FrozenCohort
    from app.services.vnext_execution_profile import SOL_HIGH_V2
    from tests import test_model_retry_v2 as fixtures

    def no_network(*args, **kwargs):
        pytest.fail("The deadline fixture must not access the network")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket.socket, "connect_ex", no_network)
    plan, budget, runtime = fixtures.admitted(tmp_path, ("AAA",))
    fixtures.accept_before(plan, budget, "B2")
    binding = fixtures.v2_binding(tmp_path, monkeypatch)
    monkeypatch.setattr(FrozenCohort, "verify_source_owner", lambda *_args: None)
    slot = plan.slots[-1]
    row = fixtures.fixture.payload_for(plan, slot)
    scope = budget.bind_stage("B2", row)
    if retry_started:
        attempt = fixtures.old.attempt(100)
        budget.consume(None, "B2", row["payload_sha256"], slot_scope=scope, attempt=attempt)
        assert budget.confirmed_timeout(slot.slot_id, fixtures.proof(attempt))

    async def forbidden_worker(*args, **kwargs):
        pytest.fail("Insufficient remaining time must fail before worker dispatch")

    model = wire.OfficialProductionModelTransport(
        binding=json.loads(json.dumps(asdict(binding), default=str)),
        runtime_root=runtime, spacing_root=tmp_path / "shared-pacing",
        execution_profile=SOL_HIGH_V2, call_budget=budget, worker_factory=forbidden_worker)
    model.bind_cycle(market="us", run_id=plan.cohort.run_id)
    if retry_started:
        model.counts[("B2", slot.slot_id)] = 1
        model.total = 1
        model.spacing_root.mkdir()
        (model.spacing_root / "model-call-spacing-v2.json").write_text(json.dumps(dict(
            contract="model-call-spacing-v2", cleanup_monotonic=wire.monotonic(),
            cleanup_at=datetime.now(KST).isoformat())))

    before = (model.total, budget.physical_calls, budget.run_ledger.state()["model_total"])

    async def scenario():
        loop = asyncio.get_running_loop()
        bound = research._split_stage_deadline(research.stage_deadline(plan, "B2"), 600)
        # Below the existing 300 + 30 + 1200 + 15 reservation; no simulated
        # authorization is lengthened and no timeout cap is changed.
        timer = research._StageTimer(bound, loop, loop.time() + 1544, 2)
        token = research._stage_timer.set(timer)
        try:
            async with timer.timeout:
                with pytest.raises(wire.ModelDeadlineBeforeDispatch):
                    await model.request(row["payload"], model=SOL_HIGH_V2.model,
                        effort=SOL_HIGH_V2.effort, timeout=300, stage="B2",
                        slot_scope=scope, deferred_retry=retry_started)
        finally:
            research._stage_timer.reset(token)

    asyncio.run(scenario())
    assert (model.total, budget.physical_calls, budget.run_ledger.state()["model_total"]) == before
    assert model._spacing_lock is None
    assert not list(runtime.glob("*/production-authorization.json"))

def test_model_stage_timer_uses_shortened_campaign_for_each_attempt():
    from app.services.research_no_send_run import _StageTimer

    async def scenario():
        loop = asyncio.get_running_loop()
        end = loop.time() + 0.08
        timer = _StageTimer(dict(stage="B2", local_seconds=None,
            per_call_seconds=300, overhead_seconds=30, planned_calls=1), loop, end, retry_cap=2)
        with pytest.raises(TimeoutError):
            async with timer.timeout:
                for _ in range(3):
                    timer.switch("worker")
                    assert timer.timeout.when() == end
                    timer.switch("local")
                    assert timer.timeout.when() == end
                await asyncio.sleep(0.2)
        with pytest.raises(TimeoutError, match="campaign_deadline"):
            timer.switch("worker")

    asyncio.run(scenario())

