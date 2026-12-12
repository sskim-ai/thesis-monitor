from datetime import datetime, timedelta, timezone

import pytest

from app.services.common_research_policy import COMMON_ENGINE
from app.services.dated_research_model import digest, encoded
from app.services.research_jobs import ResearchJobs
from app.services.unified_run_artifacts import durable_json
from scripts.common_research_execution import common_transport, recover_completed_common_research
from scripts.on_demand_research_execution import compile_plan, execute


@pytest.fixture
def job_factory(tmp_path):
    config = dict(root=str(tmp_path / "common-code"), commit="a" * 40, tree="b" * 40,
                  python=dict(path=str(tmp_path / "venv/bin/python"), sha256="1" * 64),
                  entry=dict(path=str(tmp_path / "common-code/app/jobs/exact_research.py"), sha256="2" * 64),
                  engine_policy=dict(path=str(tmp_path / "common-policy.json"), sha256="3" * 64),
                  markets={market: dict(maximum_provider_physical_http={provider: 12, "ohlcv_analyst": 4},
                                        maximum_model_attempts=10, identity_discovery=False)
                           for market, provider in (("kr", "opendart"), ("us", "sec_edgar"))})
    catalog = tmp_path / "catalog.json"
    durable_json(catalog, {"research": {}})

    def factory(*, configured=True):
        return ResearchJobs(tmp_path / "jobs", base_catalog=dict(path=str(catalog), sha256=digest(catalog.read_bytes())),
                            policy={"common_research": config} if configured else {})

    return factory


@pytest.mark.parametrize("ticker,market,exchange", [("012345", "KR", "KOSDAQ"), ("ZZXQ", "US", "NYSE")])
def test_common_plan_exact_scope_without_client_authority(job_factory, ticker, market, exchange):
    jobs = job_factory()
    subject = dict(ticker=ticker, market=market, exchange=exchange, request_id="standalone")
    planned = jobs.request(subject)
    switched = jobs.request({**subject, "intent": "EXECUTE_APPROVED", "analysis_as_of": planned["analysis_as_of"]})
    assert planned == switched and planned["status"] == "APPROVAL_REQUIRED"
    request = jobs.request_record(subject["request_id"])["execution"]
    plan = compile_plan(request, output=jobs.runs)
    plan_sha = digest(encoded(plan))
    assert plan_sha == planned["approval_plan"]["plan_sha256"]
    assert plan["engine_version"] == COMMON_ENGINE and plan["model_stages"] == ["MARKET", "CORE", "A", "B", "B2"]
    timing=plan['execution_window_budget']
    assert timing==planned['approval_plan']['execution_window_budget']
    assert timing['first_model_attempts']==5 and timing['maximum_model_attempts']==10
    assert timing['minimum_model_start_seconds']==630
    assert timing['maximum_bound_excluding_source_seconds']==7500
    assert timing['automatic_window_extension'] is False and timing['completion_guaranteed'] is False
    assert plan['model_profile']['maximum_prompt_bytes']==640*1024
    assert plan["completed_session"] == common_transport(request, plan, plan_sha, 1)["request_scope"]["execution_window"]["completed_session"]
    assert execute(request, output=jobs.runs)["status"] == "APPROVAL_REQUIRED"
    with pytest.raises(ValueError, match="canonical_research_requires_shared_worker_dispatch"):
        execute(request, output=jobs.runs, approved_plan_sha=plan_sha, accept_internal_cost=True, lane_start_sequence=1)
    assert list(jobs.runs.iterdir()) == []


def test_no_common_policy_has_no_new_legacy_plan(job_factory):
    jobs = job_factory(configured=False)
    subject = dict(ticker="ZZXQ", market="US", exchange="NYSE", request_id="no-policy")
    assert jobs.request(subject)["missing"] == ["COMMON_RESEARCH_SOURCE_POLICY"]
    assert jobs.request_record(subject["request_id"])["execution"] is None


