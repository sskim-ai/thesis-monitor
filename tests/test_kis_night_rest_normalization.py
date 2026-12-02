from copy import deepcopy
from datetime import date, datetime, timedelta
from io import BytesIO
from zipfile import ZipFile

import pytest

from app.services.kis_night_rest import (
    KIS_NIGHT_PROVIDER,
    KisNightContract,
    build_kis_observation,
    kis_delivery_expiry,
    normalize_kis_period,
    select_kis_contracts,
    verified_kis_comparison,
    verified_kis_day_comparison,
    verified_kis_night_comparison,
    verified_kis_observation,
)
from app.services.night_futures import (
    night_futures_context_row,
    night_futures_timeframe_facts,
    render_night_futures,
    summarize_night_futures,
)
from app.services.night_futures_session_mapping_service import (
    KST,
    kis_night_session_for_raw_date,
    map_latest_completed_kis_night_session,
    map_latest_completed_krx_night_session,
)


CUTOFF = datetime(2026, 12, 2, 7, 45, tzinfo=KST)
CODES = {"KOSPI200": ("A01612", "KR4A016C0004"), "KOSDAQ150": ("A06612", "KR4A066C0003")}


def _contract(product="KOSPI200"):
    code, isin = CODES[product]
    return KisNightContract(product, code, isin, "202612", date(2026, 12, 10), None)


def _payload(contract, day="20261201"):
    return {
        "rt_cd": "0",
        "output1": {"futs_shrn_iscd": contract.code},
        "output2": [{"stck_bsop_date": day, "futs_oprc": "821.75", "futs_hgpr": "840.75",
                     "futs_lwpr": "820.30", "futs_prpr": "840.05", "acml_vol": "26314"}],
    }


def _norm(payload, contract, *, period="D", cutoff=CUTOFF, received=None):
    session = map_latest_completed_krx_night_session(cutoff)
    return normalize_kis_period(
        payload, contract=contract, period=period, session=session, cutoff=cutoff,
        sent_at=cutoff - timedelta(minutes=1), received_at=received or cutoff,
        source_sha256="f" * 64, source_ref=f"synthetic:{period}", evidence="SYNTHETIC",
    )


def _observation(day_reference=None, *, legacy=False):
    contract = _contract()
    session = map_latest_completed_krx_night_session(CUTOFF)
    payloads = {"D": _payload(contract), "W": _payload(contract, "20261130"), "M": _payload(contract)}
    periods = {key: _norm(payload, contract, period=key) for key, payload in payloads.items()}
    return build_kis_observation(contract, session, periods, day_reference=day_reference, legacy=legacy)


def test_unproved_special_hours_do_not_create_a_normal_session_or_remove_newer_daily():
    saturday = datetime(2026, 1, 3, 7, 45, tzinfo=KST)
    assert map_latest_completed_krx_night_session(saturday).ui_session_start_date == date(2026, 1, 2)
    assert map_latest_completed_kis_night_session(saturday) is None
    cutoff = datetime(2026, 1, 6, 7, 45, tzinfo=KST)
    contract = _contract()
    payload = _payload(contract, "20260105")
    payload["output2"].append(_payload(contract, "20260102")["output2"][0])
    today, special = _norm(payload, contract, cutoff=cutoff)["rows"]
    assert today["status"] == "COMPLETE"
    assert special["provider_raw_date"] == "2026-01-02"
    assert special["status"] == "SESSION_CLOCK_UNVERIFIED"
    assert special["session_start_at"] is None and special["session_end_at"] is None


def test_distinguishes_kis_raw_krx_end_and_qualifies_latest_close_without_day():
    row = _observation()
    summary = summarize_night_futures({"observations": [row]})
    assert verified_kis_observation(row)
    assert row["provider_raw_bas_dd"] == "2026-12-01"
    assert row["session_date"] == "2026-12-02"
    assert row["session_start_at"] == "2026-12-01T18:00:00+09:00"
    assert row["session_end_at"] == "2026-12-02T06:00:00+09:00"
    assert row["provider"] == KIS_NIGHT_PROVIDER and row["change_pct"] is None
    assert row["night_periods"]["D"]["status"] == "COMPLETE"
    assert row["night_periods"]["W"]["status"] == row["night_periods"]["M"]["status"] == "IN_PROGRESS"
    item, = summary.items
    assert night_futures_context_row(item)["field_path"] == "fields.value"
    facts = night_futures_timeframe_facts(item)
    assert [fact["fields"]["state"] for fact in facts] == ["CURRENT_OBSERVATION", "PERIOD_REFERENCE", "PERIOD_REFERENCE"]
    assert all(fact["fields"]["unit"] == "INDEX_POINTS" for fact in facts)
    assert "840.05pt" in render_night_futures(summary)
    assert row['comparison_reason'] == 'SAME_CONTRACT_PREVIOUS_NIGHT_CLOSE_UNAVAILABLE'


