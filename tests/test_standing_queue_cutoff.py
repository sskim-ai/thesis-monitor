from datetime import datetime, timedelta
import json

from app.services.common_research_policy import STANDING_IDENTITY_SECONDS
from app.services.research_holder_context import bound_common_holder_context
from scripts import research_job_worker as worker
from test_research_worker_queue import queue_clock, request_fixture  # noqa: F401


def test_plan_does_not_enqueue_and_latest_freezes_only_after_lease(request_fixture, queue_clock, monkeypatch):
    jobs, _, _, lease = request_fixture
    jobs.policy["common_research"]["markets"]["us"] = {
        "providers": ["kiwoom", "sec_edgar"], "identity_discovery": True}
    jobs.policy["protected_calendar"] = [
        {"timezone": "UTC", "weekdays": [(queue_clock.value.weekday() + 2) % 7], "hour": 16, "minute": 0}]
    monkeypatch.setattr("app.services.research_jobs.datetime", worker.datetime)
    subject = dict(ticker="COST", market="US", exchange="NASDAQ", request_id="latest")
    context = json.dumps(dict(version="TM_RESEARCH_CONTEXT_V1",
        instrument=dict(ticker="COST", market="US", exchange="NASDAQ", currency="USD", share_basis="TRADED_SECURITY"),
        user_inputs=dict(average_cost=dict(status="KNOWN", value="100")), current_choices=[], future_scenarios=[]))
    args = dict(subject, context_json=context)
    preview = jobs.request(args)
    assert preview["status"] == "PLANNED"
    assert not (jobs.requests / "latest.json").exists()
    queued = jobs.request(dict(args, intent="EXECUTE_RESEARCH"), authenticated_ingress=True)
    assert queued["status"] == "QUEUED" and "analysis_as_of" not in queued
    admitted = jobs.request_record("latest")
    assert admitted["execution"] is None
    calls = []

    def fixture_only(request, **_kwargs):
        projection = bound_common_holder_context(request, None)
        assert projection["context"]["stock"] is None
        assert projection["context"]["user_inputs"]["average_cost"]["value"] == "100"
        calls.append(request)
        return {"status": "PARTIAL", "missing": ["SYNTHETIC_SOURCE_NOT_AVAILABLE"]}

    with lease.acquire():
        queue_clock.value += timedelta(minutes=12)
        assert worker.drain_queue_once(jobs, shared_lease=lease, executor=fixture_only) is None
    assert calls == [] and jobs.request_record("latest") == admitted
    worker.drain_queue_once(jobs, shared_lease=lease, executor=fixture_only)
    assert len(calls) == 1


def test_protected_window_does_not_consume_latest_intake(request_fixture, queue_clock, monkeypatch):
    jobs, _, _, lease = request_fixture
    jobs.policy["common_research"]["markets"]["us"] = {
        "providers": ["kiwoom", "sec_edgar"], "identity_discovery": True}
    jobs.policy["protected_calendar"] = [
        {"timezone": "UTC", "weekdays": [(queue_clock.value.weekday() + 2) % 7], "hour": 16, "minute": 0}]
    jobs.policy["protected_windows"] = [{
        "starts_at": (queue_clock.value - timedelta(minutes=1)).isoformat(),
        "ends_at": (queue_clock.value + timedelta(minutes=30)).isoformat()}]
    monkeypatch.setattr("app.services.research_jobs.datetime", worker.datetime)
    args = dict(ticker="COST", market="US", exchange="NASDAQ", request_id="after-routine", intent="EXECUTE_RESEARCH")
    jobs.request(args, authenticated_ingress=True)
    start = jobs.request_record(args["request_id"])
    calls = []

    def fixture_only(request, **_kwargs):
        calls.append(request)
        return {"status": "PARTIAL", "missing": ["SYNTHETIC_SOURCE_NOT_AVAILABLE"]}

    assert worker.drain_queue_once(jobs, shared_lease=lease, executor=fixture_only) is None
    assert jobs.request_record(args["request_id"]) == start and calls == []
    queue_clock.value += timedelta(minutes=35)
    worker.drain_queue_once(jobs, shared_lease=lease, executor=fixture_only)
    assert len(calls) == 1
    assert datetime.fromisoformat(calls[0]["analysis_as_of"]) == queue_clock.value + timedelta(seconds=STANDING_IDENTITY_SECONDS)
    worker.drain_queue_once(jobs, shared_lease=lease, executor=fixture_only)
    assert len(calls) == 1
