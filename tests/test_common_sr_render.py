from copy import deepcopy
from types import SimpleNamespace as Data

import pytest

from app.services.dated_multiframe_research import project_research_sr, render_research_sr
from app.services.detailed_stock_message_v2 import _selected_support_row
from app.services.kr_price_structure_selective_rollout_service import build_kr_price_structure_rollout_decision
from app.services.unified_snapshot_contract import digest


@pytest.fixture
def accepted_timing():
    ticker = "777777"
    session = "2026-11-12"
    fact_id = "chart:structure:nearest_supports:1"
    ref = "canonical:" + fact_id
    fact = dict(fact_id=fact_id, fact_type="chart_support_zone", as_of_date=session, ticker=ticker,
                source="deterministic_ohlcv_structure",
                fields=dict(currency="KRW", timeframe="daily", zone_low=11000, zone_high=11500))
    refs = [Data(ref_id=ref, label="chart_support_zone", as_of=session,
        source_ref="stock.fact_catalog." + fact_id, source_time=Data(
            subject_ticker=ticker, canonical_fact_sha256=digest(fact)))]
    registry = [
        dict(fact_id=fact_id, field_path="fields." + field, value=fact["fields"][field],
             registered=True, prose_allowed=True, unit="KRW")
        for field in ("zone_low", "zone_high")
    ]
    frame = dict(quality="available", price_basis="adjusted", as_of_date=session, candle=dict(close=13000))
    price = dict(as_of_date=session, current_price=13000, price_basis="adjusted_close", currency="KRW")
    stock = dict(ticker=ticker, fact_catalog=[fact], numeric_registry=registry,
                 current_price_context=price, chart_context=dict(timeframes=dict(daily=frame)))
    source = dict(packet=dict(stocks=[stock], source_time_domains=dict(run_id="frozen-run")),
        fresh_run_id="frozen-run", source_graph={fact_id:dict(ticker=ticker, fact_sha256=digest(fact))})
    accepted = Data(entries=dict(tactical_watch_basis=[ref], tactical_watch_status="RESOLVED",
        tactical_currency="KRW", tactical_watch_low=11000, tactical_watch_high=11500),
        decision=dict(tactical_choice="tactical:stored"))
    base = Data(accepted_calibration=accepted, valuation=Data(security_id="security-fixture"), source_stock=source)
    timing = dict(state="WAIT_FOR_ZONE", reason="EXACT_SELECTED_ZONE_RELATION",
        selected="tactical:stored", evidence_refs=[ref, "canonical:price:current"])
    packet = Data(ticker=ticker, market="kr", assessment_date=session, evidence=refs)
    return packet, base, timing, frame, registry


def test_accepted_wait_selected_range_is_read_from_registered_values(accepted_timing):
    packet, base, timing, _, _ = accepted_timing
    before = deepcopy((base.source_stock, base.accepted_calibration.decision, timing))
    result = _selected_support_row(packet, base, timing, "security-fixture")
    assert result.text == "진입 관찰 지지 구간(2026-11-12 일봉·조정봉): 11,000원–11,500원"
    assert len(result.numeric_registry_keys) == 2
    assert before == (base.source_stock, base.accepted_calibration.decision, timing)


def test_unresolved_does_not_render_even_when_numbers_exist(accepted_timing):
    packet, base, timing, _, _ = accepted_timing
    assert _selected_support_row(packet, base, timing | {"state":"UNRESOLVED"}, "security-fixture") is None


@pytest.mark.parametrize("column,value", [("price_basis","unadjusted"), ("as_of_date","2026-11-11")])
def test_timing_display_rejects_date_or_adjustment_conflict(accepted_timing, column, value):
    packet, base, timing, frame, _ = accepted_timing
    frame[column] = value
    assert _selected_support_row(packet, base, timing, "security-fixture") is None