def _day_reference():
    contract = _contract()
    return {"kind": "DAY_CLOSE", "status": "QUALIFIED", "source_session": "DAY", "provider": "krx_night_futures",
            "product": contract.product, "contract_code": contract.code, "isin": contract.isin, "date": "2026-12-01",
            "source_ref": "synthetic:day", "source_sha256": "e" * 64, "evidence": "SYNTHETIC", "price": "830.00",
            "received_at": "2026-12-01T16:30:00+09:00",
            "raw": {"ISU_CD": contract.isin, "MKT_NM": "정규", "BAS_DD": "20261201", "TDD_CLSPRC": "830.00"}}


def test_only_qualified_day_row_becomes_comparison_and_tampering_retains_close():
    row = _observation(_day_reference(), legacy=True)
    assert verified_kis_day_comparison(row)
    assert row["change_pct"] == pytest.approx((840.05 / 830 - 1) * 100)
    assert night_futures_context_row(summarize_night_futures({"observations": [row]}).items[0])[
        "field_path"] == "fields.change_pct"
    altered = {**row, "change_pct": (840.05 / 813.90 - 1) * 100}
    assert not verified_kis_day_comparison(altered)
    item, = summarize_night_futures({"observations": [altered]}).items
    assert item.value == 840.05 and item.change_pct is None


@pytest.mark.parametrize(("field", "value"), [
    ("provider", "kis"), ("isin", "KR4A066C0003"), ("price", "813.90"),
    ("raw", {"BAS_DD": "20261201", "SETL_PRC": "830.00", "ISU_CD": CODES["KOSPI200"][1]}),
    ("received_at", "2026-12-02T08:52:00+09:00"),
])
def test_day_receipt_mismatch_only_withholds_change(field, value):
    row = _observation({**_day_reference(), field: value}, legacy=True)
    assert verified_kis_observation(row)
    assert row["change_pct"] is None and row["comparison_reason"] != "DAY_CLOSE_VERIFIED"


def _older_row(day, price):
    return {"stck_bsop_date": day, "futs_oprc": price, "futs_hgpr": price, "futs_lwpr": price,
            "futs_prpr": price, "acml_vol": "26314"}


def test_previous_night_uses_adjacent_raw_daily_row_and_does_not_reuse_krx_day():
    contract = _contract()
    payload = _payload(contract)
    payload["output2"] = [_older_row("20261127", "760.05"), *payload["output2"],
                          _older_row("20261130", "813.90")]
    row = build_kis_observation(contract, map_latest_completed_kis_night_session(CUTOFF),
                                {"D": _norm(payload, contract)}, day_reference=_day_reference())
    assert verified_kis_night_comparison(row) and verified_kis_comparison(row)
    assert not verified_kis_day_comparison(row)
    assert row["reference_session"] == "NIGHT"
    proof = row["reference_night_proof"]
    assert proof["provider_raw_date"] == "2026-11-30"
    assert proof["session_start_at"] == "2026-11-30T18:00:00+09:00"
    assert proof["session_end_at"] == "2026-12-01T06:00:00+09:00"
    assert row["reference_price"] == 813.9 and row["reference_date"] == "2026-12-01"
    assert round(row["change_pct"], 2) == 3.21
    altered = deepcopy(row)
    altered["reference_night_proof"]["price"] = 830
    assert not verified_kis_night_comparison(altered) and verified_kis_observation(altered)