def test_standing_ingress_freezes_existing_queue_record_without_market_caps(job_factory):
    from app.services.common_research_policy import STANDING_RESEARCH
    from scripts.research_job_worker import _queued_jobs

    jobs = job_factory()
    jobs.policy["common_research"]["markets"]["us"] = {
        "providers": ["kiwoom", "sec_edgar"], "identity_discovery": True}
    jobs.policy["protected_calendar"] = [
        {"timezone": "Asia/Seoul", "weekdays": [0], "hour": 16, "minute": 0}]
    subject = dict(ticker="ZZXQ", market="US", exchange="NYSE", request_id="no-backfill")
    assert jobs.request(subject, authenticated_ingress=True)["status"] == "PLANNED"
    assert jobs.request(dict(subject, intent="EXECUTE_RESEARCH"))["status"] == "MISSING_SOURCE"
    assert jobs.request(dict(subject, intent="EXECUTE_RESEARCH"), authenticated_ingress=True)["status"] == "MISSING_SOURCE"
    assert _queued_jobs(jobs) == []

    fresh = dict(subject, request_id="standing-research", intent="EXECUTE_RESEARCH",
                 analysis_as_of=(datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat())
    queued = jobs.request(fresh, authenticated_ingress=True)
    assert queued["status"] == "QUEUED" and queued["NO_SEND"] is True
    assert jobs.request(fresh, authenticated_ingress=True) == queued
    record = jobs.request_record(fresh["request_id"])
    assert [(item[2], item[4]["queue_approval"]["authority"]) for item in _queued_jobs(jobs)] == [
        (fresh["request_id"], STANDING_RESEARCH)]
    assert not list(jobs.states.iterdir())
    plan = compile_plan(record["execution"], output=jobs.runs)
    scope = common_transport(record["execution"], plan, digest(encoded(plan)), 2)["request_scope"]
    assert scope["max_http"] is None
    assert scope["provider_caps"] == {"kiwoom": None, "sec_edgar": None}
    assert scope["max_model_attempts"] == 2 * len(plan["model_stages"])


def test_standing_deadline_preserves_local_schedule_across_dst():
    from app.services.common_research_policy import standing_deadline

    calendar = {"protected_calendar": [
        {"timezone": "America/New_York", "weekdays": [1], "hour": 8, "minute": 30}]}
    first = datetime(2026, 7, 7, 10, 30, tzinfo=timezone.utc)
    assert standing_deadline(calendar, starts=first, cutoff=first + timedelta(seconds=90),
                             market="us", maximum_model_attempts=10).hour == 12
    later = first + timedelta(hours=1)
    with pytest.raises(ValueError, match="protected_window_insufficient"):
        standing_deadline(calendar, starts=later, cutoff=later + timedelta(seconds=90),
                          market="us", maximum_model_attempts=10)


def test_closed_common_partial_reconciles_once_and_never_publishes(job_factory):
    jobs = job_factory()
    subject = dict(ticker="ZZXQ", market="US", exchange="NYSE", request_id="missing-source")
    jobs.request(subject)
    request = jobs.request_record(subject["request_id"])["execution"]
    plan = compile_plan(request, output=jobs.runs)
    transport = common_transport(request, plan, digest(encoded(plan)), 1)
    root = jobs.runs / request["run_id"]
    assert recover_completed_common_research(request, plan=plan, root=root) is None
    durable_json(root / "COMMON_TRANSPORT.json", transport)
    terminal = {key: transport[key] for key in ("request_scope", "approval_plan_sha256", "request_sha256", "configuration_sha256")}
    terminal.update(contract="tm-exact-research-result-v1", NO_SEND=True, status="PARTIAL",
                    missing=["EXACT_RESEARCH_OFFICIAL_IDENTITY_MISSING"],
                    accounting=dict(financial_http=0, model_invocations=0, providers={}))
    durable_json(root / "common/RESULT.json", terminal)
    first = recover_completed_common_research(request, plan=plan, root=root)
    assert first == recover_completed_common_research(request, plan=plan, root=root)
    assert first["status"] == "PARTIAL" and not (root / "CATALOG.json").exists()
    durable_json(root / "common/RESULT.json", {**terminal, "accounting": dict(financial_http=13, model_invocations=0,
                                                                              providers={"sec_edgar": 13})})
    with pytest.raises(ValueError, match="common_research_.*accounting_changed"):
        recover_completed_common_research(request, plan=plan, root=root)


def test_expired_running_canonical_requires_outcome_not_expiry_clearance(job_factory, monkeypatch):
    jobs = job_factory()
    subject = dict(ticker="ZZXQ", market="US", exchange="NYSE", request_id="old-running")
    jobs.request(subject)
    record = jobs.request_record(subject["request_id"])
    jobs.state(record, "RUNNING")

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz or timezone.utc) + timedelta(hours=3)

    monkeypatch.setattr("app.services.research_jobs.datetime", Later)
    status = jobs.status(subject)
    assert status["status"] == "RUNNING" and status["missing"] == ["EXECUTION_OUTCOME_UNVERIFIED"]


