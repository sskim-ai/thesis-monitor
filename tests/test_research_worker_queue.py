from datetime import datetime, timedelta, timezone
import fcntl
import io
import subprocess
import sys
from types import SimpleNamespace

import pytest

from app.services.common_research_policy import COMMON_ENGINE
from app.services.dated_research_model import digest, encoded
from app.services import kiwoom_global_lane
from app.services.research_jobs import ResearchJobs
from app.services.unified_run_artifacts import durable_json
from app.services.vnext_public_capture import target_session
from scripts import common_research_execution as common_research
from scripts import research_execution_request as approval
from scripts import research_job_worker as worker
from scripts import on_demand_research_execution as research_execution


@pytest.fixture
def queue_clock(monkeypatch):
    now = datetime.now(timezone.utc)
    clock = SimpleNamespace(value=now, cutoff=now + timedelta(minutes=12))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.value.astimezone(tz)

    monkeypatch.setattr(worker, "datetime", Clock)
    monkeypatch.setattr(research_execution, "datetime", Clock)
    return clock


@pytest.fixture
def request_fixture(tmp_path, queue_clock, monkeypatch):
    catalog = tmp_path / "catalog.json"
    durable_json(catalog, {"research": {}})
    pin = {"path": str(tmp_path / "inert-fixture"), "sha256": "0" * 64}
    profile = dict(root=str(tmp_path), python=pin, entry=pin, engine_policy=pin, commit="0" * 40, tree="1" * 40,
                   markets={"us": {"maximum_provider_physical_http": {"kiwoom": 3}, "maximum_model_attempts": 10,
                                   "identity_discovery": True}})
    jobs = ResearchJobs(tmp_path / "jobs", base_catalog={"path": str(catalog), "sha256": digest(catalog.read_bytes())},
                        policy={"common_research": profile})
    now, cutoff = queue_clock.value, queue_clock.cutoff
    session, _ = target_session("us", cutoff)
    selection = dict(request_id="request-1", ticker="ABC", market="US", exchange="NYSE",
                     analysis_as_of=cutoff.isoformat(), stock_receipt_reference=None,
                     request_fresh=False, reuse_existing=True)
    request = dict(ticker="ABC", market="us", exchange="NYSE", analysis_as_of=cutoff.isoformat(),
                   run_id="MODEL_QUEUE", request_id=selection["request_id"], engine_version=COMMON_ENGINE,
                   common_research=profile, execution_window=dict(starts_at=(now-timedelta(minutes=2)).isoformat(),
                   ends_at=(cutoff+timedelta(minutes=10)).isoformat(), completed_session=str(session)))
    plan = research_execution.compile_plan(request, output=jobs.runs)
    scope = digest(encoded(plan))
    record = dict(selection=selection, execution=request, policy_sha256=digest(encoded(jobs.policy)), public={
        **selection, "status": "APPROVAL_REQUIRED", "research_reference": "MODEL_QUEUE",
        "approval_plan": {"plan_sha256": scope}, "NO_SEND": True})
    durable_json(jobs.requests / (selection["request_id"] + ".json"), record)
    lock = tmp_path / "shared.lock"
    lock.touch(mode=0o600)

    def configured_lane():
        assert approval.research_shared_lease_fds()
        return SimpleNamespace(_state=lambda: {"sequence": 37})

    monkeypatch.setattr(kiwoom_global_lane, "configured_lane", configured_lane)
    return jobs, record, scope, worker.SharedResearchLease(lock)


