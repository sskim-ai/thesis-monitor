"""Close a legacy dispatch explicitly without certifying historical use."""

from datetime import datetime, timedelta, timezone
import json

import pytest

from app.services.dated_research_model import digest, encoded
from app.services.unified_run_artifacts import durable_json
from scripts import close_unverified_pre_model as close, research_job_worker as worker
from scripts.common_research_execution import common_transport
from scripts.on_demand_research_execution import compile_plan
from tests.test_common_research_bridge import job_factory as job_factory


@pytest.fixture
def incident(job_factory, tmp_path, monkeypatch):
    jobs = job_factory()
    jobs.policy["common_research"]["markets"]["us"] = dict(
        providers=["kiwoom", "sec_edgar"], identity_discovery=True,
        model_execution_policy="ALL_MODEL_STAGE_TWO_RETRY_V2",
        execution_profile="SOL_62_HIGH_EXECUTION_V1", analysis_topology="INTEGRATED_ANALYSIS_V1")
    jobs.policy["protected_calendar"] = [{"timezone":"Asia/Seoul","weekdays":[0],"hour":16,"minute":0}]
    request_id = "legacy-unverified-fixture"
    cutoff = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    queued = jobs.request(dict(ticker="ZZXQ", market="US", exchange="NYSE", request_id=request_id,
                              analysis_as_of=cutoff, intent="EXECUTE_RESEARCH"), authenticated_ingress=True)
    assert queued["status"] == "QUEUED"
    record = jobs.request_record(request_id)
    request = record["execution"]
    plan = compile_plan(request, output=jobs.runs)
    scope = digest(encoded(plan))
    assert plan["analysis_topology"] == "INTEGRATED_ANALYSIS_V1"
    wire = common_transport(request, plan, scope, 1)
    for key in ("analysis_topology", "execution_profile"):
        del wire["request_scope"][key]
    root = jobs.runs / request["run_id"]
    durable_json(root / "PLAN.json", plan, exclusive=True)
    durable_json(root / "COMMON_TRANSPORT.json", wire, exclusive=True)
    jobs.state(record, "FAILED", admitted_plan_sha256=scope, missing=[worker.UNVERIFIED_OUTCOME],
               queue_approval=dict(contract=worker.QUEUE_APPROVAL, request_sha256=plan["request_sha256"]))
    durable_json(jobs.root / worker.DISPATCH_RECEIPT, worker._dispatch_receipt(record, scope))
    lease_path = tmp_path / "shared.lease"
    lease_path.touch(mode=0o600)
    checks = []

    def observe(scope, ledger):
        assert ledger is None and scope["run_id"] == request["run_id"]
        checks.append(True)
        return dict(matched_processes=[], synthetic_fixture=True)

    monkeypatch.setattr(close, "observe_processes", observe)
    return jobs, record, root, scope, worker.SharedResearchLease(lease_path), checks


def preview(incident, **options):
    jobs, record, _, _, lease, _ = incident
    return close.close_pre_model(jobs, record["selection"]["request_id"], shared_lease=lease,
                                 unverified_outcome=True, **options)


def test_unverified_preview_preserves_raw_originals_and_does_not_relax_pre_intent(incident):
    jobs, record, root, _, lease, checks = incident
    with pytest.raises(ValueError, match="closure_original_transport_changed"):
        close.close_pre_model(jobs, record["selection"]["request_id"], shared_lease=lease, before_process_intent=True)
    roots = (root / "PLAN.json", root / "COMMON_TRANSPORT.json", jobs.root / worker.DISPATCH_RECEIPT,
             jobs.states / (record["selection"]["request_id"] + ".json"))
    before = [p.read_bytes() for p in roots]
    result = preview(incident)
    assert result["status"] == "ELIGIBLE_FOR_EXPLICIT_UNVERIFIED_OUTCOME_CLOSURE"
    assert result["ledger"] is None and result["historical_execution_outcome"] == "UNVERIFIED"
    assert result["historical_usage"] == "UNVERIFIED_NO_LEDGER" and checks == [True]
    assert [p.read_bytes() for p in roots] == before
    assert not (root / close.CLOSURE_FILE).exists()


