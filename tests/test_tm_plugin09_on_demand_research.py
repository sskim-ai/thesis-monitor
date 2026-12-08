from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
import json
import os
from pathlib import Path

import pytest
from sqlmodel import SQLModel, Session, create_engine, select

from app.config import get_settings
from app.models.company import Company
from app.models.security import SecurityMaster
from app.models.thesis import InvestmentThesis
from app.models.watchlist import WatchlistItem
from app.schemas.thesis import MonitoringItemCreate
from app.services.monitoring_service import register_monitoring_item
from app.services.on_demand_research import prepare_monitoring_application, prepare_research_request
from app.services.stock_chart_saved_research import read_pinned


@pytest.fixture(scope="module")
def evidence():
    return json.loads(Path(os.environ["TM_PLUGIN09_EVIDENCE"]).read_bytes())


@pytest.fixture(scope="module")
def cases(evidence):
    subjects = evidence["cases"]
    return {
        "086450": {**subjects["086450"], "catalog": read_pinned(evidence["catalog"])},
        "005930": {**subjects["005930"], "company_archive": evidence["archive"]},
        "MU": {**subjects["MU"], "company_archive": evidence["archive"]},
    }


def with_stock(evidence, ticker):
    return dict(stock_receipt_dir=evidence["stock_receipt_dir"], stock_receipt=evidence["stock"][ticker])


def test_reuses_c_bytes_judgments_and_exact_source_roles(cases):
    result = prepare_research_request(**cases["086450"])
    saved = result["saved_research"]
    model = saved["original_model"]
    assert result["status"] == "RESEARCH_RESULT_READY"
    assert saved["original_model_sha256"] == "6fe730f0e6ea0354cabce7d563e2bf357da431597168c17bbc2b05f65a2cb6e5"
    assert (model["overall"]["state"], model["newbuyer"]["state"], model["holder_virtual"]["state"],
            model["technical_price_structure"]["state"], model["valuation"]["state"]) == (
                "HOLD", "WAIT", "HOLDABLE", "MIXED", "MIXED")
    assert model["overall"]["confidence"] == "MEDIUM"
    assert len(model["citations"]) == 12
    assert {"2025-04-01/2025-06-30", "2026-04-01/2026-06-30"} <= {
        row["period"] for row in model["citations"]}
    assert {row["metric"]: row["value"] for row in saved["provider_ratios"]} == {"PER": 16.37, "PBR": 1.62}
    assert saved["research_valuation_v2"]["state"] == "ANALYSIS_ENABLED"
    assert saved["thesis_dated_sr"]["as_of"] == "2026-11-12"
    assert saved["stock"]["source"]["bar_as_of_label"] == "2026-11-11"
    assert result["target_price"] is None and result["official_completed_close"] is None
    assert result["technical_use"] == {"stock_scores_added": 0,
        "independent_overlapping_stock_flow_added": 0, "stock_bands_as_thesis_sr": False}
    assert result["NO_SEND"] and result["no_send_message"]


def test_samsung_original_data_without_stock_or_registration(cases):
    result = prepare_research_request(**cases["005930"], issuer_id="DART:00126380")
    assert result["status"] == "MODEL_NOT_RUN"
    assert result["identity"]["status"] == "IDENTITY_PENDING"
    assert "2150fecd289e205d81c5" in result["identity"]["canonical_security_ids"]
    assert result["sources"]["business"]["status"] == "MISSING_SOURCE"
    assert result["sources"]["financials"]["status"] == result["sources"]["thesis_sr"]["status"] == "AVAILABLE"
    assert result["sources"]["stock"]["status"] == "MISSING_SOURCE"
    assert result["monitoring_registration"] == "NOT_EXECUTED"
    assert result["model_input"]["output_schema"]["properties"]["ticker"]["const"] == "005930"
    assert {p["provider"] for p in result["execution_plan"]["source_requests"]} == {"OpenDART"}


def test_mu_original_data_and_separate_us_plan(cases):
    saved_input = prepare_research_request(**cases["MU"], issuer_id="CIK:0000723125")
    assert saved_input["status"] == "MODEL_NOT_RUN"
    assert saved_input["identity"]["canonical_security_ids"] == ["d2d9c866655e3dd91198"]
    assert all(saved_input["sources"][axis]["status"] == "AVAILABLE"
               for axis in ("financials", "business", "valuation", "ohlcv", "thesis_sr"))
    assert {row["original_fields"]["currency"] for row in saved_input["sources"]["financials"]["observations"]} == {"USD"}
    fresh_request = prepare_research_request(
        ticker="MU", market="us", exchange="NASDAQ", analysis_as_of=cases["MU"]["analysis_as_of"])
    assert fresh_request["status"] == "IDENTITY_PENDING"
    assert {p["provider"] for p in fresh_request["execution_plan"]["source_requests"]} == {
        "SEC", "Finnhub", "ohlcv-analyst"}