def _grant(monkeypatch, scope):
    class Terminal(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr(approval.sys, "stdin", Terminal())
    monkeypatch.setattr(approval.sys, "stdout", Terminal())
    monkeypatch.setattr("builtins.input", lambda _: f"APPROVE {scope} {approval.MODEL_COST_CONFIRMATION}")


def _forbidden(*args, **kwargs):
    pytest.fail("unapproved external dispatch or publication")


def test_identity_discovery_can_start_only_in_final_precutoff_interval(request_fixture, queue_clock, monkeypatch):
    jobs, record, scope, lease = request_fixture
    _grant(monkeypatch, scope)
    worker.approve_for_queue(jobs, record["selection"]["request_id"])
    dc = queue_clock.cutoff
    queue_clock.value = dc - timedelta(seconds=31)
    assert worker.drain_queue_once(jobs, shared_lease=lease, executor=_forbidden, publisher=_forbidden) is None
    queue_clock.value = dc - timedelta(seconds=25)

    def identity_only(request, *, output, approved_plan_sha, **kwargs):
        assert approval.research_dispatch_is_bound(approved_plan_sha, output)
        assert request["analysis_as_of"] == dc.isoformat()
        return {"status": "PARTIAL", "missing": ["EXACT_RESEARCH_OFFICIAL_IDENTITY_MISSING"]}

    result = worker.drain_queue_once(jobs, shared_lease=lease, executor=identity_only, publisher=_forbidden)
    assert result["missing"] == ["PARTIAL", "EXACT_RESEARCH_OFFICIAL_IDENTITY_MISSING"]


def test_bad_common_release_rejects_before_uncertain_execution_state(request_fixture, queue_clock, monkeypatch):
    jobs, record, scope, lease = request_fixture
    _grant(monkeypatch, scope)
    worker.approve_for_queue(jobs, record["selection"]["request_id"])
    queue_clock.value = queue_clock.cutoff

    def drift(_):
        raise ValueError("common_research_release_changed")

    monkeypatch.setattr(common_research, "_verify_release", drift)
    result = worker.drain_queue_once(jobs, shared_lease=lease, publisher=_forbidden)
    assert result["missing"] == ["RESEARCH_DISPATCH_REJECTED"]
    assert not (jobs.root / worker.DISPATCH_RECEIPT).exists()
    assert not list(jobs.runs.iterdir())


def _second_request(jobs, record):
    selection = dict(record["selection"], request_id="request-2")
    execution = dict(record["execution"], request_id=selection["request_id"], run_id="MODEL_NEXT")
    scope = digest(encoded(research_execution.compile_plan(execution, output=jobs.runs)))
    public = dict(record["public"], request_id="request-2", research_reference="MODEL_NEXT",
                  approval_plan={"plan_sha256": scope})
    new = dict(record, selection=selection, execution=execution, public=public)
    durable_json(jobs.requests / "request-2.json", new)
    return new, scope


def test_public_execute_and_unapproved_local_queue_do_not_dispatch(request_fixture, monkeypatch):
    jobs, record, _, lease = request_fixture
    monkeypatch.setattr(approval.sys, "stdin", io.StringIO())
    selection = record["selection"]
    assert jobs.request(dict(selection, intent="EXECUTE_APPROVED"))["status"] == "APPROVAL_REQUIRED"
    with pytest.raises(ValueError, match="host_operator_terminal_required"):
        worker.approve_for_queue(jobs, selection["request_id"])
    assert worker.drain_queue_once(jobs, shared_lease=lease, executor=_forbidden, publisher=_forbidden) is None


def test_single_queue_worker_waits_for_existing_lease_and_checks_approval(request_fixture, queue_clock, monkeypatch):
    jobs, record, scope, lease = request_fixture
    _grant(monkeypatch, scope)
    first = worker.approve_for_queue(jobs, record["selection"]["request_id"])
    assert first["status"] == "QUEUED" and jobs.read_state(record)["queue_approval"]["contract"] == worker.QUEUE_APPROVAL
    assert "queue_approval" not in jobs.status(record["selection"])
    assert worker.approve_for_queue(jobs, record["selection"]["request_id"])["status"] == "QUEUED"
    assert worker.drain_queue_once(jobs, shared_lease=lease, executor=_forbidden, publisher=_forbidden) is None
    queue_clock.value = queue_clock.cutoff
    seen = []

    def run(request, **authority):
        assert jobs.read_state(record)["status"] == "RUNNING"
        assert (jobs.root / worker.DISPATCH_RECEIPT).is_file()
        assert approval.research_dispatch_is_bound(scope, jobs.runs)
        assert not approval.research_dispatch_is_bound("0" * 64, jobs.runs)
        assert authority == dict(output=jobs.runs, approved_plan_sha=scope,
                                 accept_internal_cost=True, lane_start_sequence=37)
        assert request == record["execution"]
        assert worker.drain_queue_once(jobs, shared_lease=lease, executor=_forbidden) is None
        seen.append("dispatch")
        return {"status": "ACCEPTED_RESEARCH"}

    def publish(owner, candidate, approved):
        assert (owner, candidate, approved) == (jobs, record, scope)
        seen.append("publish")

    with lease.path.open("rb") as existing:
        fcntl.flock(existing, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert worker.drain_queue_once(jobs, shared_lease=lease, executor=_forbidden) is None
    assert jobs.read_state(record)["status"] == "QUEUED"
    result = worker.drain_queue_once(jobs, shared_lease=lease, executor=run, publisher=publish)
    assert result["status"] == "READY" and result["NO_SEND"] is True
    assert seen == ["dispatch", "publish"]
    assert not (jobs.root / worker.DISPATCH_RECEIPT).exists()
    assert not approval.research_dispatch_is_bound(scope, jobs.runs)
    assert worker.drain_queue_once(jobs, shared_lease=lease, executor=_forbidden) is None


def test_native_child_retains_existing_shared_lock_after_parent_scope_ends(request_fixture):
    _, _, _, lease = request_fixture
    assert approval.research_shared_lease_fds() == ()
    with lease.acquire() as acquired:
        assert acquired
        inherited = approval.research_shared_lease_fds()
        assert len(inherited) == 1
        process = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.buffer.read(1)"],
                                   stdin=subprocess.PIPE, start_new_session=True, pass_fds=inherited)
    try:
        assert approval.research_shared_lease_fds() == ()
        with lease.acquire() as acquired:
            assert not acquired
    finally:
        process.communicate(b"x", timeout=5)
    with lease.acquire() as acquired:
        assert acquired


@pytest.mark.parametrize("committed", [False, True])
def test_interrupted_dispatch_is_publication_only(request_fixture, queue_clock, monkeypatch, committed):
    jobs, record, scope, lease = request_fixture
    _grant(monkeypatch, scope)
    worker.approve_for_queue(jobs, record["selection"]["request_id"])
    next_record, next_scope = _second_request(jobs, record)
    if not committed:
        _grant(monkeypatch, next_scope)
        worker.approve_for_queue(jobs, next_record["selection"]["request_id"])
    queue_clock.value = queue_clock.cutoff
    receipt = dict(plan_sha256=scope, ticker="ABC", status="ACCEPTED_RESEARCH", NO_SEND=True)
    recovered = []

    def recover(request, *, plan, root):
        assert approval.research_shared_lease_fds() and request == record["execution"]
        assert digest(encoded(plan)) == scope and root == jobs.runs / request["run_id"]
        recovered.append(root)
        return receipt if committed else None

    monkeypatch.setattr(common_research, "recover_completed_common_research", recover)

    class Crashed(BaseException):
        pass

    def crash(request, **kwargs):
        # Even a prior MCP wrapper result requires the sealed common terminal on recovery.
        durable_json(jobs.runs / request["run_id"] / "RESULT.json", receipt)
        raise Crashed

    with pytest.raises(Crashed):
        worker.drain_queue_once(jobs, shared_lease=lease, executor=crash, publisher=_forbidden)
    assert jobs.read_state(record)["status"] == "RUNNING"
    assert (jobs.root / worker.DISPATCH_RECEIPT).is_file()

    def publish(owner, candidate, approved):
        assert committed and owner is jobs and candidate == record and approved == scope

    result = worker.drain_queue_once(jobs, shared_lease=lease, executor=_forbidden, publisher=publish)
    assert recovered == [jobs.runs / record["execution"]["run_id"]]
    if committed:
        assert result["status"] == "READY"
        assert not (jobs.root / worker.DISPATCH_RECEIPT).exists()
        assert worker.drain_queue_once(jobs, shared_lease=lease, executor=_forbidden) is None
    else:
        assert result["status"] == "FAILED" and result["missing"] == ["EXECUTION_OUTCOME_UNVERIFIED"]
        assert (jobs.root / worker.DISPATCH_RECEIPT).is_file()
        assert worker.drain_queue_once(jobs, shared_lease=lease, executor=_forbidden)["missing"] == result["missing"]
        assert jobs.read_state(next_record)["status"] == "QUEUED"


def test_failed_publication_recovers_without_another_dispatch(request_fixture, queue_clock, monkeypatch):
    jobs, record, scope, lease = request_fixture
    _grant(monkeypatch, scope)
    worker.approve_for_queue(jobs, record["selection"]["request_id"])

    def disk_unavailable(*args):
        raise OSError("temporarily unwritable catalog")

    queue_clock.value = queue_clock.cutoff
    result = worker.drain_queue_once(jobs, shared_lease=lease,
                                    executor=lambda *a, **k: {"status": "ACCEPTED_RESEARCH"}, publisher=disk_unavailable)
    assert result["missing"] == ["CATALOG_PUBLICATION_FAILED"]
    assert worker.drain_queue_once(jobs, shared_lease=lease, executor=_forbidden, publisher=_forbidden) is None
    repaired = worker.run_one(jobs, record["selection"]["request_id"], publisher=lambda *a: None)
    assert repaired["status"] == "READY"


def test_lost_or_changed_scope_cannot_be_dispatched(request_fixture, monkeypatch):
    jobs, record, scope, lease = request_fixture
    jobs.state(record, "QUEUED", admitted_plan_sha256=scope)
    assert worker.drain_queue_once(jobs, shared_lease=lease, executor=_forbidden) is None

    jobs.state(record, "APPROVAL_REQUIRED")
    _grant(monkeypatch, scope)
    worker.approve_for_queue(jobs, record["selection"]["request_id"])
    request = dict(record["execution"], run_id="MODEL_CHANGED")
    durable_json(jobs.requests / "request-1.json", dict(record, execution=request))
    result = worker.drain_queue_once(jobs, shared_lease=lease, executor=_forbidden)
    assert result["status"] == "FAILED" and result["missing"] == ["QUEUED_RESEARCH_APPROVAL_CHANGED"]


@pytest.mark.parametrize("receipt", [False, True])
def test_corrupt_running_request_blocks_later_approval_and_dispatch(request_fixture, queue_clock, monkeypatch, receipt):
    jobs, record, scope, lease = request_fixture
    first_id = record["selection"]["request_id"]
    next_record, next_scope = _second_request(jobs, record)
    _grant(monkeypatch, next_scope)
    worker.approve_for_queue(jobs, next_record["selection"]["request_id"])
    jobs.state(record, "RUNNING", admitted_plan_sha256=scope)
    if receipt:
        durable_json(jobs.root / worker.DISPATCH_RECEIPT, worker._dispatch_receipt(record, scope))
    original_loader = jobs.request_record

    def read_request(request_id):
        if request_id == first_id:
            raise ValueError("research_context_binding_changed")
        return original_loader(request_id)

    monkeypatch.setattr(jobs, "request_record", read_request)
    queue_clock.value = queue_clock.cutoff
    assert worker.drain_queue_once(jobs, shared_lease=lease, executor=_forbidden, publisher=_forbidden) == {
        "status": "FAILED", "missing": [worker.RECONCILIATION_REQUIRED], "request_id": first_id, "NO_SEND": True,
    }
    assert jobs.read_state(next_record)["status"] == "QUEUED"
    jobs.state(next_record, "APPROVAL_REQUIRED")
    with pytest.raises(worker.ResearchReconciliationRequired, match="previous_research_execution_outcome_unverified"):
        worker.run_one(jobs, "request-2")


@pytest.mark.parametrize("broken", ["request", "state"])
def test_unstarted_bad_queue_record_does_not_block_next_job(request_fixture, queue_clock, monkeypatch, broken):
    jobs, record, scope, lease = request_fixture
    _grant(monkeypatch, scope)
    worker.approve_for_queue(jobs, "request-1")
    if broken == "request":
        (jobs.requests / "request-1.json").unlink()
    else:
        (jobs.states / "request-1.json").write_bytes(b"{")
    next_record, next_scope = _second_request(jobs, record)
    _grant(monkeypatch, next_scope)
    worker.approve_for_queue(jobs, "request-2")
    queue_clock.value = queue_clock.cutoff

    def run(request, **_):
        assert request == next_record["execution"]
        return {"status": "PARTIAL", "missing": ["OFFICIAL_IDENTITY_UNAVAILABLE", "hidden raw text"]}

    result = worker.drain_queue_once(jobs, shared_lease=lease, executor=run, publisher=_forbidden)
    assert result["status"] == "FAILED" and result["missing"] == ["PARTIAL", "OFFICIAL_IDENTITY_UNAVAILABLE"]
    assert not (jobs.root / worker.DISPATCH_RECEIPT).exists()


def test_manual_entry_only_queues_and_low_level_dispatch_requires_lease(request_fixture, monkeypatch):
    jobs, record, scope, lease = request_fixture
    _grant(monkeypatch, scope)
    assert worker.run_one(jobs, "request-1", publisher=_forbidden)["status"] == "QUEUED"
    request = record["execution"]
    plan = research_execution.compile_plan(request, output=jobs.runs)
    with pytest.raises(ValueError, match="existing_shared_schedule_lease_required"):
        approval.dispatch_approved_plan(request, output=jobs.runs, plan=plan, approval=scope,
                                        on_dispatch=_forbidden, executor=_forbidden)
    with pytest.raises(ValueError, match="local_research_worker_queue_required"):
        approval.approved_run(request, output=jobs.runs)
    assert worker.drain_queue_once(jobs, shared_lease=lease, executor=_forbidden, publisher=_forbidden) is None


def test_queue_stops_after_frozen_execution_window(request_fixture, queue_clock, monkeypatch):
    jobs, record, scope, lease = request_fixture
    _grant(monkeypatch, scope)
    worker.approve_for_queue(jobs, "request-1")
    queue_clock.value = datetime.fromisoformat(record["execution"]["execution_window"]["ends_at"])
    result = worker.drain_queue_once(jobs, shared_lease=lease, executor=_forbidden, publisher=_forbidden)
    assert result["status"] == "FAILED" and result["missing"] == ["EXECUTION_WINDOW_EXPIRED"]


def test_unreadable_state_cannot_hide_admitted_dispatch(request_fixture, queue_clock, monkeypatch):
    jobs, record, scope, lease = request_fixture
    next_record, next_scope = _second_request(jobs, record)
    _grant(monkeypatch, next_scope)
    worker.approve_for_queue(jobs, "request-2")
    jobs.state(record, "RUNNING", admitted_plan_sha256=scope)
    durable_json(jobs.root / worker.DISPATCH_RECEIPT, worker._dispatch_receipt(record, scope))
    (jobs.states / "request-1.json").write_bytes(b"{")
    queue_clock.value = queue_clock.cutoff
    result = worker.drain_queue_once(jobs, shared_lease=lease, executor=_forbidden, publisher=_forbidden)
    assert result["missing"] == [worker.RECONCILIATION_REQUIRED] and result["request_id"] == "request-1"
    assert jobs.read_state(next_record)["status"] == "QUEUED"


def test_worker_cannot_admit_source_without_existing_kiwoom_lane(request_fixture, queue_clock, monkeypatch):
    jobs, record, scope, lease = request_fixture
    _grant(monkeypatch, scope)
    worker.approve_for_queue(jobs, "request-1")
    monkeypatch.setattr(kiwoom_global_lane, "configured_lane", lambda: None)
    queue_clock.value = queue_clock.cutoff
    result = worker.drain_queue_once(jobs, shared_lease=lease, executor=_forbidden, publisher=_forbidden)
    assert result["missing"] == ["EXISTING_SHARED_KIWOOM_LANE_REQUIRED"]
    assert not (jobs.root / worker.DISPATCH_RECEIPT).exists()


def test_old_unstarted_plan_cannot_dispatch_blind_adj(request_fixture, monkeypatch):
    jobs, record, _, lease = request_fixture
    request = dict(record["execution"])
    del request["engine_version"]
    del request["common_research"]
    plan = research_execution.compile_plan(request, output=jobs.runs)
    scope = digest(encoded(plan))
    record["execution"] = request
    record["public"]["approval_plan"]["plan_sha256"] = scope
    durable_json(jobs.requests / "request-1.json", record)
    _grant(monkeypatch, scope)
    with pytest.raises(ValueError, match="canonical_research_plan_required"):
        worker.approve_for_queue(jobs, "request-1")
    assert worker.drain_queue_once(jobs, shared_lease=lease, executor=_forbidden, publisher=_forbidden) is None