def test_unverified_close_requires_exact_hash_and_same_account_ack(incident):
    jobs, record, root, _, _, checks = incident
    active = jobs.root / worker.DISPATCH_RECEIPT
    original_dispatch = json.loads(active.read_bytes())
    original_state = jobs.read_state(record)
    first = preview(incident)["input_sha256"]
    with pytest.raises(ValueError, match="same_account_idle_confirmation_required"):
        preview(incident, expected_input_sha256=first)
    with pytest.raises(ValueError, match="inspected_inputs_changed"):
        preview(incident, expected_input_sha256="0"*64, same_account_idle_confirmed=True)
    assert active.exists()
    outcome = preview(incident, expected_input_sha256=first, same_account_idle_confirmed=True)
    assert outcome["status"] == "FAILED" and outcome["missing"] == [close.UNVERIFIED_CODE]
    receipt = json.loads((root / close.CLOSURE_FILE).read_bytes())
    assert receipt["original_state"] == original_state and receipt["original_dispatch"] == original_dispatch
    assert receipt["ledger"] is None and receipt["historical_usage"] == "UNVERIFIED_NO_LEDGER"
    assert not receipt["accepted_research"] and not receipt["automatic_replay"]
    assert not active.exists() and not (root / "common").exists() and len(checks) >= 3
    assert preview(incident, expected_input_sha256=first, same_account_idle_confirmed=True) == outcome


@pytest.mark.parametrize("item", ["common", "COMMON_PROCESS_INTENT.json", "RESULT.json", "DISPATCH_FAILURE.json"])
def test_unverified_branch_refuses_new_execution_evidence(incident, item):
    jobs, record, root, _, _, _ = incident
    if item == "common":
        (root / item).mkdir()
    else:
        durable_json(root / item, {"fixture":True})
    with pytest.raises(ValueError, match="closure_unverified_artifact_set_changed"):
        preview(incident)
    assert (jobs.root / worker.DISPATCH_RECEIPT).exists()


def test_unverified_branch_refuses_scope_drift(incident):
    _, _, root, _, _, _ = incident
    p = root / "COMMON_TRANSPORT.json"
    raw = json.loads(p.read_bytes())
    raw["request_scope"]["max_model_attempts"] += 1
    durable_json(p, raw)
    with pytest.raises(ValueError, match="closure_unverified_transport_binding_changed"):
        preview(incident)


def test_unverified_receipt_crash_does_not_authorize_background_clear(incident, monkeypatch):
    jobs, record, root, scope, lease, _ = incident
    first = preview(incident)["input_sha256"]

    def crash(*args):
        raise OSError("fixture crash after writing the receipt and failed state")

    with monkeypatch.context() as m:
        m.setattr(worker, "_clear_dispatch", crash)
        with pytest.raises(OSError, match="fixture crash"):
            preview(incident, expected_input_sha256=first, same_account_idle_confirmed=True)
    state = jobs.read_state(record)
    assert (root / close.CLOSURE_FILE).exists()
    with worker._worker_lock(jobs), lease.acquire() as acquired:
        assert acquired
        assert close.recover_operator_closure(jobs, record, state, scope) == state
    assert (jobs.root / worker.DISPATCH_RECEIPT).exists()
    preview(incident, expected_input_sha256=first, same_account_idle_confirmed=True)
    assert not (jobs.root / worker.DISPATCH_RECEIPT).exists()


def test_unverified_preview_requires_worker_and_shared_lease_and_no_worker(incident, monkeypatch):
    jobs, _, _, _, lease, _ = incident
    with worker._worker_lock(jobs):
        with pytest.raises(worker.ResearchWorkerBusy):
            preview(incident)
    with lease.acquire() as acquired:
        assert acquired
        with pytest.raises(ValueError, match="shared_execution_still_active"):
            preview(incident)

    def busy(*args):
        raise ValueError("closure_associated_process_still_present")

    monkeypatch.setattr(close, "observe_processes", busy)
    with pytest.raises(ValueError, match="associated_process_still_present"):
        preview(incident)
