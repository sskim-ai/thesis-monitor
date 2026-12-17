"""Exercise the published MCP boundary without financial or model operations."""

import asyncio
import base64
from hashlib import sha256
import json
from pathlib import Path
from zipfile import ZipFile

from jsonschema import Draft202012Validator
from mcp.types import CallToolRequestParams

from app.services.research_jobs import ResearchJobs
from app.services.stock_chart_handoff import MAX_BYTES, load_handoff_receipt
from app.services.unified_run_artifacts import durable_json
from app.stock_chart_research_mcp import (
    ACCEPT, ACCEPT_CHUNK, JOB_STATUS, LIST_JOBS, RESEARCH, REPORT, REQUEST_JOB, create_server,
)
from test_stock_chart_handoff import payload  # noqa: F401
from test_stock_chart_research_mcp import _session


def envelopes(raw):
    size = 49152
    for index, offset in enumerate(range(0, len(raw), size)):
        chunk = raw[offset:offset + size]
        yield dict(transport_version="SS_TO_TM_EXPORT_CHUNK_V1",
                   export_sha256=sha256(raw).hexdigest(), export_bytes=len(raw),
                   chunk_index=index, chunk_count=(len(raw) + size - 1) // size,
                   chunk_bytes=len(chunk), chunk_sha256=sha256(chunk).hexdigest(),
                   chunk_base64=base64.b64encode(chunk).decode("ascii"))


def full_server(tmp_path):
    receipts = tmp_path / "receipts"
    receipts.mkdir(mode=0o700)
    catalog = tmp_path / "catalog.json"
    durable_json(catalog, {"research": {}})
    jobs = ResearchJobs(tmp_path / "jobs",
                        base_catalog={"path": str(catalog), "sha256": sha256(catalog.read_bytes()).hexdigest()},
                        policy={})
    archive = tmp_path / "company.zip"
    with ZipFile(archive, "w") as output:
        output.writestr("MANIFEST.json", '{"files":{}}')
    server = create_server(receipts, archive=archive, archive_sha=sha256(archive.read_bytes()).hexdigest(),
                           research_catalog=jobs.base, enable_ticker_research=True, jobs=jobs)
    return server, jobs


def call(server, name, arguments):
    return asyncio.run(server.get_request_handler("tools/call").handler(
        None, CallToolRequestParams(name=name, arguments=arguments)))


def test_discover_without_request_id_is_read_only_and_advertised(tmp_path):
    server, jobs = full_server(tmp_path)
    tools = asyncio.run(server.get_request_handler("tools/list").handler(None, None)).tools
    by_name = {tool.name: tool for tool in tools}
    assert len(by_name) == len(tools) == 12
    assert set(by_name[LIST_JOBS].input_schema["required"]) == {"ticker", "market", "exchange"}
    assert "request_id" not in by_name[LIST_JOBS].input_schema["properties"]
    assert by_name[LIST_JOBS].annotations.read_only_hint is True
    assert by_name[REPORT].annotations.read_only_hint is True
    response = call(server, REPORT, {"market":"US", "report_type":"PREOPEN"})
    assert not response.is_error and response.structured_content["status"] == "REPORT_ROOT_UNCONFIGURED"
    assert call(server, REPORT, {"market":"US", "report_type":"PREOPEN", "date":"../bad"}).is_error
    assert by_name[ACCEPT_CHUNK].annotations.read_only_hint is False
    assert by_name[ACCEPT].input_schema["properties"]["export_json"]["maxLength"] == MAX_BYTES
    before = {p.relative_to(jobs.root): p.read_bytes() for p in jobs.root.rglob("*") if p.is_file()}
    response = call(server, LIST_JOBS, {"ticker": "068270", "market": "KR", "exchange": "KRX"})
    assert not response.is_error
    state = response.structured_content
    assert state["status"] == "NO_ACTIVE_RESEARCH"
    assert state["observation_complete"] is True and state["active_count"] == 0
    assert state["NO_SEND"] is True and state["model_executed"] is False
    assert {p.relative_to(jobs.root): p.read_bytes() for p in jobs.root.rglob("*") if p.is_file()} == before
    assert call(server, LIST_JOBS, {"ticker": "068270", "market": "KR"}).is_error
    assert call(server, JOB_STATUS, {"ticker": "068270", "market": "KR", "exchange": "KRX"}).is_error


def test_duplicate_response_fits_published_output_schema(tmp_path):
    server, jobs = full_server(tmp_path)
    subject = {"ticker": "068270", "market": "KR", "exchange": "KRX", "request_id": "new-request"}
    jobs.request = lambda arguments: dict(subject, status="ACTIVE_RESEARCH_EXISTS",
                                          existing_request_id="already-running", existing_status="RUNNING",
                                          research_reference="MODEL_EXISTING", missing=[], NO_SEND=True)
    response = call(server, REQUEST_JOB, subject)
    assert not response.is_error
    tools = asyncio.run(server.get_request_handler("tools/list").handler(None, None)).tools
    schema = next(tool.output_schema for tool in tools if tool.name == REQUEST_JOB)
    Draft202012Validator(schema).validate(response.structured_content)
    assert not list(jobs.requests.iterdir())


def test_large_unicode_export_through_stdio_has_exact_original_wire(tmp_path, payload):
    payload["evidence"][0]["data"]["limitations"] = ["한글·원본 문자열 / byte preservation " * 6000]
    export = json.dumps({"status": "OK", "handoff": payload}, ensure_ascii=False, indent=2) + "\n"
    raw = export.encode("utf-8")
    assert len(raw) > MAX_BYTES
    chunks = list(envelopes(raw))

    async def relay():
        async with _session(tmp_path) as (session, _):
            tools = (await session.list_tools()).tools
            assert [tool.name for tool in tools] == [ACCEPT, RESEARCH, ACCEPT_CHUNK]
            assert (await session.call_tool(ACCEPT, {"export_json": export})).is_error
            for chunk in reversed(chunks):
                result = await session.call_tool(ACCEPT_CHUNK, {"chunk_json": json.dumps(chunk)})
                assert not result.is_error, result.structured_content
                state = result.structured_content
                if chunk["chunk_index"]:
                    assert not state.get("accepted", False)
                    assert "receipt_reference" not in state
            assert state["accepted"] is True and state["NO_SEND"] is True
            again = await session.call_tool(ACCEPT_CHUNK, {"chunk_json": json.dumps(chunks[0])})
            assert not again.is_error
            assert again.structured_content["receipt_reference"] == state["receipt_reference"]
            return state

    state = asyncio.run(relay())
    receipt = load_handoff_receipt(state["receipt_reference"], artifact_dir=tmp_path)
    assert receipt["handoff"] == payload
    wire = json.loads((tmp_path / ".wire" / state["receipt_reference"]).read_bytes())
    assert wire == {"export_json": export, "sha256": sha256(raw).hexdigest()}
    assert state["handoff_sha256"] == sha256(json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()).hexdigest()