@pytest.fixture
def pre_intent_case(job_factory, tmp_path, monkeypatch):
    """Only synthetic local receipts, real plan/transport/lock/closure owners."""
    from scripts import close_unverified_pre_model as close
    from scripts import research_job_worker as worker

    jobs = job_factory()
    subject = dict(ticker='ZZXQ', market='US', exchange='NYSE', request_id='pre-intent-fixture')
    jobs.request(subject)
    record = jobs.request_record(subject['request_id'])
    request = record['execution']
    plan = compile_plan(request, output=jobs.runs)
    scope = digest(encoded(plan))
    root = jobs.runs / request['run_id']
    durable_json(root / 'PLAN.json', plan, exclusive=True)
    durable_json(root / 'COMMON_TRANSPORT.json', common_transport(request, plan, scope, 1), exclusive=True)
    original = jobs.state(record, 'FAILED', admitted_plan_sha256=scope, missing=[worker.UNVERIFIED_OUTCOME],
        queue_approval=dict(contract=worker.QUEUE_APPROVAL, request_sha256=plan['request_sha256']))
    durable_json(jobs.root / worker.DISPATCH_RECEIPT, worker._dispatch_receipt(record, scope), exclusive=True)
    lease_path = tmp_path / 'shared.lease'
    lease_path.touch(mode=0o600)
    lease = worker.SharedResearchLease(lease_path)
    checks = []
    def observe(actual_scope, ledger):
        assert actual_scope['run_id'] == request['run_id'] and ledger is None
        checks.append(True)
        return {'matched_processes': [], 'synthetic_test': True}
    monkeypatch.setattr(close, 'observe_processes', observe)
    return close, worker, jobs, subject, record, scope, root, original, lease, checks


def test_pre_intent_explicit_close_preserves_failure_and_unverified_usage(pre_intent_case):
    import json
    close, worker, jobs, subject, record, scope, root, original, lease, checks = pre_intent_case
    active = jobs.root / worker.DISPATCH_RECEIPT
    before = {p.name:p.read_bytes() for p in root.iterdir()}
    with pytest.raises(FileNotFoundError):
        close.close_pre_model(jobs, subject['request_id'], shared_lease=lease)
    inspect = close.close_pre_model(jobs, subject['request_id'], shared_lease=lease, before_process_intent=True)
    assert inspect['ledger'] is None and inspect['historical_usage'] == 'UNVERIFIED_NO_LEDGER'
    assert active.exists() and jobs.read_state(record) == original and not (root/close.CLOSURE_FILE).exists()
    with pytest.raises(ValueError, match='closure_inspected_inputs_changed'):
        close.close_pre_model(jobs, subject['request_id'], shared_lease=lease, before_process_intent=True,
                              expected_input_sha256='0'*64)
    closed = close.close_pre_model(jobs, subject['request_id'], shared_lease=lease, before_process_intent=True,
                                   expected_input_sha256=inspect['input_sha256'])
    receipt = json.loads((root/close.CLOSURE_FILE).read_bytes())
    assert closed['status'] == 'FAILED' and closed['missing'] == [close.PRE_INTENT_CODE]
    assert receipt['original_state'] == original and receipt['ledger'] is None
    assert receipt['historical_usage'] == 'UNVERIFIED_NO_LEDGER' and receipt['accepted_research'] is False
    assert receipt['automatic_replay'] is False and not active.exists()
    assert all((root/name).read_bytes()==raw for name,raw in before.items())
    assert worker._queued_jobs(jobs) == [] and len(checks) >= 3
    assert jobs.list_for_subject(subject)['status'] == 'NO_ACTIVE_RESEARCH'


@pytest.mark.parametrize('extra', ['COMMON_PROCESS_INTENT.json','COMMON_PROCESS_EXIT.json','common','RESULT.json','.pending-torn'])
def test_pre_intent_refuses_any_additional_execution_artifact(pre_intent_case, extra):
    close, worker, jobs, subject, record, scope, root, original, lease, _ = pre_intent_case
    if extra == 'common':
        (root/extra).mkdir(mode=0o700)
    else:
        durable_json(root/extra, {'fixture':True})
    with pytest.raises(ValueError, match='closure_pre_intent_artifact_set_changed'):
        close.close_pre_model(jobs, subject['request_id'], shared_lease=lease, before_process_intent=True)
    assert (jobs.root/worker.DISPATCH_RECEIPT).exists() and jobs.read_state(record) == original


def test_pre_intent_refuses_shared_lease_and_associated_process(pre_intent_case, monkeypatch):
    close, worker, jobs, subject, record, scope, root, original, lease, _ = pre_intent_case
    with lease.acquire() as acquired:
        assert acquired
        with pytest.raises(ValueError, match='closure_shared_execution_still_active'):
            close.close_pre_model(jobs, subject['request_id'], shared_lease=lease, before_process_intent=True)
    def active(*args):
        raise ValueError('closure_associated_process_still_present')
    monkeypatch.setattr(close, 'observe_processes', active)
    with pytest.raises(ValueError, match='closure_associated_process_still_present'):
        close.close_pre_model(jobs, subject['request_id'], shared_lease=lease, before_process_intent=True)
    assert (jobs.root/worker.DISPATCH_RECEIPT).exists() and jobs.read_state(record) == original


