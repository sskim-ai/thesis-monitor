import asyncio
from datetime import datetime
from io import BytesIO
import json
import os
from pathlib import Path
from zipfile import ZipFile

import httpx
import pytest

from app.providers import opendart_corp_codes
from app.services import bounded_financial_acquisition as producer, vnext_public_capture
from app.services.company_profile_service import OpenDartCompanyProfileSource
from app.services.public_capture_storage import FileCaptureArchive
from app.services.stock_chart_kr_research import plan_kr_company_source, prepare_kr_company_research
from app.services.unified_source_policy import UnifiedSourcePolicy
from app.services.vnext_research_store import encoded

TICKER = "086450"
CORP_CODE = "00000001"
FILING = "20261113000001"
CAPTURE = "2026-11-15T10:00:00+09:00"


@pytest.fixture
def identity(tmp_path, monkeypatch):
    def make(**profile_changes):
        # TEST_ONLY. Neither this mock issuer nor its financial values describe Dongkook.
        root = tmp_path / "identity"
        archive = FileCaptureArchive(
            root, run_id="TEST_ONLY", started_at="2026-11-15T09:00:00+09:00",
            securities=[{"ticker": TICKER}], code_pins={}, enabled=True,
        )
        corp_zip = BytesIO()
        with ZipFile(corp_zip, "w") as zip_file:
            zip_file.writestr("CORPCODE.xml", (
                f"<result><list><corp_code>{CORP_CODE}</corp_code>"
                f"<corp_name>TEST_ONLY</corp_name><stock_code>{TICKER}</stock_code>"
                "<modify_date>20261101</modify_date></list></result>"
            ))
        profile = dict(status="000", corp_code=CORP_CODE, stock_code=TICKER,
                       corp_name="TEST_ONLY", corp_cls="K", induty_code="21210", acc_mt="12")
        profile.update(profile_changes)
        def wire(request):
            if request.url.path == "/api/corpCode.xml":
                return httpx.Response(200, content=corp_zip.getvalue())
            assert request.url.path == "/api/company.json" and request.url.params["corp_code"] == CORP_CODE
            return httpx.Response(200, json=profile)

        monkeypatch.setattr(opendart_corp_codes, "_cached_companies", None)
        monkeypatch.setattr(vnext_public_capture, "now", lambda: CAPTURE)
        requests = [
            vnext_public_capture.public_descriptor(httpx.Request(
                "GET", "https://opendart.fss.or.kr/api/" + path, params=params))
            for path, params in (("corpCode.xml", {}), ("company.json", {"corp_code": CORP_CODE}))
        ]
        captures = vnext_public_capture.PublicTransport(
            archive, "TEST_ONLY", inner=httpx.MockTransport(wire), interval=0,
            scope_plan=dict(limits={"OpenDART": 2}, requests=[{k: v for k, v in req.items() if k != "page"}
                                                               for req in requests]),
        )
        try:
            source = OpenDartCompanyProfileSource("never-a-real-key", transport=captures)
            asyncio.run(source.fetch_subject(ticker=TICKER, company_name="TEST_ONLY"))
        finally:
            captures.finish()
        return dict(ticker=TICKER, run_id="TEST_ONLY", identity_root=root,
                    identity_manifest_sha=archive.manifest_sha256, identity_seal_sha=archive.seal_captures(),
                    filing_cutoff="2026-11-15T09:46:20+09:00", analysis_as_of="2026-11-15T11:00:00+09:00",
                    policy=UnifiedSourcePolicy(frozenset({"opendart"})))

    return make


@pytest.fixture
def chart_receipt():
    path = os.getenv("TM_PLUGIN_07_RECEIPT_DIR")
    if path is None:
        pytest.skip("TM_PLUGIN_07_RECEIPT_DIR must point to the saved handoff")
    return dict(receipt_dir=Path(path), receipt="KR_086450_2026-11-11_nov11-evening.json")


