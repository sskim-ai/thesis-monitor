import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import sys

import pytest

pytest.importorskip("mcp")
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from app.services.on_demand_research import _check_identity
from app.services.stock_chart_saved_research import read_pinned
from app.stock_chart_research_mcp import PREPARE_TICKER, create_server


REPO = Path(__file__).resolve().parents[1]
CHILD_ENV = {"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1", "THESIS_MONITOR_ENV_FILE": ""}


@asynccontextmanager
async def preview_session(pins):
    config = StdioServerParameters(
        command=sys.executable, cwd=REPO, env=CHILD_ENV,
        args=["-B", "-m", "app.stock_chart_research_mcp", "--enable-ticker-research-preview",
              "--artifact-dir", pins["stock_receipt_dir"],
              "--company-archive", pins["archive"]["path"], "--company-archive-sha256", pins["archive"]["sha256"],
              "--research-catalog", pins["catalog"]["path"], "--research-catalog-sha256", pins["catalog"]["sha256"]],
    )
    async with stdio_client(config) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=20) as session:
            initialized = await session.initialize()
            yield session, initialized


@pytest.fixture(scope="module")
def pins():
    return json.loads(Path(os.environ["TM_PLUGIN09_MCP_PINS"]).read_bytes())


@pytest.fixture(scope="module")
def transcript(pins):
    cases = pins["cases"]
    dongkook, samsung, mu = (cases[ticker] for ticker in ("086450", "005930", "MU"))
    cutoff = dongkook["analysis_as_of"]
    receipts = Path(pins["stock_receipt_dir"])

    def capture():
        return {p.name: sha256(p.read_bytes()).hexdigest() for p in sorted(receipts.iterdir())}

    before = capture()

    async def replay():
        async with preview_session(pins) as (session, initialized):
            tools = (await session.list_tools()).tools
            stock_arguments = [
                {**dongkook, "receipt_reference": pins["stock"]["086450"]},
                {**mu, "analysis_as_of": cutoff, "receipt_reference": pins["stock"]["MU"]},
            ]
            invalid_arguments = [
                {**mu, "ticker": "../MU"},
                {**mu, "exchange": "KOSDAQ"},
                {**mu, "analysis_as_of": "2026-11-06T03:32:08"},
                {**mu, "analysis_as_of": "2026-11-05T03:32:08+00:00"},
                {**dongkook, "exchange": "KOSPI"},
                {**samsung, "receipt_reference": pins["stock"]["MU"]},
                {**mu, "receipt_reference": "../" + pins["stock"]["MU"]},
                {**mu, "receipt_reference": "/tmp/" + pins["stock"]["MU"]},
                {**mu, "company_archive": pins["archive"]["path"]},
                {**mu, "catalog": pins["catalog"]["path"]},
                {**mu, "stock_receipt_dir": pins["stock_receipt_dir"]},
                {**mu, "receipt_reference": pins["stock"]["MU"], "analysis_as_of": "2026-11-12T10:59:00Z"},
            ]
            selected = {}
            for ticker, arguments in cases.items():
                selected[ticker] = await session.call_tool(PREPARE_TICKER, arguments)
            stock = [await session.call_tool(PREPARE_TICKER, args) for args in stock_arguments]
            invalid = [await session.call_tool(PREPARE_TICKER, args) for args in invalid_arguments]
            concurrent = await asyncio.gather(*(session.call_tool(PREPARE_TICKER, {**mu, "mode": "EXECUTE_RESEARCH"})
                                                for _ in range(3)))
            stored_execute = await session.call_tool(PREPARE_TICKER, {**dongkook, "mode": "EXECUTE_RESEARCH"})
            missing = await session.call_tool(PREPARE_TICKER, {**mu, "ticker": "QQXYZ"})
            return dict(initialized=initialized, tools=tools, selected=selected, stock=stock, invalid=invalid,
                        concurrent=concurrent, stored_execute=stored_execute, missing=missing,
                        receipt_hashes_before=before)

    result = asyncio.run(replay())
    result["receipt_hashes_after"] = capture()
    return result


def _summary(response):
    assert not response.is_error, response.structured_content
    summary = response.structured_content
    assert summary["NO_SEND"] and not summary["model_executed"]
    assert summary["monitoring_registration"] == "NOT_EXECUTED"
    assert not summary["current_price_qualified"] and summary["target_price"] is None
    assert summary["execution_plan"]["actual_financial_http"] == summary["execution_plan"]["actual_model_invocations"] == 0
    return summary


def test_isolated_stdio_exposes_only_one_new_read_only_tool(transcript, pins):
    baseline = runpy.run_path(pins["p2_source"])
    expected = [*baseline["TOOLS"], *baseline["FOLLOWUP_TOOLS"]]
    candidate = transcript["tools"]
    render = lambda tools: [item.model_dump(by_alias=True, exclude_none=True) for item in tools]
    assert render(candidate[:4]) == render(expected)
    assert len(candidate) == 5
    assert candidate[4].name == PREPARE_TICKER
    assert candidate[4].annotations.read_only_hint and not candidate[4].annotations.open_world_hint
    assert candidate[4].input_schema["additionalProperties"] is False


