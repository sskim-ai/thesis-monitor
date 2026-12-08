"""MCP serializes the same bounded 300/3/15 policy as the common engine."""

from datetime import datetime, timedelta, timezone

import pytest

from app.services.common_research_policy import (
    common_profile,
    execution_window_budget,
    standing_deadline,
)
from scripts.on_demand_research_execution import compile_plan
from tests.test_common_research_bridge import job_factory as job_factory


def test_explicit_new_policy_keeps_legacy_queued_request_profile(job_factory):
    jobs = job_factory()
    old = {"providers": ["kiwoom", "sec_edgar"], "identity_discovery": True}
    config = jobs.policy["common_research"]
    config["markets"]["us"] = old
    assert common_profile(config, "us")["maximum_model_attempts"] == 10
    config["markets"]["us"] = {**old, "model_execution_policy": "ALL_MODEL_STAGE_TWO_RETRY_V2"}
    assert common_profile(config, "us")["maximum_model_attempts"] == 15
    jobs.policy["protected_calendar"] = [
        {"timezone": "Asia/Seoul", "weekdays": [0], "hour": 16, "minute": 0}
    ]
    now = datetime.now(timezone.utc) + timedelta(minutes=10)
    request = dict(
        ticker="ZZXQ",
        market="US",
        exchange="NYSE",
        request_id="new-policy",
        intent="EXECUTE_RESEARCH",
        analysis_as_of=now.isoformat(),
    )
    assert jobs.request(request, authenticated_ingress=True)["status"] == "QUEUED"
    record = jobs.request_record("new-policy")["execution"]
    plan = compile_plan(record, output=jobs.runs)
    assert plan["maximum_model_attempts"] == 15
    assert plan["model_profile"]["timeout_seconds"] == 300
    assert plan["model_profile"]["outer_timeout_retries"] == 2
    assert plan["model_profile"]["inter_call_seconds"] == 15
    assert plan["execution_window_budget"]["minimum_model_start_seconds"] == 330


def test_new_bounds_include_gaps_without_extending_protected_schedule():
    start = datetime(2026, 12, 4, 6, tzinfo=timezone.utc)
    window = dict(starts_at=start.isoformat(), ends_at=(start + timedelta(hours=3)).isoformat())
    old = execution_window_budget(window, market="kr", maximum_model_attempts=10)
    new = execution_window_budget(window, market="kr", maximum_model_attempts=15)
    assert old["maximum_bound_excluding_source_seconds"] == 7500
    assert new["maximum_bound_excluding_source_seconds"] == 6360
    assert new["first_attempt_bound_excluding_source_seconds"] == 2910
    assert not new["automatic_window_extension"] and not new["completion_guaranteed"]
    calendar = {
        "protected_calendar": [{"timezone": "Asia/Seoul", "weekdays": [4], "hour": 16, "minute": 0}]
    }
    with pytest.raises(ValueError, match="protected_window_insufficient"):
        standing_deadline(
            calendar,
            starts=start + timedelta(minutes=30),
            cutoff=start + timedelta(minutes=31),
            market="kr",
            maximum_model_attempts=15,
        )