@pytest.mark.parametrize(("ticker", "kind"), [("086450", "SCREENING_SNAPSHOT"), ("MU", "USER_SYMBOL_QUERY")])
def test_preserves_both_stock_origins_as_independent_references(cases, evidence, ticker, kind):
    cutoff = cases["086450"]["analysis_as_of"]
    params = {**cases[ticker], "analysis_as_of": cutoff, **with_stock(evidence, ticker)}
    result = prepare_research_request(**params)
    slot = result["sources"]["stock"]
    original = json.loads((Path(evidence["stock_receipt_dir"]) / evidence["stock"][ticker]).read_bytes())
    assert slot["status"] == "AVAILABLE"
    assert slot["reference"]["contract_version"] == "SS_TO_TM_TECHNICAL_V1"
    assert slot["reference"]["origin"]["kind"] == kind
    assert slot["original_receipt"] == original
    assert slot["reference"]["code_decision"] == original["handoff"]["code_decision"]
    assert slot["reference"]["observations"] == original["handoff"]["observations"]
    assert not slot["reference"]["current_authority"]
    assert result["technical_use"]["stock_scores_added"] == 0
    assert result["technical_use"]["independent_overlapping_stock_flow_added"] == 0
    assert not result["technical_use"]["stock_bands_as_thesis_sr"]
    if kind == "USER_SYMBOL_QUERY":
        assert slot["reference"]["source"]["analysis_id"] == original["handoff"]["source"]["analysis_id"]
        assert result["status"] == "SOURCE_STALE"
        assert result["model_input"]["output_schema"]["properties"]["as_of"]["const"] == cutoff


def test_rejects_cutoff_venue_cross_market_and_issuer_conflicts(cases, evidence):
    with pytest.raises(ValueError, match="company_evidence_after_research_cutoff"):
        prepare_research_request(**{**cases["005930"], "analysis_as_of": "2026-11-05T00:00:00+00:00"})
    with pytest.raises(ValueError, match="stock_chart_generated_after_research_cutoff"):
        prepare_research_request(
            **{**cases["MU"], "analysis_as_of": "2026-11-12T10:59:00+00:00"}, **with_stock(evidence, "MU"))
    with pytest.raises(ValueError, match="company_reference_instrument_mismatch"):
        prepare_research_request(**cases["005930"], **with_stock(evidence, "MU"))
    with pytest.raises(ValueError, match="stock_exchange_mismatch"):
        prepare_research_request(**{**cases["MU"], "exchange": "NYSE",
            "analysis_as_of": cases["086450"]["analysis_as_of"]}, **with_stock(evidence, "MU"))
    with pytest.raises(ValueError, match="research_security_or_issuer_mismatch"):
        prepare_research_request(**cases["MU"], issuer_id="DART:00126380")


def test_missing_archive_subject_and_unknown_generation_are_explicit(cases):
    result = prepare_research_request(**{**cases["005930"], "ticker": "000000"})
    assert result["status"] == "MISSING_SOURCE"
    assert result["source_blocker"] == "COMPANY_SUBJECT_NOT_IN_ARCHIVE"
    assert result["model_input"] is None and result["saved_research"] is None
    exact = prepare_research_request(**cases["005930"], research_reference="OTHER_GENERATION")
    assert exact["source_blocker"] == "SAVED_RESEARCH_REFERENCE_NOT_FOUND"
    assert exact["model_input"] is None


def test_unauthorized_concurrent_requests_are_read_only_and_deterministic(cases):
    def request(_):
        return prepare_research_request(**cases["005930"], mode="EXECUTE_RESEARCH")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(request, range(2))
    assert first == second
    plan = first["execution_plan"]
    assert first["status"] == plan["status"] == "APPROVAL_REQUIRED"
    assert plan["actual_financial_http"] == plan["actual_model_invocations"] == 0
    assert not plan["provider_budget_proven"] and not plan["stock_collection_required"]
    assert plan["model_stages"] == ["BLIND", "ADJUDICATION"]
    assert plan["model_profile"]["retries"] == 0


def test_dongkook_registration_stays_unrequested_and_unchecked(cases):
    params = cases["086450"]
    payload = MonitoringItemCreate(ticker=params["ticker"], exchange=params["exchange"],
        company_name="동국제약", core_thesis=" ")
    result = prepare_monitoring_application(payload, catalog=params["catalog"])
    assert result["preview"]["status"] == "MISSING_INPUT"
    assert result["preview"]["duplicate_status"] == "NOT_CHECKED"
    assert result["writer_payload"] is None and result["monitoring_registration"] == "NOT_EXECUTED"
    assert not result["preview"]["database_modified"] and not result["preview"]["telegram_eligible"]


