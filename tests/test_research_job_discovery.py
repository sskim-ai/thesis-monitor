"""Offline security-scoped discovery and one intake across different Request IDs."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import multiprocessing
import os
from threading import Barrier

import pytest

from app.services.dated_research_model import digest, encoded
from app.services.research_jobs import ResearchJobs
from app.services.unified_run_artifacts import durable_json
from test_common_research_bridge import job_factory  # noqa: F401


SUBJECT = dict(ticker="ZZXQ", market="US", exchange="NASDAQ")


@pytest.fixture
def jobs(job_factory):
    instance = job_factory()
    instance.policy["common_research"]["markets"]["us"] = {
        "providers": ["kiwoom", "sec_edgar"], "identity_discovery": True}
    return instance


def _request(jobs, request_id, **changes):
    return jobs.request(dict(SUBJECT, request_id=request_id, intent="EXECUTE_RESEARCH", **changes),
                        authenticated_ingress=True)


def _originals(jobs):
    return {str(path.relative_to(jobs.root)): path.read_bytes()
            for directory in (jobs.requests, jobs.states, jobs.runs, jobs.publications)
            for path in directory.rglob("*") if path.is_file()}


def test_query_and_standing_plan_are_read_only_and_stock_is_optional(jobs):
    before = _originals(jobs)
    empty = jobs.list_for_subject(SUBJECT)
    assert empty["status"] == "NO_ACTIVE_RESEARCH" and empty["observation_complete"] is True
    assert empty["active_count"] == empty["unresolved_count"] == 0
    assert empty["NO_SEND"] is True and empty["model_executed"] is False
    preview = jobs.request(dict(SUBJECT, request_id="preview", intent="PLAN"))
    assert preview["status"] == "PLANNED"
    assert _originals(jobs) == before and not list(jobs.root.glob("admission-*.lock"))
    queued = _request(jobs, "first")
    assert queued["status"] == "QUEUED"
    record = jobs.request_record("first")
    assert record["execution"] is None and record["selection"]["stock_receipt_reference"] is None
    queried = jobs.list_for_subject(dict(SUBJECT, ticker="zzxq", exchange="ND"))
    assert queried["status"] == "ACTIVE_RESEARCH_FOUND"
    assert queried["jobs"][0]["request_id"] == "first"
    assert queried["jobs"][0]["research_reference"] == queued["research_reference"]


def test_cross_id_different_context_and_cutoff_do_not_mutate_existing_request(jobs):
    first = _request(jobs, "first")
    before = _originals(jobs)
    context = json.dumps(dict(version="TM_RESEARCH_CONTEXT_V1", instrument=dict(
        **SUBJECT, currency="USD", share_basis="TRADED_SECURITY"),
        user_inputs=dict(average_cost=dict(status="KNOWN", value="10")), current_choices=[], future_scenarios=[]))
    duplicate = _request(jobs, "second", request_fresh=True, context_json=context,
                         analysis_as_of=(datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat())
    assert duplicate["status"] == "ACTIVE_RESEARCH_EXISTS"
    assert duplicate["request_id"] == "second" and duplicate["existing_request_id"] == "first"
    assert duplicate["existing_status"] == "QUEUED" and duplicate["new_request_created"] is False
    assert duplicate["research_reference"] == first["research_reference"]
    assert _originals(jobs) == before
    assert _request(jobs, "first") == first
    assert _request(jobs, "first", request_fresh=True)["status"] == "REQUEST_CONFLICT"
    assert jobs.request(dict(SUBJECT, request_id="preview", intent="PLAN"))["status"] == "ACTIVE_RESEARCH_EXISTS"
    assert _originals(jobs) == before


def test_threaded_different_request_ids_admit_one_without_financial_lock(jobs):
    barrier = Barrier(6)

    def submit(index):
        barrier.wait(timeout=10)
        return _request(jobs, "thread-" + str(index))

    with ThreadPoolExecutor(max_workers=6) as executor:
        results = list(executor.map(submit, range(6)))
    assert [result["status"] for result in results].count("QUEUED") == 1
    assert [result["status"] for result in results].count("ACTIVE_RESEARCH_EXISTS") == 5
    assert len(list(jobs.requests.glob("*.json"))) == 1
    assert not (jobs.root / "worker.lock").exists()
    assert not list(jobs.runs.iterdir())


def _process_submit(root, base_pin, policy, index, gate, results):
    try:
        child = ResearchJobs(root, base_catalog=base_pin, policy=policy)
        gate.wait(timeout=10)
        results.put(_request(child, "process-" + str(index)))
    except Exception as error:
        results.put(dict(error=type(error).__name__, detail=str(error)))


def test_processes_share_the_admission_boundary(jobs):
    ctx = multiprocessing.get_context("fork")
    gate, results = ctx.Event(), ctx.Queue()
    children = [ctx.Process(target=_process_submit, args=(str(jobs.root), jobs.base_pin,
                jobs.policy, index, gate, results)) for index in range(4)]
    for child in children:
        child.start()
    try:
        gate.set()
        observed = [results.get(timeout=15) for _ in children]
        assert [item.get("status") for item in observed].count("QUEUED") == 1
        assert [item.get("status") for item in observed].count("ACTIVE_RESEARCH_EXISTS") == 3
    finally:
        for child in children:
            child.join(timeout=10)
            if child.is_alive():
                child.terminate()
                child.join(timeout=5)
    assert all(child.exitcode == 0 for child in children)
    assert len(list(jobs.requests.glob("*.json"))) == 1


@pytest.mark.parametrize("reason", ["EXECUTION_OUTCOME_UNVERIFIED", "GENERATION_ALREADY_CLAIMED",
                                    "EXECUTION_RECONCILIATION_REQUIRED"])
def test_ambiguous_terminal_never_becomes_no_active(jobs, reason):
    _request(jobs, "uncertain")
    record = jobs.request_record("uncertain")
    jobs.state(record, "FAILED", missing=[reason])
    before = _originals(jobs)
    observed = jobs.list_for_subject(SUBJECT)
    assert observed["status"] == "RESEARCH_STATUS_UNAVAILABLE"
    assert observed["observation_complete"] is False and observed["unresolved_count"] == 1
    blocked = _request(jobs, "new")
    assert blocked["status"] == "RESEARCH_STATUS_UNAVAILABLE"
    assert blocked["existing_request_id"] == "uncertain"
    assert _originals(jobs) == before


def test_active_dispatch_blocks_even_a_terminal_state_until_worker_clears_it(jobs):
    _request(jobs, "dispatched")
    record = jobs.request_record("dispatched")
    record["execution"] = dict(run_id="MODEL_DISPATCHED")
    durable_json(jobs.requests / "dispatched.json", record)
    jobs.state(record, "FAILED", missing=["PARTIAL"], admitted_plan_sha256="a" * 64)
    durable_json(jobs.root / "ACTIVE_RESEARCH_DISPATCH.json", dict(
        request_id="dispatched", run_id="MODEL_DISPATCHED", admitted_plan_sha256="a" * 64))
    assert jobs.list_for_subject(SUBJECT)["status"] == "RESEARCH_STATUS_UNAVAILABLE"
    assert _request(jobs, "new")["status"] == "RESEARCH_STATUS_UNAVAILABLE"
    (jobs.root / "ACTIVE_RESEARCH_DISPATCH.json").unlink()
    assert jobs.list_for_subject(SUBJECT)["status"] == "NO_ACTIVE_RESEARCH"
    assert _request(jobs, "new")["status"] == "QUEUED"


@pytest.mark.parametrize("status", ["READY", "FAILED", "MISSING_SOURCE", "UNSUPPORTED"])
def test_settled_terminal_allows_explicit_fresh_request(jobs, status):
    _request(jobs, "old")
    record = jobs.request_record("old")
    jobs.state(record, status, missing=[])
    originals = _originals(jobs)
    assert jobs.list_for_subject(SUBJECT)["status"] == "NO_ACTIVE_RESEARCH"
    assert _request(jobs, "fresh", request_fresh=True)["status"] == "QUEUED"
    assert all(_originals(jobs)[key] == value for key, value in originals.items())


def test_corrupt_subject_state_blocks_that_subject_but_not_other_identifiable_security(jobs):
    _request(jobs, "damaged")
    state = jobs.states / "damaged.json"
    state.write_text("{")
    state.chmod(0o600)
    assert jobs.list_for_subject(SUBJECT)["status"] == "RESEARCH_STATUS_UNAVAILABLE"
    other = dict(SUBJECT, ticker="OTHER")
    assert jobs.list_for_subject(other)["status"] == "NO_ACTIVE_RESEARCH"
    assert jobs.request(dict(other, request_id="other", intent="EXECUTE_RESEARCH"),
                        authenticated_ingress=True)["status"] == "QUEUED"


def test_unscoped_corrupt_record_or_dispatch_is_reported_unknown_not_empty(jobs):
    path = jobs.requests / "unknown.json"
    path.write_text("{")
    path.chmod(0o600)
    assert jobs.list_for_subject(SUBJECT)["missing"] == ["UNSCOPED_RESEARCH_JOB:unknown"]
    assert _request(jobs, "new")["status"] == "RESEARCH_STATUS_UNAVAILABLE"
    path.unlink()
    path = jobs.root / "ACTIVE_RESEARCH_DISPATCH.json"
    path.write_text("{")
    path.chmod(0o600)
    observed = jobs.list_for_subject(SUBJECT)
    assert observed["status"] == "RESEARCH_STATUS_UNAVAILABLE"
    assert observed["missing"] == ["ACTIVE_RESEARCH_DISPATCH_UNREADABLE"]


def test_requestless_matching_state_is_not_claimed_absent(jobs):
    durable_json(jobs.states / "orphan.json", dict(SUBJECT, request_id="orphan", status="RUNNING",
                                                  research_reference="MODEL_ORPHAN"))
    observed = jobs.list_for_subject(SUBJECT)
    assert observed["status"] == "RESEARCH_STATUS_UNAVAILABLE"
    assert observed["jobs"][0]["request_id"] == "orphan"


def test_limit_does_not_hide_active_request_behind_terminal_history(jobs):
    for index in range(3):
        request_id = "old-" + str(index)
        _request(jobs, request_id)
        jobs.state(jobs.request_record(request_id), "FAILED", missing=["PARTIAL"])
    _request(jobs, "zz-active")
    result = jobs.list_for_subject(dict(SUBJECT, limit=1))
    assert result["total_count"] == 4 and result["active_count"] == 1 and result["truncated"]
    assert result["jobs"][0]["request_id"] == "zz-active"


def test_nonprivate_or_symlinked_admission_lock_cannot_bypass_serialization(jobs, tmp_path):
    lock = jobs.root / ("admission-" + digest(encoded(SUBJECT)) + ".lock")
    target = tmp_path / "target"
    target.touch(mode=0o600)
    lock.symlink_to(target)
    with pytest.raises(OSError):
        _request(jobs, "symlink")
    lock.unlink()
    lock.touch(mode=0o644)
    os.chmod(lock, 0o644)
    with pytest.raises(ValueError, match="admission_lock"):
        _request(jobs, "public-lock")
    assert not list(jobs.requests.iterdir())


def test_kr_generic_venue_uses_same_admission_scope_and_preserves_exact_followup(jobs):
    jobs.policy["common_research"]["markets"]["kr"] = {
        "providers": ["kiwoom", "opendart"], "identity_discovery": True}
    subject = dict(ticker="012345", market="KR", exchange="KRX")
    first = jobs.request(dict(subject, request_id="kr-first", intent="EXECUTE_RESEARCH"),
                         authenticated_ingress=True)
    assert first["status"] == "QUEUED"
    for venue in ("KOSPI", "KOSDAQ"):
        queried = jobs.list_for_subject(dict(subject, exchange=venue))
        assert queried["status"] == "ACTIVE_RESEARCH_FOUND"
        assert queried["jobs"][0]["exchange"] == "KRX"
        duplicate = jobs.request(dict(subject, exchange=venue, request_id="kr-" + venue,
                                      intent="EXECUTE_RESEARCH"), authenticated_ingress=True)
        assert duplicate["status"] == "ACTIVE_RESEARCH_EXISTS"
        assert duplicate["existing_exchange"] == "KRX"
        assert jobs.status(dict(subject, exchange=duplicate["existing_exchange"],
                                request_id=duplicate["existing_request_id"])) == first
    assert len(list(jobs.requests.glob("*.json"))) == 1
    assert len(list(jobs.root.glob("admission-*.lock"))) == 1


def test_distinct_us_venues_are_not_merged_without_identity_evidence(jobs):
    assert _request(jobs, "nasdaq")["status"] == "QUEUED"
    assert jobs.request(dict(SUBJECT, exchange="NYSE", request_id="nyse", intent="EXECUTE_RESEARCH"),
                        authenticated_ingress=True)["status"] == "QUEUED"


def test_existing_expired_unstarted_gate_does_not_block_forever_but_generation_witness_does(job_factory):
    jobs = job_factory()
    old = jobs.request(dict(SUBJECT, request_id="old-plan"))
    assert old["status"] == "APPROVAL_REQUIRED"
    record = jobs.request_record("old-plan")
    past = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    record["execution"]["analysis_as_of"] = past
    record["execution"]["execution_window"]["ends_at"] = past
    durable_json(jobs.requests / "old-plan.json", record)
    observed = jobs.list_for_subject(SUBJECT)
    assert observed["status"] == "NO_ACTIVE_RESEARCH"
    assert observed["jobs"][0]["status"] == "APPROVAL_REQUIRED"
    assert observed["jobs"][0]["missing"] == ["EXECUTION_WINDOW_EXPIRED_UNDISPATCHED"]
    root = jobs.runs / record["execution"]["run_id"]
    root.mkdir(mode=0o700)
    assert jobs.list_for_subject(SUBJECT)["status"] == "RESEARCH_STATUS_UNAVAILABLE"
    root.rmdir()
    assert _request(jobs, "fresh", request_fresh=True)["status"] == "APPROVAL_REQUIRED"


def test_public_projection_bounds_unscoped_errors_without_losing_unknown_count(jobs):
    for index in range(40):
        path = jobs.requests / ("unscoped-" + str(index) + ".json")
        durable_json(path, dict(selection=dict(ticker="", market="US", exchange="")))
    result = jobs.list_for_subject(SUBJECT)
    assert result["status"] == "RESEARCH_STATUS_UNAVAILABLE" and result["unresolved_count"] == 40
    assert len(result["missing"]) == 32
    assert result["missing"][-1] == "ADDITIONAL_RESEARCH_REASONS_9"
    blocked = _request(jobs, "fresh")
    assert blocked["status"] == "RESEARCH_STATUS_UNAVAILABLE"
    assert len(blocked["missing"]) <= 32 and max(map(len, blocked["missing"])) <= 100


def test_unbounded_stored_metadata_cannot_overflow_discovery_output(jobs):
    _request(jobs, "damaged-meta")
    record = jobs.request_record("damaged-meta")
    public = record["public"]
    public["research_reference"] = "MODEL_" + "A" * 50000
    record["initial_queue_state"]["research_reference"] = public["research_reference"]
    durable_json(jobs.requests / "damaged-meta.json", record)
    result = jobs.list_for_subject(SUBJECT)
    assert result["status"] == "RESEARCH_STATUS_UNAVAILABLE"
    assert "research_reference" not in result["jobs"][0]
    assert len(encoded(result)) < 4096


def test_expired_running_uses_existing_unverified_outcome_without_expiring_it(job_factory):
    jobs = job_factory()
    jobs.request(dict(SUBJECT, request_id="running"))
    record = jobs.request_record("running")
    record["execution"]["execution_window"]["ends_at"] = (
        datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    durable_json(jobs.requests / "running.json", record)
    jobs.state(record, "RUNNING", missing=[])
    before = _originals(jobs)
    observed = jobs.list_for_subject(SUBJECT)
    assert observed["status"] == "RESEARCH_STATUS_UNAVAILABLE"
    assert observed["jobs"][0]["status"] == "RUNNING"
    assert observed["jobs"][0]["missing"] == ["EXECUTION_OUTCOME_UNVERIFIED"]
    assert _request(jobs, "new")["status"] == "RESEARCH_STATUS_UNAVAILABLE"
    assert _originals(jobs) == before