@pytest.mark.parametrize("gap", ["missing", "bad_tick", "other_contract", "duplicate"])
def test_bad_or_missing_immediate_night_does_not_use_older_row_or_discard_close(gap):
    contract = _contract()
    payload = _payload(contract)
    payload["output2"].append(_older_row("20261127", "760.05"))
    prior = _older_row("20261130", "813.90")
    if gap == "bad_tick":
        payload["output2"].append(dict(prior, futs_prpr="813.91"))
    if gap == "other_contract":
        payload["output2"].append(dict(prior, futs_shrn_iscd="A06612"))
    if gap == "duplicate":
        payload["output2"].extend((prior, dict(prior, futs_prpr="813.95")))
    row = build_kis_observation(contract, map_latest_completed_kis_night_session(CUTOFF),
                                {"D": _norm(payload, contract)})
    assert verified_kis_observation(row) and not verified_kis_comparison(row)
    assert row["value"] == 840.05 and row["change_pct"] is None


def test_previous_night_calendar_spans_weekend_but_keeps_actual_completion_date():
    at = CUTOFF - timedelta(days=1)
    contract = _contract()
    payload = _payload(contract, "20261130")
    payload["output2"].append(_older_row("20261127", "760.05"))
    row = build_kis_observation(contract, map_latest_completed_kis_night_session(at),
                                {"D": _norm(payload, contract, cutoff=at)})
    assert verified_kis_night_comparison(row)
    assert row["reference_night_proof"]["provider_raw_date"] == "2026-11-27"
    assert row["reference_date"] == "2026-11-28"


def test_week_and_month_are_independent_raw_provider_outputs_and_do_not_hide_daily():
    row = _observation()
    altered = deepcopy(row)
    altered["night_periods"]["W"]["contract_code"] = "A06612"
    altered["night_periods"]["M"]["rows"][0]["close"] = 999
    item, = summarize_night_futures({"observations": [altered]}).items
    assert set(item.kis_observation["night_periods"]) == {"D"}
    assert len(night_futures_timeframe_facts(item)) == 1


def test_rejects_future_receipts_duplicate_rows_wrong_ticks_and_provider_error():
    contract = _contract()
    payload = _payload(contract)
    with pytest.raises(ValueError, match="KIS_RECEIPT_OUTSIDE_EXECUTION_CUTOFF"):
        _norm(payload, contract, received=CUTOFF + timedelta(hours=1))
    with pytest.raises(ValueError, match="KIS_DUPLICATE_SESSION_OR_PERIOD"):
        _norm({**payload, "output2": payload["output2"] * 2}, contract)
    with pytest.raises(ValueError, match="KIS_PRICE_TICK_OR_VOLUME_INVALID"):
        wrong_tick = {**payload["output2"][0], "futs_prpr": "840.01"}
        _norm({**payload, "output2": [wrong_tick]}, contract)
    with pytest.raises(ValueError, match="KIS_PROVIDER_ERROR"):
        _norm({**payload, "rt_cd": "1"}, contract)


@pytest.mark.parametrize(("raw", "observation", "end"), [
    (date(2026, 11, 27), datetime(2026, 11, 30, 7, 30, tzinfo=KST), date(2026, 11, 28)),
    (date(2026, 9, 23), datetime(2026, 9, 24, 7, 30, tzinfo=KST), date(2026, 9, 24)),
    (date(2026, 9, 24), datetime(2026, 9, 25, 7, 30, tzinfo=KST), None),
    (date(2026, 12, 30), datetime(2026, 12, 31, 7, 30, tzinfo=KST), date(2026, 12, 31)),
    (date(2026, 11, 30), datetime(2026, 12, 1, 5, 59, tzinfo=KST), None),
    (date(2026, 11, 29), datetime(2026, 11, 30, 7, 30, tzinfo=KST), None),
    (date(2025, 6, 5), datetime(2025, 6, 6, 7, 30, tzinfo=KST), None),
])
def test_start_session_edges(raw, observation, end):
    mapped = kis_night_session_for_raw_date(raw, observation)
    assert (mapped.night_session_business_date if mapped else None) == end


def _master(rows):
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("fo_idx_code_mts.mst", "\n".join(rows).encode("cp949"))
    return buffer.getvalue()