def test_model_c_summary_reuses_twelve_citations_and_prior_decisions(transcript, pins):
    summary = _summary(transcript["selected"]["086450"])
    assert summary["status"] == "RESEARCH_RESULT_READY"
    assert summary["identity"] == {"issuer_status": "BOUND_TO_DATED_EVIDENCE", "status": "AVAILABLE",
        "venue_basis": "DATED_OPENDART_LISTING_CLASS", "venue_verified": True}
    accepted = summary["selected_research"]
    assert accepted == {"research_reference": "MODEL_C", "analysis_as_of": pins["cases"]["086450"]["analysis_as_of"],
        "acceptance_status": "ACCEPTED", "citation_count": 12, "overall": "HOLD", "newbuyer": "WAIT",
        "holder_virtual": "HOLDABLE", "valuation": "MIXED"}
    assert [row["research_reference"] for row in summary["stored_references"]] == ["MODEL_A", "MODEL_B", "MODEL_C"]
    serialized = json.dumps(summary)
    assert len(serialized.encode()) < 6_000
    assert all(term not in serialized for term in ("/Users/", "original_model", "prompt", "read_pinned", "original_receipt"))


@pytest.mark.parametrize(("ticker", "business", "providers"), [
    ("005930", "MISSING_SOURCE", {"OpenDART"}), ("MU", "AVAILABLE", {"SEC"}),
])
def test_archived_facts_without_stocks_or_new_decisions(transcript, pins, ticker, business, providers):
    summary = _summary(transcript["selected"][ticker])
    assert summary["status"] == "MODEL_NOT_RUN"
    assert summary["identity"]["issuer_status"] == "BOUND_TO_DATED_EVIDENCE"
    assert not summary["identity"]["venue_verified"]
    assert summary["source_basis"] == "DATED_STORED_EVIDENCE"
    assert summary["company_evidence_as_of"] == pins["cases"][ticker]["analysis_as_of"]
    assert summary["sources"]["financials"]["status"] == "AVAILABLE"
    assert summary["sources"]["business"]["status"] == business
    assert summary["sources"]["stock"] == {"status": "MISSING_SOURCE", "optional": True}
    assert summary["selected_research"] is None
    assert "SR" not in summary["sources"]["thesis_sr"]
    assert {slot["provider"] for slot in summary["execution_plan"]["source_requests"]} == providers


def test_two_stock_origins_preserve_receipt_bytes_and_no_score_addition(transcript):
    assert transcript["receipt_hashes_before"] == transcript["receipt_hashes_after"]
    screening, direct = map(_summary, transcript["stock"])
    for summary in (screening, direct):
        assert summary["technical_use"] == {
            "stock_scores_added": 0, "independent_overlapping_stock_flow_added": 0, "stock_bands_as_thesis_sr": False}
        assert summary["sources"]["stock"]["role"] == "RESEARCH_REFERENCE_ONLY"
    assert screening["sources"]["stock"]["origin"] == "SCREENING_SNAPSHOT"
    assert direct["sources"]["stock"]["origin"] == "USER_SYMBOL_QUERY"
    assert direct["status"] == direct["source_status"] == "SOURCE_STALE"
    assert direct["sources"]["thesis_sr"]["as_of"] == "2026-11-05"
    assert direct["sources"]["stock"]["bar_as_of"] == "2026-11-11"


def test_rejects_untrusted_paths_tickers_venues_identity_and_future_evidence(transcript):
    expected = ["INVALID_TOOL_ARGUMENTS", "invalid_research_request", "INVALID_TOOL_ARGUMENTS",
        "company_evidence_after_research_cutoff", "research_security_identity_mismatch",
        "company_reference_instrument_mismatch", *["INVALID_TOOL_ARGUMENTS"] * 5,
        "stock_chart_generated_after_research_cutoff"]
    responses = transcript["invalid"]
    assert all(response.is_error for response in responses)
    assert [response.structured_content["error_code"] for response in responses] == expected
    assert all(len(response.structured_content) == 4 and response.structured_content["NO_SEND"] for response in responses)


def test_identifiers_without_dated_listing_authority_do_not_confirm_venue():
    cutoff = datetime.fromisoformat("2026-11-15T10:53:30+09:00")
    identity = dict(ticker="123456", country="KR", exchange="KOSDAQ", corp_code="00100100",
                    canonical_security_id="KOSDAQ:123456")
    archived = dict(ticker="123456", market="kr", issuer_ids=["00100100", "DART:00100100"])
    for proof in (identity, dict(identity, dart_profile_raw_sha256="a" * 64, dart_captured_at="2026-11-16T00:00:00Z")):
        state = _check_identity(archived, proof, "123456", "kr", "KOSDAQ", None, None, cutoff)
        assert state["issuer_status"] == "BOUND_TO_DATED_EVIDENCE"
        assert state["status"] == "IDENTITY_PENDING" and not state["venue_verified"] and state["venue_basis"] is None


def test_execute_requests_remain_pending_including_concurrent_and_saved_cases(transcript):
    concurrent = list(map(_summary, transcript["concurrent"]))
    assert concurrent[0] == concurrent[1] == concurrent[2]
    for summary in (*concurrent, _summary(transcript["stored_execute"])):
        assert summary["status"] == summary["execution_plan"]["status"] == "APPROVAL_REQUIRED"
        assert not summary["execution_plan"]["provider_budget_proven"]
        assert all(slot["maximum_physical_http"] is None for slot in summary["execution_plan"]["source_requests"])
    assert _summary(transcript["stored_execute"])["selected_research"]["acceptance_status"] == "ACCEPTED"
    missing = _summary(transcript["missing"])
    assert missing["status"] == "MISSING_SOURCE"
    assert missing["source_blocker"] == "COMPANY_SUBJECT_NOT_IN_ARCHIVE"


def test_startup_requires_catalog_and_archive_when_fifth_tool_is_enabled(pins):
    with pytest.raises(ValueError, match="pinned_ticker_research_sources_required"):
        create_server(Path(pins["stock_receipt_dir"]), research_catalog=read_pinned(pins["catalog"]),
                      enable_ticker_research=True)
