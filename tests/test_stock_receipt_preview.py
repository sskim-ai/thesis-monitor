"""Offline boundary checks against the private, preserved December Stock receipts."""
import os
from pathlib import Path

import pytest

from app import stock_chart_research_mcp as mcp
from app.services import dated_research_model as dated
from app.services import on_demand_research as research
from app.services import stock_chart_company_research as company


@pytest.fixture(scope="module")
def corpus():
    if not os.environ.get("TM_PREVIEW_RECEIPTS"):
        pytest.skip("requires the local Stock receipt directory and pinned company archive")
    return (Path(os.environ["TM_PREVIEW_RECEIPTS"]), Path(os.environ["TM_PREVIEW_ARCHIVE"]),
            os.environ["TM_PREVIEW_ARCHIVE_SHA"])


def arguments(directory, ticker="005930"):
    receipt, = directory.glob(f"KR_{ticker}_2026-12-15_symbol-r14-*.json")
    return dict(receipt_reference=receipt.name, analysis_as_of="2026-12-15T20:54:40.325964+09:00")


@pytest.mark.parametrize("ticker,venue,available", [
    ("005930", "KOSPI", True), ("125490", "KOSDAQ", False), ("067990", "KOSDAQ", False),
])
def test_reference_not_prompt(corpus, monkeypatch, ticker, venue, available):
    directory, archive, pin = corpus
    args = arguments(directory, ticker)
    record = mcp.load_handoff_receipt(args["receipt_reference"], artifact_dir=directory)
    for service in (research, company):
        monkeypatch.setattr(service, "build_prompt", lambda *a, **kw: pytest.fail("legacy model input"))
    chart = mcp._research(directory, args, archive, pin)
    assert chart["state"] == ("COMPANY_RESEARCH_INPUT_READY" if available else "COMPANY_EVIDENCE_UNAVAILABLE")
    assert chart["technical_evidence_ids"] == [r["evidence_id"] for r in record["handoff"]["evidence"]]
    assert chart["handoff_sha256"] == dated.digest(dated.encoded(record["handoff"]))
    assert not chart["Strict_NATIVE_STAGE_READY"] and chart["decision"] is None
    for mode in ("PREVIEW_ONLY", "EXECUTE_RESEARCH"):
        result = mcp._ticker_research(directory, dict(args, ticker=ticker, market="KR", exchange=venue,
                                                      mode=mode), {"research": {}}, archive, pin)
        assert result["source_status"] == ("SOURCE_STALE" if available else "MISSING_SOURCE")
        if mode == "EXECUTE_RESEARCH":
            assert result["status"] == "APPROVAL_REQUIRED"
        assert result["sources"]["stock"]["status"] == "AVAILABLE"
        assert result["sources"]["stock"]["role"] == "RESEARCH_REFERENCE_ONLY"
        assert result["NO_SEND"] and not result["model_executed"]
        assert not result["execution_plan"]["model_input_ready"]


def test_legacy_limit_still_enforced(corpus):
    directory, archive, pin = corpus
    args = arguments(directory)
    assert dated.INPUT_LIMIT == 384 * 1024
    with pytest.raises(ValueError, match="prompt_exceeds_384KiB"):
        company.prepare(receipt_dir=directory, receipt=args["receipt_reference"], market="KR",
                        ticker="005930", analysis_as_of=args["analysis_as_of"], archive=archive, archive_sha=pin)


def test_venue_identity_and_receipt_integrity(corpus):
    directory, archive, pin = corpus
    args = dict(arguments(directory), market="KR", exchange="KOSPI", ticker="005930")
    for change, reason in [({"exchange": "KOSDAQ"}, "stock_exchange_mismatch"),
                           ({"ticker": "125490"}, "company_reference_instrument_mismatch"),
                           ({"security_id": "unrelated"}, "research_security_or_issuer_mismatch")]:
        with pytest.raises(ValueError, match=reason):
            mcp._ticker_research(directory, dict(args, **change), {}, archive, pin)
    with pytest.raises(ValueError):
        mcp._research(directory, args, archive, "0" * 64)


def test_cutoff_and_evidence_collisions(corpus, monkeypatch):
    directory, archive, pin = corpus
    args = arguments(directory)
    with pytest.raises(ValueError, match="stock_chart_generated_after_research_cutoff"):
        mcp._research(directory, dict(args, analysis_as_of="2026-12-15T20:30:00+09:00"), archive, pin)
    original = dated.reference_catalog
    record = mcp.load_handoff_receipt(args["receipt_reference"], artifact_dir=directory)

    def duplicate(view):
        catalog = original(view)
        key = "stock-chart:" + record["handoff"]["evidence"][0]["evidence_id"]
        catalog["refs"][key] = {"kind": dated.CHART_REF_KIND}
        return catalog

    monkeypatch.setattr(dated, "reference_catalog", duplicate)
    with pytest.raises(ValueError, match="stock_chart_reference_collision"):
        mcp._research(directory, args, archive, pin)