def test_master_selects_valid_identity_excludes_continuous_and_rolls_on_expiry_night():
    # The March contract identity here is a generated checksum-valid test row.
    next_isin = "KR4A01730000"
    from app.services.kis_night_rest import _valid_isin

    next_isin = next(next_isin[:-1] + str(i) for i in range(10) if _valid_isin(next_isin[:-1] + str(i)))
    rows = [
        "1|A01612|KR4A016C0004|F 202612|x|x|1|2001|x",
        f"1|A01703|{next_isin}|F 202703|x|x|2|2001|x",
        "3|A06612|KR4A066C0003|코스닥150F 202612|x|x|0|3003|x",
        "3|A06612|KR4A016C0004|코스닥150F 202612|x|x|1|3003|x",
    ]
    raw = _master(list(reversed(rows)))
    session = map_latest_completed_krx_night_session(CUTOFF)
    selected = select_kis_contracts(raw, received_at=CUTOFF, cutoff=CUTOFF, session=session)
    assert list(selected) == ["KOSPI200"] and selected["KOSPI200"].code == "A01612"
    expiry_night = datetime(2026, 12, 11, 7, 45, tzinfo=KST)
    session = map_latest_completed_krx_night_session(expiry_night)
    selected = select_kis_contracts(raw, received_at=expiry_night, cutoff=expiry_night, session=session)
    assert selected["KOSPI200"].code == "A01703"
    assert kis_delivery_expiry("202612") == date(2026, 12, 10)
    assert kis_delivery_expiry("202703") == date(2027, 3, 11)
    with pytest.raises(ValueError, match="KIS_MASTER_STALE_OR_POST_CUTOFF"):
        select_kis_contracts(raw, received_at=CUTOFF, cutoff=expiry_night, session=session)


def test_month_boundary_remains_partial_when_provider_bucket_is_unproved():
    cutoff = datetime(2026, 12, 1, 7, 45, tzinfo=KST)
    session = map_latest_completed_krx_night_session(cutoff)
    contract = _contract()
    daily = _norm(_payload(contract, "20261130"), contract, cutoff=cutoff)
    monthly = _norm(_payload(contract, "20261130"), contract, period="M", cutoff=cutoff)
    row = build_kis_observation(contract, session, {"D": daily, "M": monthly})
    assert row["session_end_at"] == "2026-12-01T06:00:00+09:00"
    month = row["night_periods"]["M"]
    assert month["rows"][0]["provider_raw_date"] == "2026-11-30"
    assert month["status"] == "PARTIAL_PERIOD" and month["covered_last_session_end_at"] is None


def test_extra_configured_product_uses_the_same_normalizer_and_stable_fact_id(monkeypatch):
    from decimal import Decimal

    from app.services import night_futures as display
    from app.services.kis_night_rest import _valid_isin
    from app.services.night_futures_product_scope import NightProduct, PRODUCT_METADATA, SERIES_CODES

    product = "EXAMPLE100"
    code = "A09612"
    stub = "KR4A096C000"
    isin = next(stub + str(i) for i in range(10) if _valid_isin(stub + str(i)))
    series, fact_id = "KRX_EXAMPLE100_NIGHT_FUT", "market:night_futures:99"
    metadata = NightProduct(fact_id, "합성100", "9", "9009", "A09", "KR4A09", Decimal("0.05"))
    monkeypatch.setitem(PRODUCT_METADATA, product, metadata)
    monkeypatch.setitem(SERIES_CODES, product, series)
    monkeypatch.setattr(display, "NIGHT_FUTURES_SERIES", (series, *display.NIGHT_FUTURES_SERIES))
    monkeypatch.setitem(display.NIGHT_FUTURES_LABELS, series, "합성100 최근월물")
    monkeypatch.setitem(display.NIGHT_FUTURES_FACT_IDS, series, fact_id)
    raw = _master([f"9|{code}|{isin}|합성100F 202612|x|x|1|9009|x"])
    session = map_latest_completed_krx_night_session(CUTOFF)
    contract = select_kis_contracts(raw, received_at=CUTOFF, cutoff=CUTOFF, session=session)[product]
    row = build_kis_observation(contract, session, {"D": _norm(_payload(contract), contract)})
    item, = summarize_night_futures({"observations": [row]}).items
    assert night_futures_context_row(item)["fact_id"] == fact_id
    assert item.kis_observation["product"] == product
