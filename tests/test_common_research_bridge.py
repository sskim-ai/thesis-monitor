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