@pytest.fixture
def registration_fixture():
    payload = MonitoringItemCreate(ticker="ZZP0", company_name="Caller Name", exchange="NASDAQ",
                                   core_thesis="Monitor independently reported operating changes.",
                                   weaken_signals=["Second annual decline in reported margins"])
    security = SecurityMaster(ticker=payload.ticker, company_name="Fixture Issuer", country="US",
        exchange=payload.exchange, canonical_company_id="isolated-company", canonical_security_id="isolated-security",
        cik="0000999999", identity_provider="sec", identity_quality="verified")
    company = Company(ticker=payload.ticker, company_name=security.company_name, exchange=security.exchange)
    return payload, {"security": security, "company": company, "duplicate_check": True}


def test_missing_thesis_and_conditions_block_writer_even_when_requested(registration_fixture):
    payload, records = registration_fixture
    payload = payload.model_copy(update={"core_thesis": " ", "weaken_signals": []})
    result = prepare_monitoring_application(payload, registration_requested=True, records=records)
    assert result["preview"]["status"] == "MISSING_INPUT"
    assert set(result["preview"]["missing"]) == {"USER_MONITORING_THESIS", "USER_MONITORING_TRIGGER"}
    assert result["writer_payload"] is None
    conflicting = payload.model_copy(update={"exchange": "NYSE"})
    result = prepare_monitoring_application(conflicting, registration_requested=True, records=records)
    assert result["preview"]["status"] == "IDENTITY_BLOCKED"


def test_isolated_official_writer_pending_and_duplicate_blocked(registration_fixture, tmp_path, monkeypatch):
    payload, records = registration_fixture
    monkeypatch.setattr(get_settings(), "data_dir", str(tmp_path))
    engine = create_engine("sqlite://")
    try:
        SQLModel.metadata.create_all(engine)
        with Session(engine) as session:
            session.add(records["security"])
            session.add(records["company"])
            session.commit()
            session.refresh(records["security"])
            session.refresh(records["company"])
            assert session.exec(select(WatchlistItem)).all() == []
            pending = prepare_monitoring_application(payload, registration_requested=True, records=records)
            assert pending["preview"]["status"] == "ELIGIBLE_FOR_REQUEST"
            assert pending["writer_status"] == "APPROVAL_REQUIRED" and session.exec(select(WatchlistItem)).all() == []
            assert pending["writer_payload"]["company_name"] == records["company"].company_name
            written = register_monitoring_item(session, MonitoringItemCreate.model_validate(pending["writer_payload"]))
            assert written.thesis.version == 1
            assert written.onboarding_state == "PENDING_ONBOARDING"
            assert not written.active and not written.production_eligible
            [item] = session.exec(select(WatchlistItem)).all()
            [thesis] = session.exec(select(InvestmentThesis)).all()
            session.refresh(records["security"])
            session.refresh(records["company"])
            assert item.monitoring_requested and (tmp_path / "theses" / f"{item.ticker}.json").is_file()
            duplicate = prepare_monitoring_application(payload, registration_requested=True,
                records={**records, "item": item, "thesis": thesis}, cutoff=datetime.now(UTC))
            assert duplicate["preview"]["status"] == "ALREADY_REGISTERED"
            assert duplicate["writer_payload"] is None
            assert not duplicate["preview"]["canonical_read_only_checks"]["active"]
            assert len(session.exec(select(InvestmentThesis)).all()) == 1
    finally:
        engine.dispose()


def test_already_active_remains_duplicate_before_and_after_first_eligible_session(registration_fixture):
    payload, records = registration_fixture
    cutoff = datetime(2026, 11, 16, 10, tzinfo=UTC)
    item = WatchlistItem(ticker=payload.ticker, company_name=records["company"].company_name,
        exchange=payload.exchange, active=True, monitoring_requested=True, onboarding_state="ACTIVE",
        production_eligible=True, activated_at=cutoff - timedelta(days=1), created_at=cutoff - timedelta(days=2),
        first_eligible_session=date(2026, 11, 17))
    for instant, first_reached in [(cutoff, False), (cutoff + timedelta(days=1), True)]:
        result = prepare_monitoring_application(payload, registration_requested=True,
            records={**records, "item": item}, cutoff=instant)
        preview = result["preview"]
        assert preview["status"] == "ALREADY_REGISTERED" and result["writer_payload"] is None
        assert preview["canonical_read_only_checks"]["first_session_reached"] is first_reached
        assert not preview["ACTIVE_changed"] and not preview["telegram_eligible"]
