from copy import deepcopy

import pytest

from app.services.sr_no_send_message import compose_accepted_support, compose_dated_reference
from scripts.sr_consumer_closure import summarize
from test_common_sr_render import accepted_timing


SESSION = "2026-11-12"
TICKER = "777777"


def baseline(timing="UNRESOLVED"):
    return f"회사({TICKER})\n판단 기준일: {SESSION}\n\n진입 시점: {timing}\n\n현재 가격 구조\n현재가: 보존\n\n사업"


@pytest.fixture
def dated():
    observed_at = "2026-11-15T12:00:00+09:00"
    anchor = "v3-pivot:fixture"
    zone = dict(fact_ref="v3-zone:fixture", currency="KRW", raw_low="10000", raw_high="10500",
        display="약 1만~1.1만원", source_timeframe="weekly", proximity_tier="NEAR",
        active_relevance="ACTIVE_NEAR", source_refs=[anchor], price_anchor_refs=[anchor], as_of=observed_at,
        scope="DATED_TECHNICAL_ONLY", current_price_qualified=False, security_basis=f"KR:{TICKER}",
        adjustment_basis="provider_adjusted_price_v1", chart_basis_session=SESSION, semantic_type="NEAR_SUPPORT")
    section = f"{SESSION} 차트 기준 참고 지지/저항\n• 가까운 지지: 약 1만~1.1만원 · 주봉"
    return dict(ticker=TICKER, chart_session=SESSION, origin_at=observed_at, basis_close=12000,
        completed=dict(daily=100, weekly=80), section=section, bindings=[zone])


def test_accepted_row_extends_only_the_original_price_section(accepted_timing):
    packet, base, timing, _, _ = accepted_timing
    original = baseline("WAIT_FOR_ZONE")
    accepted = base.accepted_calibration
    text, row = compose_accepted_support(original, packet=packet, source=base.source_stock,
        entries=accepted.entries, tactical_choice=accepted.decision["tactical_choice"], timing=timing)
    assert text.replace("\n"+row.text, "", 1) == original
    assert f"현재가: 보존\n{row.text}\n\n사업" in text


def test_accepted_copy_rejects_unaccepted_choice_even_with_numeric_registry(accepted_timing):
    packet, base, timing, _, _ = accepted_timing
    with pytest.raises(ValueError, match="accepted_numeric_registry_unqualified"):
        compose_accepted_support(baseline("WAIT_FOR_ZONE"), packet=packet, source=base.source_stock,
            entries=base.accepted_calibration.entries, tactical_choice="different-candidate", timing=timing)


def test_dated_reference_is_independent_and_audit_preserves_original_blanks(dated):
    original = baseline()
    text = compose_dated_reference(original, **dated)
    assert text.replace("\n\n"+dated["section"], "", 1) == original
    receipt = summarize(original, text, ticker=TICKER, mode="DATED", timing="UNRESOLVED",
                        new_rows=dated["section"].splitlines(), block=None, proof={})
    assert receipt["existing_price_lines_preserved"] and receipt["NO_SEND"]
    assert receipt["accepted_timing"] == "UNRESOLVED"


@pytest.mark.parametrize("field,value", [
    ("security_basis", "KR:888888"), ("chart_basis_session", "2026-11-11"),
    ("adjustment_basis", "unadjusted"), ("current_price_qualified", True),
])
def test_dated_consumer_rejects_drift_of_qualified_fields(dated, field, value):
    dated["bindings"][0][field] = value
    with pytest.raises(ValueError, match="dated_binding_unqualified"):
        compose_dated_reference(baseline(), **dated)


def test_stock_bb_anchor_and_uncompleted_timeframe_are_denied(dated):
    bad = deepcopy(dated)
    bad["bindings"][0].update(source_refs=["stock-chart:bb"], price_anchor_refs=["stock-chart:bb"])
    with pytest.raises(ValueError, match="dated_binding_unqualified"):
        compose_dated_reference(baseline(), **bad)
    dated["completed"]["weekly"] = 0
    with pytest.raises(ValueError, match="dated_binding_unqualified"):
        compose_dated_reference(baseline(), **dated)


def test_agreed_but_forged_display_does_not_match_original_raw_bounds(dated):
    dated["section"] = dated["section"].replace("약 1만~1.1만원", "약 100만~110만원")
    dated["bindings"][0]["display"] = "약 100만~110만원"
    with pytest.raises(ValueError, match="display_not_bound_to_raw"):
        compose_dated_reference(baseline(), **dated)


def test_existing_company_reference_is_idempotent_and_duplicate_is_rejected(dated):
    original = f"# 회사({TICKER}) · 미발송 연구\n\n## 가격 구조\n\n{dated['section']}\n\n관찰"
    assert compose_dated_reference(original, embedded_research=True, **dated) == original
    with pytest.raises(ValueError, match="embedded_reference_not_exact"):
        compose_dated_reference(original+"\n\n"+dated["section"], embedded_research=True, **dated)


def test_overflow_refuses_to_truncate_the_original(dated):
    original = baseline()+("🚀"*2050)
    assert len(original) < 4096
    with pytest.raises(ValueError, match="telegram_length_exceeded"):
        compose_dated_reference(original, **dated)
