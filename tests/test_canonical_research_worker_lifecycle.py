"""Exercise public MCP through sealed synthetic common output and queue recovery."""

import asyncio
from datetime import datetime, timedelta
import json
from zipfile import ZipFile

from mcp.types import CallToolRequestParams
import pytest

from app.services.common_research_policy import COMMON_ENGINE, COMMON_STAGES
from app.services.dated_research_model import digest
from app.stock_chart_research_mcp import create_server
from scripts import common_research_execution, research_job_worker
from test_canonical_research_publication import make_common_archive
from test_research_holder_context import payload, research_case  # noqa: F401
from test_research_worker_queue import _grant, queue_clock, request_fixture  # noqa: F401


@pytest.mark.parametrize("personalized", [False, True])
@pytest.mark.parametrize("standing", [False, True], ids=["legacy", "standing"])
def test_public_request_recovers_sealed_common_result_without_second_dispatch(
    tmp_path, request_fixture, queue_clock, research_case, monkeypatch, personalized, standing
):
    jobs, _, _, lease = request_fixture
    if standing:
        jobs.policy["common_research"]["markets"]["us"] = {
            "providers": ["kiwoom", "sec_edgar"], "identity_discovery": True}
        jobs.policy["protected_calendar"] = [
            {"timezone": "UTC", "weekdays": [(queue_clock.value.weekday()+2) % 7], "hour": 16, "minute": 0}]
    _, original = research_case
    receipt_dir = tmp_path / "input"
    jobs.receipt_dir = receipt_dir
    archive = tmp_path / "empty-company.zip"
    with ZipFile(archive, "w") as empty:
        empty.writestr("MANIFEST.json", '{"files":{}}')
    server = create_server(receipt_dir, archive=archive, archive_sha=digest(archive.read_bytes()),
                           research_catalog=jobs.base, enable_ticker_research=True, jobs=jobs,
                           authenticated_research_ingress=standing)
    handler = server.get_request_handler("tools/call").handler

    def invoke(name, arguments):
        result = asyncio.run(handler(None, CallToolRequestParams(name=name, arguments=arguments)))
        assert not result.is_error, result
        return result.structured_content

    context = dict(original["research_personal_context"]["payload"], analysis_as_of=queue_clock.cutoff.isoformat())
    subject = dict(ticker=original["ticker"], exchange=original["exchange"], market="US", request_id="canonical-mcp")
    args = dict(subject, analysis_as_of=context["analysis_as_of"], stock_receipt_reference=original["stock_receipt"])
    if personalized:
        args["context_json"] = json.dumps(context)
    if standing:
        args["intent"] = "EXECUTE_RESEARCH"
    planned = invoke("request_ticker_research", args)
    assert planned["status"] == ("QUEUED" if standing else "APPROVAL_REQUIRED")
    assert planned["approval_plan"]["engine_version"] == COMMON_ENGINE
    assert planned["approval_plan"]["model_stages"] == list(COMMON_STAGES[1:6])
    assert invoke("request_ticker_research", dict(args, intent="EXECUTE_APPROVED")) == planned
    assert invoke("get_research_job_status", dict(subject, exchange="NYSE"))["status"] == "REQUEST_CONFLICT"
    assert not list(jobs.runs.iterdir())

    request = jobs.request_record(subject["request_id"])["execution"]
    queue_clock.value = datetime.fromisoformat(request["execution_window"]["starts_at"]) + timedelta(seconds=1)
    if standing:
        def deny_manual(*_args, **_kwargs):
            pytest.fail("standing ingress must not invoke local approval")
        monkeypatch.setattr(research_job_worker, "confirm_research_plan", deny_manual)
        queue_clock.value = queue_clock.cutoff - timedelta(seconds=10)
    else:
        _grant(monkeypatch, planned["approval_plan"]["plan_sha256"])
        queued = research_job_worker.approve_for_queue(jobs, subject["request_id"])
        assert queued["status"] == "QUEUED"
        queue_clock.value = queue_clock.cutoff
    dispatched = []

    class InterruptedAfterChildCompletion(BaseException):
        pass

    def finish_with_synthetic_terminal(_config, transport, root, *, lease_fd):
        assert lease_fd >= 0
        assert transport["request_scope"]["request_id"] == subject["request_id"]
        assert transport["request_scope"]["kiwoom_lane_start_sequence"] == 37
        if standing:
            assert transport["request_scope"]["max_http"] is None
        if personalized:
            assert transport["holder_context"]["sha256"] == planned["research_context"]["sha256"]
        else:
            assert transport["holder_context"] is None
        dispatched.append(transport)
        make_common_archive(root, transport, model_adjudicated=personalized)
        raise InterruptedAfterChildCompletion

    monkeypatch.setattr(common_research_execution, "_verify_release", lambda _: None)
    monkeypatch.setattr(common_research_execution, "_run_common", finish_with_synthetic_terminal)
    with pytest.raises(InterruptedAfterChildCompletion):
        research_job_worker.drain_queue_once(jobs, shared_lease=lease)
    assert invoke("get_research_job_status", subject)["status"] == "RUNNING"
    assert not jobs.index.exists()

    ready = research_job_worker.drain_queue_once(jobs, shared_lease=lease)
    assert ready["status"] == "READY", ready
    status = invoke("get_research_job_status", subject)
    assert status["status"] == "READY"
    result = invoke("get_ticker_research_result", dict(ticker=subject["ticker"],
                                                       research_reference=planned["research_reference"]))
    assert result["status"] == "RESEARCH_RESULT_READY" and result["stored_model"]["stage"] == "RENDER"
    if personalized:
        assert status["research_context"]["state"] == "CONSUMED"
        assert result["research_context"] == {"sha256": planned["research_context"]["sha256"], "state": "CONSUMED"}
        assert result["holder_research"]["model"]["state"] == "REDUCE"
    else:
        assert "research_context" not in status and "research_context" not in result
    assert "original_model" not in result
    assert research_job_worker.drain_queue_once(jobs, shared_lease=lease) is None
    assert len(dispatched) == 1