def financial_capture(subject, directory, monkeypatch, *, filing_date="20261113", row_issuer=CORP_CODE):
    class FrozenTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat("2026-11-15T01:30:00+00:00").astimezone(tz)

    monkeypatch.setattr(producer, "datetime", FrozenTime)
    plan, _ = plan_kr_company_source(**subject)
    discovery = dict(status="000", total_page=1, list=[
        dict(corp_code=CORP_CODE, corp_name="TEST_ONLY", report_nm="분기보고서 (2026.09)",
             rcept_no=FILING, rcept_dt=filing_date),
    ])
    rows = [
        dict(corp_code=row_issuer, rcept_no=FILING, bsns_year="2026", reprt_code="11014",
             fs_div="CFS", sj_div="CIS", account_id=account, account_nm=label, account_detail="-",
             ord=str(ordinal), currency="KRW", thstrm_amount=value, frmtrm_q_amount=prior)
        for ordinal, (account, label, value, prior) in enumerate((
            ("ifrs-full_Revenue", "매출액", "100", "80"),
            ("dart_OperatingIncomeLoss", "영업이익", "22", "20"),
        ), start=1)
    ]

    def respond(request):
        if request.url.path.endswith("/list.json"):
            return httpx.Response(200, json=discovery)
        assert request.url.path.endswith("/fnlttSinglAcntAll.json")
        return httpx.Response(200, json=dict(status="000", list=rows if request.url.params["fs_div"] == "CFS" else []))

    directory.mkdir()
    reader = producer.BoundedReader(plan, directory, transport=httpx.MockTransport(respond))
    (directory / "acquisition.json").write_bytes(encoded(asyncio.run(producer.collect(reader))))
    return reader


def test_mock_official_sources_feed_original_dated_research(identity, chart_receipt, tmp_path, monkeypatch):
    subject = identity()
    financial_dir = tmp_path / "financial"
    reader = financial_capture(subject, financial_dir, monkeypatch)
    result = prepare_kr_company_research(financial_dir=financial_dir, **chart_receipt, **subject)
    assert reader.plan["maximum_HTTP_attempts"] == 6 and reader.attempts == 3
    assert result["security"]["exchange"] == "KOSDAQ" and result["security"]["company_name"] == "TEST_ONLY"
    assert result["official_profile"][0]["as_of"] == CAPTURE
    revenue = next(r for r in result["financial_fields"] if r["metric"] == "revenue")
    assert (revenue["period_end"], revenue["filing_date"], revenue["unit"], revenue["statement_basis"]) == (
        "2026-09-30", "2026-11-13", "KRW", "consolidated",
    )
    view = result["research_view"]
    assert view["ECONOMIC_REASONING_INPUT_READY"] and view["as_of"] == "2026-11-15T01:30:00+00:00"
    assert view["dated_price_structure"] is None
    prompt, evidence = result["model_input"]["prompt"].split("\nBOUND_RESEARCH_INPUT:\n")
    chart = json.loads(evidence)["reference_catalog"]["stock_chart"]["reference"]
    assert chart == result["technical_reference"]
    assert chart["source"]["bar_as_of_label"] == "2026-11-11" and chart["current_authority"] is False
    assert chart["code_decision"]["grade"] == "B" and chart["code_decision"]["scores"]["risk_score"] == 48
    assert "higher Stock risk_score means safer" in prompt and "do not establish independent confirmation" in prompt
    assert not result["technical_use"]["stock_scores_added"]
    assert not result["technical_use"]["stock_flow_counted_as_independent"]
    assert not result["technical_use"]["thesis_owned_technical_refs"]
    assert result["NO_SEND"] and not result["Strict_NATIVE_STAGE_READY"] and not result["model_executed"]


@pytest.mark.parametrize("profile_changes", [{"stock_code": "000000"}, {"corp_code": "00000002"}, {"corp_cls": "E"}])
def test_identity_does_not_infer_a_listing_or_transfer_an_issuer(identity, profile_changes):
    with pytest.raises(ValueError, match="opendart_profile_listing_or_issuer_mismatch"):
        plan_kr_company_source(**identity(**profile_changes))


def test_existing_policy_denial_precedes_source_use(identity):
    subject = identity()
    with pytest.raises(ValueError, match="source_provider_not_authorized"):
        plan_kr_company_source(**(subject | {"policy": UnifiedSourcePolicy(frozenset())}))


def test_post_cutoff_filing_is_denied_by_original_producer(identity, tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="DISCOVERY_DATE_WINDOW_MISMATCH"):
        financial_capture(identity(), tmp_path / "financial", monkeypatch, filing_date="20261116")


def test_another_issuer_statement_cannot_enter_model_inputs(identity, chart_receipt, tmp_path, monkeypatch):
    subject = identity()
    directory = tmp_path / "financial"
    financial_capture(subject, directory, monkeypatch, row_issuer="00000002")
    result = prepare_kr_company_research(financial_dir=directory, **chart_receipt, **subject)
    assert not result["financial_fields"] and result["model_input"] is None
    assert any(row["reason"] == "STATEMENT_RESPONSE_FILING_IDENTITY_MISMATCH"
               for row in result["financial_denials"])