def test_cross_security_cannot_use_the_existing_numeric_registry(accepted_timing):
    packet, base, timing, _, _ = accepted_timing
    assert _selected_support_row(packet, base, timing, "other-security") is None
    packet.evidence[0].source_time.subject_ticker = "888888"
    assert _selected_support_row(packet, base, timing, "security-fixture") is None


def test_one_missing_registry_binding_suppresses_both_prices(accepted_timing):
    packet, base, timing, _, registry = accepted_timing
    registry.pop()
    assert _selected_support_row(packet, base, timing, "security-fixture") is None


@pytest.fixture
def dated_context():
    ticker = "777777"
    cutoff = "2026-11-15T03:30:00+00:00"
    session = "2026-11-12"
    zone = dict(ticker=ticker, zone_id="v3:fixture", raw_low="10100", raw_high="10200", currency="KRW",
        source_timeframe="weekly", source_timeframes=["weekly"], source_refs=["v3-pivot:fixture"],
        price_anchor_refs=["v3-pivot:fixture"], current_role="SUPPORT", proximity_tier="NEAR",
        active_relevance="ACTIVE_NEAR", display="10,100~10,200원", as_of=cutoff)
    return dict(ticker=ticker, market="KR", currency="KRW", security_basis="KR:"+ticker,
        adjustment_basis="provider_adjusted_price_v1", technical_source_scope="DATED_TECHNICAL_ANALYSIS",
        native_current_price_qualified=False, current_quote=None, as_of=cutoff, structure_basis_session=session,
        current_price="10500", native_dated_source=dict(source_hash="a"*64),
        coverage=dict(daily=dict(status="PASS", completed_count=90, actual_end_date=session)),
        summary=dict(nearest_support=dict(zone=zone)))


def test_dated_unregistered_view_uses_common_renderer_while_rollout_is_disabled(dated_context):
    context = dated_context
    original = build_kr_price_structure_rollout_decision(context, ticker=context["ticker"],
        monitored_subject=False, enabled=False)
    assert original.section is None
    assert "kr_price_structure_rollout_disabled" in original.denial_reasons
    research, status = render_research_sr(context, ticker=context["ticker"])
    assert status == "ELIGIBLE_SR_ONLY"
    assert research.section.splitlines() == [
        "2026-11-12 차트 기준 참고 지지/저항", "• 가까운 지지: 10,100~10,200원 · 주봉"]
    assert all(row["current_price_qualified"] is False for row in research.numeric_bindings)
    assert "현재가" not in research.section


def test_intentionally_omitted_structural_zone_cannot_be_recovered_by_renderer(dated_context):
    zone = dated_context["summary"]["nearest_support"]["zone"]
    zone.update(proximity_tier="OUT_OF_ACTIVE_RANGE", active_relevance="RETIRED_OR_LOW_RELEVANCE")
    assert render_research_sr(dated_context, ticker=dated_context["ticker"]) == (None, "SR_ZONE_NOT_USER_VISIBLE")


def test_dated_research_never_renders_stock_bollinger_as_structural(dated_context):
    original = dated_context["summary"].pop("nearest_support")["zone"]
    dated_context["summary"]["dynamic_bollinger_support"] = original
    assert render_research_sr(dated_context, ticker=dated_context["ticker"]) == (None, "SR_ZONE_MISSING")


def test_dated_research_refuses_wrong_zone_identity_or_date(dated_context):
    ticker = dated_context["ticker"]
    dated_context["summary"]["nearest_support"]["zone"]["ticker"] = "888888"
    assert render_research_sr(dated_context, ticker=ticker) == (None, "NUMERIC_BINDING_MISSING")
    dated_context["coverage"]["daily"]["actual_end_date"] = "2026-11-13"
    assert render_research_sr(dated_context, ticker=ticker)[0] is None


def test_dated_research_requires_completed_daily_for_its_anchor():
    native = Data(periods={"daily": Data(completed_as_of=None)})
    assert project_research_sr(native, observed_at=None) == ({}, None, "BAR_COMPLETION_NOT_PROVEN")
