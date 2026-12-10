"""Consumer-scoped Native use without changing provider bars or formulas."""
from copy import deepcopy
from datetime import date

import pytest

from app.services.provider_native_technical import (
    DEPENDENCY_SCOPE, FORMULA_VERSION, INDICATORS, build_owned_provider_native_view,
)
from app.services.ohlcv_provider_integrity_service import inspect_normalized_ohlcv_rows
from app.services.unified_snapshot_contract import digest


def source_case():
    rows = [dict(date="2026-09-21", open=100., high=110., low=90., close=102., volume=10., bar_state="COMPLETE"),
            dict(date="2026-09-22", open=101., high=111., low=91., close=103., volume=11., bar_state="COMPLETE")]
    values = {field: 13.125 + n for n, field in enumerate(INDICATORS)}
    artifact = dict(contract="provider-native-stock-indicators-v1", provider="ohlcv_analyst",
        indicator_schema=FORMULA_VERSION, status="AVAILABLE", calculation_row_count=2,
        rows=[dict(date=row["date"], indicators=deepcopy(values)) for row in rows])
    return rows, artifact, values


def project(rows, artifact, *, market="us", scope=DEPENDENCY_SCOPE):
    return build_owned_provider_native_view(ticker="SYNTHETIC", market=market,
        periods={"daily": rows}, native_indicators={"daily": artifact}, cutoff=date(2026, 9, 22),
        native_dependency_scope=scope)


@pytest.mark.parametrize("market", ["kr", "us"])
@pytest.mark.parametrize("bad_open", [120., 80.])
def test_open_only_anomaly_keeps_owned_close_volume_indicators_and_source_fault(market, bad_open):
    rows, artifact, values = source_case()
    rows[0]["open"] = bad_open
    before = deepcopy((rows, artifact))
    legacy = project(rows, artifact, market=market, scope=None)
    current = project(rows, artifact, market=market)
    assert legacy.periods["daily"].status == "INVALID"
    assert current.periods["daily"].status == "AVAILABLE"
    assert current.periods["daily"].indicators == values
    assert "NATIVE_SOURCE_UNUSED_OPEN_RELATION_ANOMALY_PRESERVED" in current.periods["daily"].reasons
    assert not inspect_normalized_ohlcv_rows(rows, timeframe="daily").valid
    assert not current.current_price_qualified and not current.strict_ready
    assert (rows, artifact) == before
    current.verify()


@pytest.mark.parametrize("change", ["close", "volume", "order", "unknown_schema", "mixed"])
def test_close_volume_structural_unknown_and_mixed_faults_remain_denied(change):
    rows, artifact, _ = source_case()
    rows[0]["open"] = 120.
    if change == "close": rows[0]["close"] = 130.
    elif change == "volume": rows[0]["volume"] = -1.
    elif change == "order": rows.reverse()
    elif change == "unknown_schema": artifact["indicator_schema"] = "unknown-native-schema"
    elif change == "mixed": rows[0]["high"] = 80.
    result = project(rows, artifact).periods["daily"]
    assert result.status == "INVALID"
    assert all(value is None for value in result.indicators.values())
    assert "NATIVE_INDICATOR_SOURCE_ROWS_INVALID" in result.reasons


def test_missing_scope_retains_legacy_projection_and_unknown_scope_fails():
    rows, artifact, _ = source_case()
    expected = project(rows, artifact, scope=None).model_dump(mode="json")
    unmarked = build_owned_provider_native_view(ticker="SYNTHETIC", market="us",
        periods={"daily": rows}, native_indicators={"daily": artifact}, cutoff=date(2026, 9, 22))
    assert unmarked.model_dump(mode="json") == expected
    with pytest.raises(ValueError, match="native_dependency_scope_unknown"):
        project(rows, artifact, scope="future-or-untrusted")