def test_pre_intent_recovers_authorized_receipt_after_state_write_crash(pre_intent_case, monkeypatch):
    close, worker, jobs, subject, record, scope, root, original, lease, _ = pre_intent_case
    inspect = close.close_pre_model(jobs, subject['request_id'], shared_lease=lease, before_process_intent=True)
    def crash(*args):
        raise OSError('fixture stops after durable closure receipt')
    with monkeypatch.context() as patch:
        patch.setattr(worker, '_clear_dispatch', crash)
        with pytest.raises(OSError, match='fixture stops'):
            close.close_pre_model(jobs, subject['request_id'], shared_lease=lease, before_process_intent=True,
                                  expected_input_sha256=inspect['input_sha256'])
    assert (root/close.CLOSURE_FILE).exists() and (jobs.root/worker.DISPATCH_RECEIPT).exists()
    with worker._worker_lock(jobs), lease.acquire() as acquired:
        assert acquired
        closed = close.recover_operator_closure(jobs, record, jobs.read_state(record), scope)
    assert closed['status'] == 'FAILED' and closed['missing'] == [close.PRE_INTENT_CODE]
    assert not (jobs.root/worker.DISPATCH_RECEIPT).exists()


def test_dispatch_first_exception_is_private_and_immutable(pre_intent_case):
    import json
    close, worker, jobs, subject, record, scope, root, original, lease, _ = pre_intent_case
    try:
        raise ValueError('common_research_release_changed')
    except ValueError as error:
        worker._record_dispatch_failure(jobs, record, scope, error)
    path = root/'DISPATCH_FAILURE.json'
    first = path.read_bytes()
    parsed = json.loads(first)
    assert parsed['guard_message'] == 'common_research_release_changed'
    assert parsed['exception_type'] == 'ValueError' and parsed['traceback_frames']
    worker._record_dispatch_failure(jobs, record, scope, ValueError('secret fixture never exported'))
    assert path.read_bytes() == first
    assert 'secret fixture' not in first.decode()


def test_running_dispatch_exception_reaches_first_error_receipt_before_reconciliation(pre_intent_case, monkeypatch):
    import json
    close, worker, jobs, subject, record, scope, root, original, lease, _ = pre_intent_case
    request = record['execution']
    plan = compile_plan(request, output=jobs.runs)
    # Reset this synthetic fixture only, to test the genuine new-dispatch path.
    for path in root.iterdir():
        path.unlink()
    root.rmdir()
    (jobs.root/worker.DISPATCH_RECEIPT).unlink()
    state = jobs.state(record, 'QUEUED', admitted_plan_sha256=scope,
                       queue_approval=original['queue_approval'])
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(request['execution_window']['ends_at']) - timedelta(seconds=1)
    monkeypatch.setattr(worker, 'datetime', Clock)
    monkeypatch.setattr(worker, 'execution_blocker', lambda plan: None)
    monkeypatch.setattr(worker, '_protect_schedules', lambda *a: None)
    monkeypatch.setattr(worker, '_common_dispatch_start', lambda p: datetime.min.replace(tzinfo=timezone.utc))
    def dispatch(request, *, output, plan, approval, on_dispatch, executor):
        on_dispatch(approval)
        durable_json(root/'PLAN.json', plan, exclusive=True)
        durable_json(root/'COMMON_TRANSPORT.json', common_transport(request, plan, approval, 1), exclusive=True)
        raise ValueError('common_research_release_changed')
    monkeypatch.setattr(worker, 'dispatch_approved_plan', dispatch)
    with worker._worker_lock(jobs):
        result = worker._advance_queued(jobs, record, state, False, lease, worker.execute,
                                        lambda *a: pytest.fail('unexpected publish'))
    receipt = json.loads((root/'DISPATCH_FAILURE.json').read_bytes())
    assert receipt['guard_message'] == 'common_research_release_changed'
    assert receipt['observed_artifacts'] == ['PLAN.json', 'COMMON_TRANSPORT.json']
    assert result['missing'] == [worker.UNVERIFIED_OUTCOME]
    assert (jobs.root/worker.DISPATCH_RECEIPT).exists()
    assert not (root/'COMMON_PROCESS_INTENT.json').exists()


@pytest.mark.parametrize('command,blocked', [('benign-fixture-process',False),('python app.jobs.exact_research',True)])
def test_pre_intent_process_parser_without_ledger(monkeypatch, command, blocked):
    from types import SimpleNamespace
    from scripts import close_unverified_pre_model as close
    line = f'999999 1 Sat Dec 12 12:00:00 2026 {command}\n'.encode()
    monkeypatch.setattr(close.subprocess, 'run', lambda *a, **k: SimpleNamespace(stdout=line))
    if blocked:
        with pytest.raises(ValueError, match='closure_associated_process_still_present'):
            close.observe_processes({'run_id':'MODEL_JOB_FIXTURE'}, None)
    else:
        assert close.observe_processes({'run_id':'MODEL_JOB_FIXTURE'}, None)['matched_processes'] == []