def test_completed_native_periods_do_not_acquire_current_price_or_entry_permission(tmp_path, monkeypatch):
    from tests.test_c58_native_source import forbid_tm_indicators
    from tests.test_c56_source_numeric import _bars
    from app.services.kiwoom_completed_close_owner import materialize_price_context
    from app.services.unified_stock_owner import _technical
    roles = _bars("us", "2026-09-23")
    native = {timeframe: dict(contract="provider-native-stock-indicators-v1",
        provider="ohlcv_analyst", indicator_schema=FORMULA_VERSION, status="AVAILABLE",
        calculation_row_count=len(roles["adjusted_" + timeframe]),
        rows=[dict(date=row["date"], indicators={field: 13.125 + n for n, field in enumerate(INDICATORS)})
              for row in roles["adjusted_" + timeframe][-30:]])
        for timeframe in ("daily", "weekly", "monthly")}
    common = dict(roles=roles, ticker="SYNTHETIC", market="us",
        cutoff=date(2026, 9, 23), observed_at="2026-09-23T22:00:00+00:00", native_indicators=native)
    before = digest(roles)
    forbid_tm_indicators(monkeypatch)
    legacy = materialize_price_context(current_price=None, projection_ref="synthetic-unavailable",
        compatibility={"status":"UNPROVEN", "technical_target_injection_allowed":False}, **common)
    scoped = materialize_price_context(current_price=None, projection_ref="synthetic-unavailable",
        compatibility={"status":"UNPROVEN", "technical_target_injection_allowed":False},
        native_dependency_scope=DEPENDENCY_SCOPE, **common)
    assert not any(q["usable_for_current_reasoning"] for q in legacy["native_technical_context"]["quality"].values())
    assert "native_dependency_scope" not in legacy
    assert scoped["current_price"] is None and not scoped["current_price_eligible"]
    assert not scoped["technical_compatibility"]["technical_target_injection_allowed"]
    quality = scoped["native_technical_context"]["quality"]
    assert not quality["D"]["usable_for_current_reasoning"]
    assert quality["W"]["usable_for_current_reasoning"] and quality["M"]["usable_for_current_reasoning"]
    assert all(not consumer["eligible"] for consumers in scoped["role_consumer_matrix"].values()
        for consumer in consumers if not consumer.get("native_indicators"))
    assert scoped["native_technical_denial_timeframes"] == ["daily"]
    verified, _ = _technical(scoped, roles, **{key: value for key, value in common.items() if key != "roles"})
    assert verified.model_dump(mode="json") == scoped["native_technical_context"]
    assert digest(roles) == before


def test_scoped_period_selection_preserves_last_completed_only_and_rejects_stale_or_same_target():
    from app.services.kiwoom_completed_close_owner import historical_only_roles
    from tests.test_c56_source_numeric import _bars
    roles = _bars("us", "2026-09-23")
    common = dict(cutoff=date(2026, 9, 23), observed_at="2026-09-23T22:00:00+00:00",
                  native_dependency_scope=DEPENDENCY_SCOPE, market="us")
    # Provider returned completed W/M only: do not drop its last eligible row.
    roles["adjusted_weekly"] = [r for r in roles["adjusted_weekly"] if r["date"] < "2026-09-21"]
    roles["adjusted_monthly"] = [r for r in roles["adjusted_monthly"] if r["date"] < "2026-09-01"]
    before = deepcopy(roles)
    selected = historical_only_roles(roles, **common)
    assert selected["adjusted_weekly"][-1] == roles["adjusted_weekly"][-1]
    assert selected["adjusted_monthly"][-1] == roles["adjusted_monthly"][-1]
    # Missing latest completed periods cannot promote older history to current.
    stale = deepcopy(roles)
    stale["adjusted_weekly"].pop(); stale["adjusted_monthly"].pop()
    denied = historical_only_roles(stale, **common)
    assert denied["adjusted_weekly"] == denied["adjusted_monthly"] == []
    # Friday's same-target W bar has the same unqualified current-price source.
    friday = _bars("us", "2026-09-25")
    end = historical_only_roles(friday, cutoff=date(2026, 9, 25),
        observed_at="2026-09-25T22:00:00+00:00", native_dependency_scope=DEPENDENCY_SCOPE)
    assert end["adjusted_weekly"] == []
    assert end["adjusted_monthly"]
    legacy_friday = historical_only_roles(friday, cutoff=date(2026, 9, 25))
    assert end['unadjusted_weekly_valuation'] == legacy_friday['unadjusted_weekly_valuation']
    assert end['unadjusted_weekly_valuation']
    assert roles == before


def test_scoped_independent_period_does_not_hide_bad_completed_native_dependency():
    from app.services.kiwoom_completed_close_owner import materialize_price_context
    from tests.test_c56_source_numeric import _bars
    roles = _bars("us", "2026-09-23")
    # Bad close belongs to an old completed month, not the excluded live month.
    roles["adjusted_monthly"][-3]["close"] = -1.
    native = {tf: dict(contract="provider-native-stock-indicators-v1", provider="ohlcv_analyst",
        indicator_schema=FORMULA_VERSION, status="AVAILABLE", calculation_row_count=len(roles["adjusted_" + tf]),
        rows=[dict(date=row["date"], indicators={field: 1.25 for field in INDICATORS})
              for row in roles["adjusted_" + tf][-30:]]) for tf in ("daily", "weekly", "monthly")}
    result = materialize_price_context(current_price=None, projection_ref="synthetic-unavailable",
        compatibility={"status":"UNPROVEN", "technical_target_injection_allowed":False},
        roles=roles, ticker="SYNTHETIC", market="us", cutoff=date(2026, 9, 23),
        observed_at="2026-09-23T22:00:00+00:00", native_indicators=native,
        native_dependency_scope=DEPENDENCY_SCOPE)
    quality = result["native_technical_context"]["quality"]
    assert quality["W"]["usable_for_current_reasoning"]
    assert not quality["M"]["usable_for_current_reasoning"]
    assert result["native_technical_context"]["native_view"]["periods"]["monthly"]["status"] == "INVALID"
    assert result["current_price"] is None
