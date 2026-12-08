"""Normalize KIS fixed-contract Korean night futures without making requests."""

from __future__ import annotations

import calendar
import re
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import BytesIO
from typing import Mapping
from zipfile import BadZipFile, ZipFile

from app.services.market_session import is_exchange_session_date, preceding_exchange_session_date
from app.services.night_futures_product_scope import PRODUCT_METADATA, SERIES_CODES
from app.services.night_futures_session_mapping_service import (
    KIS_NIGHT_DATE_CONVENTION,
    KRX_INDEPENDENT_NIGHT_OPENED,
    KST,
    NightFuturesSessionMapping,
    kis_night_session_for_raw_date,
    krx_cash_session_hours,
)

KIS_NIGHT_SOURCE_URL = (
    "https://openapi.koreainvestment.com:9443/uapi/domestic-futureoption/v1/"
    "quotations/inquire-daily-fuopchartprice"
)
KIS_NIGHT_OBSERVATION_CONTRACT = "kis-kr-night-fixed-contract-v1"
KIS_NIGHT_PERIOD_CONTRACT = "kis-kr-night-provider-period-v1"
KIS_NIGHT_PROVIDER = "kis"
KIS_NIGHT_DWM_PERIODS = ("D", "W", "M")
KIS_NIGHT_POLICY = "KIS_CM_ONLY"
KIS_PREVIOUS_NIGHT_BASIS_CONTRACT = "kis-kr-night-previous-close-basis-v1"
KIS_PREVIOUS_NIGHT_COMPARISON_SEMANTIC = "completed_night_close_minus_immediately_preceding_night_close"
MAX_MASTER_AGE = timedelta(days=4)
_DATE_FIELDS = ("stck_bsop_date", "futs_bsop_date", "bsop_date")
_PRICE_FIELDS = {"open": "futs_oprc", "high": "futs_hgpr", "low": "futs_lwpr", "close": "futs_prpr"}
_SHA256 = re.compile(r"[0-9a-f]{64}")
_KIS_EVIDENCE = {"PROVIDER_RETAINED", "RETAINED_EXCERPT", "SYNTHETIC"}


@dataclass(frozen=True)
class KisNightContract:
    product: str
    code: str
    isin: str
    maturity: str
    expiry: date
    master_sha256: str | None
    master_line: int | None = None
    master_received_at: str | None = None


def aware_clock(value: str | datetime | None) -> datetime:
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    except ValueError as exc:
        raise ValueError("KIS_INVALID_CLOCK") from exc
    if parsed.utcoffset() is None:
        raise ValueError("KIS_INVALID_CLOCK")
    return parsed


def _valid_isin(value: str) -> bool:
    if not re.fullmatch(r"KR[0-9A-Z]{9}[0-9]", value):
        return False
    digits = "".join(str(int(char, 36)) for char in value)
    total = sum(
        sum(int(digit) for digit in str(int(char) * (2 if position % 2 else 1)))
        for position, char in enumerate(reversed(digits))
    )
    return total % 10 == 0


def _identity_valid(product: str, code: str, isin: str) -> bool:
    metadata = PRODUCT_METADATA.get(product)
    return bool(
        metadata
        and re.fullmatch(rf"{re.escape(metadata.kis_code_prefix)}[0-9A-Z]{{3}}", code)
        and isin.startswith(metadata.isin_prefix)
        and _valid_isin(isin)
    )


def kis_delivery_expiry(maturity: str) -> date | None:
    """The second Thursday, moved to the preceding session on an exchange holiday."""
    if not re.fullmatch(r"\d{6}", maturity):
        return None
    try:
        first = date(int(maturity[:4]), int(maturity[4:]), 1)
    except ValueError:
        return None
    scheduled = first + timedelta(days=(3 - first.weekday()) % 7 + 7)
    if is_exchange_session_date("XKRX", scheduled):
        return scheduled
    previous = preceding_exchange_session_date("XKRX", scheduled)
    return previous if previous and previous.month == scheduled.month else None


def _master_current(received_at: str | datetime | None, cutoff: datetime) -> bool:
    try:
        received = aware_clock(received_at)
    except ValueError:
        return False
    return timedelta(0) <= cutoff - received <= MAX_MASTER_AGE


def select_kis_contracts(
    raw_master: bytes,
    *,
    received_at: str | datetime,
    session: NightFuturesSessionMapping,
    cutoff: str | datetime,
) -> dict[str, KisNightContract]:
    """Select fixed monthly contracts that can trade on the target night."""
    observed = aware_clock(cutoff)
    received = aware_clock(received_at)
    if not _master_current(received, observed):
        raise ValueError("KIS_MASTER_STALE_OR_POST_CUTOFF")
    try:
        with ZipFile(BytesIO(raw_master)) as archive:
            member = archive.getinfo("fo_idx_code_mts.mst")
            if member.file_size > 4_194_304:
                raise ValueError("KIS_MASTER_TOO_LARGE")
            lines = archive.read(member).decode("cp949").splitlines()
    except (BadZipFile, KeyError, UnicodeError) as exc:
        raise ValueError("KIS_MASTER_INVALID") from exc

    pairs = {
        (row.master_kind, row.master_underlying): product
        for product, row in PRODUCT_METADATA.items()
    }
    candidates: dict[str, list[tuple[str, KisNightContract]]] = {}
    digest = sha256(raw_master).hexdigest()
    for line_number, line in enumerate(lines, 1):
        fields = [field.strip() for field in line.split("|")]
        if len(fields) != 9:
            continue
        kind, code, isin, name, _, _, delivery, underlying, _ = fields
        product = pairs.get((kind, underlying))
        if product is None or not re.fullmatch(r"[1-9]", delivery):
            continue
        match = re.search(r" (\d{6})$", name)
        if not match or not _identity_valid(product, code, isin):
            continue
        maturity = match[1]
        expiry = kis_delivery_expiry(maturity)
        if expiry is not None:
            contract = KisNightContract(
                product, code, isin, maturity, expiry, digest, line_number, received.isoformat()
            )
            candidates.setdefault(product, []).append((delivery, contract))

    result = {}
    for product, rows in candidates.items():
        eligible = sorted(
            ((delivery, contract) for delivery, contract in rows if session.ui_session_start_date < contract.expiry),
            key=lambda pair: pair[1].expiry,
        )
        if not eligible:
            continue
        delivery, first = eligible[0]
        if len(eligible) > 1 and eligible[1][1].expiry == first.expiry:
            continue
        # An isolated second-month row is not sufficient to infer the roll.
        if delivery != "1" and not any(
            rank == "1" and old.expiry == session.ui_session_start_date for rank, old in rows
        ):
            continue
        result[product] = first
    return result


def _decimal(value: object) -> Decimal:
    if isinstance(value, bool):
        raise ValueError("KIS_INVALID_NUMERIC_FIELD")
    try:
        normalized = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("KIS_INVALID_NUMERIC_FIELD") from exc
    if not normalized.is_finite() or abs(normalized) > Decimal("1e18"):
        raise ValueError("KIS_INVALID_NUMERIC_FIELD")
    return normalized


def _raw_day(raw: Mapping) -> date:
    values = [str(raw[key]) for key in _DATE_FIELDS if raw.get(key) not in (None, "")]
    if not values or len(set(values)) != 1 or not re.fullmatch(r"\d{8}", values[0]):
        raise ValueError("KIS_INVALID_PROVIDER_DATE")
    return date.fromisoformat(values[0])


def _period_bounds(day: date, period: str) -> tuple[date, date]:
    if period == "D":
        return day, day
    if period == "W":
        start = day - timedelta(days=day.weekday())
        return start, start + timedelta(days=6)
    return day.replace(day=1), day.replace(day=calendar.monthrange(day.year, day.month)[1])


def _bar(raw: Mapping, contract: KisNightContract, period: str, session: NightFuturesSessionMapping, received: datetime) -> dict:
    provider_date = _raw_day(raw)
    period_start, period_end = _period_bounds(provider_date, period)
    target = session.ui_session_start_date
    if provider_date > target or provider_date >= contract.expiry:
        raise ValueError("KIS_FUTURE_OR_EXPIRED_ROW")
    if any(raw.get(name) not in (None, "", expected) for name, expected in (
        ("futs_shrn_iscd", contract.code), ("isin", contract.isin), ("stnd_iscd", contract.isin)
    )):
        raise ValueError("KIS_ROW_CONTRACT_MISMATCH")
    tick = PRODUCT_METADATA[contract.product].tick
    row_prices = {field: _decimal(raw.get(provider_key)) for field, provider_key in _PRICE_FIELDS.items()}
    volume = _decimal(raw.get("acml_vol"))
    if volume < 0 or volume != volume.to_integral_value() or any(
        value <= 0 or value % tick for value in row_prices.values()
    ):
        raise ValueError("KIS_PRICE_TICK_OR_VOLUME_INVALID")
    if not (
        row_prices["low"] <= min(row_prices["open"], row_prices["close"])
        <= max(row_prices["open"], row_prices["close"]) <= row_prices["high"]
    ):
        raise ValueError("KIS_OHLC_RANGE_INVALID")

    bar_session = kis_night_session_for_raw_date(provider_date, received) if period == "D" else None
    prior_dated_only = (period == "D" and bar_session is None
        and KRX_INDEPENDENT_NIGHT_OPENED <= provider_date < target
        and krx_cash_session_hours(provider_date) is not None)
    if period == "D" and bar_session is None and not prior_dated_only:
        raise ValueError("KIS_UNPROVED_NIGHT_START_DATE")
    includes_latest = period_start <= target <= period_end
    if period == "D":
        status = "SESSION_CLOCK_UNVERIFIED" if prior_dated_only else "COMPLETE"
    elif _crosses_period_boundary(period, session):
        status = "PARTIAL_PERIOD"
    else:
        status = "IN_PROGRESS" if includes_latest else "PARTIAL_PERIOD"
    return {
        "provider_raw_date": provider_date.isoformat(),
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
        "status": status,
        "raw": dict(raw),
        **{key: float(value) for key, value in row_prices.items()},
        "volume": int(volume),
        "session_start_at": bar_session.starts_at.isoformat() if bar_session else None,
        "session_end_at": bar_session.ends_at.isoformat() if bar_session else None,
    }


def _crosses_period_boundary(period: str, session: NightFuturesSessionMapping) -> bool:
    return _period_bounds(session.ui_session_start_date, period) != _period_bounds(
        session.night_session_business_date, period
    )


def normalize_kis_period(
    payload: Mapping,
    *,
    contract: KisNightContract,
    period: str,
    session: NightFuturesSessionMapping,
    sent_at: str | datetime,
    received_at: str | datetime,
    cutoff: str | datetime,
    source_sha256: str,
    source_ref: str,
    evidence: str = "PROVIDER_RETAINED",
    legacy: bool = False,
) -> dict:
    """Normalize exactly one receipted CM response for its requested period."""
    observed = aware_clock(cutoff)
    sent, received = aware_clock(sent_at), aware_clock(received_at)
    if not session.ends_at <= sent <= received <= observed:
        raise ValueError("KIS_RECEIPT_OUTSIDE_EXECUTION_CUTOFF")
    if not (
        period in KIS_NIGHT_DWM_PERIODS and evidence in _KIS_EVIDENCE
        and source_ref and _SHA256.fullmatch(source_sha256)
    ):
        raise ValueError("KIS_UNVERIFIED_RECEIPT")
    if not _identity_valid(contract.product, contract.code, contract.isin) or not (
        contract.expiry == kis_delivery_expiry(contract.maturity) and session.ui_session_start_date < contract.expiry
    ):
        raise ValueError("KIS_UNVERIFIED_CONTRACT")
    if evidence == "PROVIDER_RETAINED" and not (
        contract.master_sha256 and _SHA256.fullmatch(contract.master_sha256)
        and isinstance(contract.master_line, int) and contract.master_line > 0
        and _master_current(contract.master_received_at, observed)
    ):
        raise ValueError("KIS_UNVERIFIED_MASTER")
    if not isinstance(payload, Mapping) or payload.get("rt_cd") != "0":
        raise ValueError("KIS_PROVIDER_ERROR")
    instrument = payload.get("output1")
    if not isinstance(instrument, Mapping) or instrument.get("futs_shrn_iscd") != contract.code or any(
        instrument.get(name) not in (None, "", contract.isin) for name in ("isin", "stnd_iscd")
    ):
        raise ValueError("KIS_RESPONSE_CONTRACT_MISMATCH")
    raw_rows = payload.get("output2")
    if not isinstance(raw_rows, list) or not 1 <= len(raw_rows) <= 100:
        raise ValueError("KIS_NO_BOUNDED_OHLC_ROWS")

    rows: list[dict] = []
    raw_daily_dates: Counter[str] = Counter()
    for raw in raw_rows:
        if not isinstance(raw, Mapping):
            raise ValueError("KIS_INVALID_OHLC_ROW")
        if not any(raw.values()):  # Provider fixed-width empty tail.
            continue
        if not legacy and period == "D":
            raw_daily_dates[_raw_day(raw).isoformat()] += 1
        try:
            bar = _bar(raw, contract, period, session, received)
        except ValueError as exc:
            historical_row_error = str(exc) in {
                "KIS_INVALID_NUMERIC_FIELD", "KIS_PRICE_TICK_OR_VOLUME_INVALID", "KIS_OHLC_RANGE_INVALID",
                "KIS_ROW_CONTRACT_MISMATCH", "KIS_UNPROVED_NIGHT_START_DATE",
            }
            if not (not legacy and period == "D" and historical_row_error
                    and _raw_day(raw) < session.ui_session_start_date):
                raise
        else:
            rows.append(bar)
    if not rows:
        raise ValueError("KIS_NO_BOUNDED_OHLC_ROWS")
    rows.sort(key=lambda row: row["provider_raw_date"], reverse=True)
    counts = raw_daily_dates or Counter(row["period_start"] for row in rows)
    if max(counts.values()) > 1:
        if legacy or period != "D" or counts[session.ui_session_start_date.isoformat()] > 1:
            raise ValueError("KIS_DUPLICATE_SESSION_OR_PERIOD")
        rows = [row for row in rows if counts[row["period_start"]] == 1]
        if not rows:
            raise ValueError("KIS_LATEST_SESSION_OR_PERIOD_MISSING")
    latest = rows[0]
    if not (date.fromisoformat(latest["period_start"]) <= session.ui_session_start_date <= date.fromisoformat(latest["period_end"])):
        raise ValueError("KIS_LATEST_SESSION_OR_PERIOD_MISSING")
    return {
        "contract": KIS_NIGHT_PERIOD_CONTRACT,
        "period": period,
        "status": latest["status"],
        "product": contract.product,
        "contract_code": contract.code,
        "isin": contract.isin,
        "unit": "INDEX_POINTS",
        "currency": "KRW",
        "tick": str(PRODUCT_METADATA[contract.product].tick),
        "rows": rows,
        "source_ref": source_ref,
        "source_sha256": source_sha256,
        "raw_payload_sha256": source_sha256 if evidence == "PROVIDER_RETAINED" else None,
        "sample_file_sha256": source_sha256 if evidence == "RETAINED_EXCERPT" else None,
        "evidence_class": evidence,
        "sent_at": sent.isoformat(),
        "received_at": received.isoformat(),
        "cutoff": observed.isoformat(),
    }


def _day_price(
    reference: Mapping | None,
    contract: KisNightContract,
    session: NightFuturesSessionMapping,
    period: Mapping,
) -> tuple[Decimal | None, str]:
    if reference is None:
        return None, "SAME_CONTRACT_DAY_CLOSE_UNAVAILABLE"
    # In this adapter only the retained, explicitly identified official DAY row
    # has a known DAY-close contract. KIS F is evidence of an instrument class.
    raw = reference.get("raw")
    if not isinstance(raw, Mapping) or not (
        reference.get("kind") == "DAY_CLOSE"
        and reference.get("status") == "QUALIFIED"
        and reference.get("source_session") == "DAY"
        and str(reference.get("provider") or "").lower() in {"krx", "krx_night_futures"}
        and reference.get("product") == contract.product
        and reference.get("contract_code") == contract.code
        and reference.get("isin") == contract.isin
        and str(raw.get("ISU_CD") or "") == contract.isin
        and str(raw.get("MKT_NM") or "").strip() in {"정규", "정규장", "정규거래", "주간", "주간장", "DAY", "REGULAR"}
        and reference.get("date") == session.regular_reference_date.isoformat()
        and raw.get("BAS_DD") == session.regular_reference_date.strftime("%Y%m%d")
        and reference.get("source_ref")
        and _SHA256.fullmatch(str(reference.get("source_sha256") or ""))
        and reference.get("evidence") == period["evidence_class"]
        and reference.get("evidence") in {"PROVIDER_RETAINED", "SYNTHETIC"}
    ):
        return None, "DAY_CLOSE_SEMANTIC_OR_IDENTITY_UNVERIFIED"
    try:
        at = aware_clock(reference.get("received_at"))
        after_day_close = datetime.combine(session.regular_reference_date, time(15, 45), KST)
        if not after_day_close <= at <= aware_clock(period.get("cutoff")):
            return None, "DAY_RECEIPT_OUTSIDE_EXECUTION_CUTOFF"
        raw_price = _decimal(str(raw.get("TDD_CLSPRC") or "").replace(",", ""))
        close = _decimal(reference.get("price"))
        if close != raw_price or close <= 0 or close % PRODUCT_METADATA[contract.product].tick:
            return None, "DAY_CLOSE_VALUE_UNVERIFIED"
    except ValueError:
        return None, "DAY_CLOSE_VALUE_OR_CLOCK_UNVERIFIED"
    return close, "DAY_CLOSE_VERIFIED"


def _previous_night_proof(contract, session, daily):
    previous_date = preceding_exchange_session_date("XKRX", session.ui_session_start_date)
    if previous_date is None or len(daily["rows"]) < 2:
        return None
    prior = daily["rows"][1]
    if prior["provider_raw_date"] != previous_date.isoformat():
        return None
    receipt_at = aware_clock(daily["received_at"])
    previous = kis_night_session_for_raw_date(previous_date, receipt_at)
    if previous is None or previous.ends_at > session.starts_at:
        return None
    if prior != _bar(prior["raw"], contract, "D", session, receipt_at) or prior["status"] != "COMPLETE":
        return None
    return dict(
        provider_raw_date=prior["provider_raw_date"], session_date=previous.night_session_business_date.isoformat(),
        session_start_at=prior["session_start_at"], session_end_at=prior["session_end_at"],
        price=prior["close"], source_ref=daily["source_ref"], source_sha256=daily["source_sha256"],
    )


def _previous_night_fields(contract, session, daily, close):
    prior = _previous_night_proof(contract, session, daily)
    price = _decimal(daily["rows"][1]["raw"][_PRICE_FIELDS["close"]]) if prior else None
    return dict(
        night_provider_policy=KIS_NIGHT_POLICY,
        reference_night_proof=prior,
        session_basis_contract=KIS_PREVIOUS_NIGHT_BASIS_CONTRACT if prior else None,
        reference_session="NIGHT" if prior else None,
        reference_date=prior["session_date"] if prior else None,
        reference_price=float(price) if price is not None else None,
        reference_source_record_id=daily["source_ref"] if prior else None,
        reference_source_payload_sha256=daily["raw_payload_sha256"] if prior else None,
        comparison_semantic=KIS_PREVIOUS_NIGHT_COMPARISON_SEMANTIC if prior else None,
        comparison_reason=("SAME_CONTRACT_PREVIOUS_NIGHT_CLOSE_VERIFIED" if prior
                           else "SAME_CONTRACT_PREVIOUS_NIGHT_CLOSE_UNAVAILABLE"),
        change_value=float(close - price) if price is not None else None,
        change_pct=float((close / price - 1) * 100) if price is not None else None,
    )


def _legacy_day_fields(reference, contract, session, daily, close):
    from app.services.night_futures import NIGHT_COMPARISON_SEMANTIC, NIGHT_FUTURES_SESSION_BASIS_CONTRACT

    price, reason = _day_price(reference, contract, session, daily)
    day_ref = dict(reference) if price is not None else None
    return dict(
        session_basis_contract=NIGHT_FUTURES_SESSION_BASIS_CONTRACT if day_ref else None,
        reference_session="DAY" if day_ref else None,
        reference_date=session.regular_reference_date.isoformat() if day_ref else None,
        reference_price=float(price) if day_ref else None,
        reference_source_record_id=day_ref["source_ref"] if day_ref else None,
        reference_source_payload_sha256=day_ref["source_sha256"] if day_ref else None,
        reference_day_proof=day_ref,
        comparison_semantic=NIGHT_COMPARISON_SEMANTIC if day_ref else None,
        comparison_reason=reason,
        change_value=float(close - price) if day_ref else None,
        change_pct=float((close / price - 1) * 100) if day_ref else None,
    )


def build_kis_observation(
    contract: KisNightContract,
    session: NightFuturesSessionMapping,
    periods: Mapping[str, dict],
    *,
    day_reference: Mapping | None = None,
    legacy: bool = False,
) -> dict:
    """Promote the daily close and retain W/M as provider-qualified context."""

    daily = periods.get("D")
    if daily is None:
        raise ValueError("KIS_LATEST_DAILY_REQUIRED")
    close_row = daily["rows"][0]
    if close_row["provider_raw_date"] != session.ui_session_start_date.isoformat():
        raise ValueError("KIS_LATEST_DAILY_REQUIRED")
    close = _decimal(close_row["raw"][_PRICE_FIELDS["close"]])
    retained = {}
    for key, raw_period in periods.items():
        if (
            key not in KIS_NIGHT_DWM_PERIODS
            or raw_period.get("contract") != KIS_NIGHT_PERIOD_CONTRACT
            or raw_period.get("period") != key
            or raw_period.get("product") != contract.product
            or raw_period.get("contract_code") != contract.code
            or raw_period.get("isin") != contract.isin
            or raw_period.get("evidence_class") != daily["evidence_class"]
            or raw_period.get("cutoff") != daily["cutoff"]
        ):
            continue
        latest = raw_period["rows"][0]
        if not date.fromisoformat(latest["period_start"]) <= session.ui_session_start_date <= date.fromisoformat(latest["period_end"]):
            continue
        # Compare the last CM quotes only for evidence of covered time.
        # Never manufacture period OHLC or imply finality from these checks.
        contains_daily = (
            latest["close"] == close_row["close"]
            and latest["high"] >= close_row["high"]
            and latest["low"] <= close_row["low"]
            and latest["volume"] >= close_row["volume"]
            and (key == "D" or not _crosses_period_boundary(key, session))
        )
        retained[key] = {
            **raw_period,
            "status": raw_period["status"] if contains_daily else "PARTIAL_PERIOD",
            "covered_last_session_end_at": session.ends_at.isoformat() if contains_daily else None,
        }
    if "D" not in retained:
        raise ValueError("KIS_LATEST_DAILY_REQUIRED")
    reference_date = session.regular_reference_date.isoformat()
    session_date = session.night_session_business_date.isoformat()
    comparison = (_legacy_day_fields(day_reference, contract, session, daily, close) if legacy
                  else _previous_night_fields(contract, session, daily, close))
    return {
        "series_code": SERIES_CODES[contract.product],
        "product": contract.product,
        "provider": KIS_NIGHT_PROVIDER,
        "source_label": "한국투자증권 REST",
        "source_url": KIS_NIGHT_SOURCE_URL,
        "exchange": "XKRX",
        "market_session": "kr_night",
        "session_type": "NIGHT",
        "session_freshness": "fresh",
        "quality_status": "fresh",
        "unit": "INDEX_POINTS",
        "currency": "KRW",
        "tick": str(PRODUCT_METADATA[contract.product].tick),
        "contract_code": contract.code,
        "contract_isin": contract.isin,
        "contract_maturity": contract.maturity,
        "contract_expiry": contract.expiry.isoformat(),
        "master_sha256": contract.master_sha256,
        "master_line": contract.master_line,
        "master_received_at": contract.master_received_at,
        "provider_raw_bas_dd": close_row["provider_raw_date"],
        "provider_date_convention": KIS_NIGHT_DATE_CONVENTION,
        "reference_date_contract": session.contract,
        "expected_reference_date": session_date,
        "night_trade_date": session_date,
        "session_date": session_date,
        "regular_reference_date": reference_date,
        "session_start_at": session.starts_at.isoformat(),
        "session_end_at": session.ends_at.isoformat(),
        "retrieved_at": daily["received_at"],
        "input_cutoff": daily["cutoff"],
        "observation_time_kst": session.observation_time_kst.isoformat(),
        "observation_basis_contract": KIS_NIGHT_OBSERVATION_CONTRACT,
        "reference_date_match": True,
        "finality_valid": True,
        "evidence_class": daily["evidence_class"],
        "value": float(close),
        "current_session_price": float(close),
        "night_source_record_id": daily["source_ref"],
        "night_source_payload_sha256": daily["raw_payload_sha256"],
        "sample_file_sha256": daily["sample_file_sha256"],
        **comparison,
        "night_periods": retained,
    }


def build_kis_period_only(contract, session, periods):
    """Retain eligible W/M as partial context when daily alignment is unavailable."""
    pin = {**asdict(contract), "expiry": contract.expiry.isoformat()}
    return {
        key: dict(frame, status="PARTIAL_PERIOD", current_daily_alignment="UNVERIFIED",
                  night_provider_policy=KIS_NIGHT_POLICY, covered_last_session_end_at=None,
                  contract_pin=pin, session_date=session.night_session_business_date.isoformat(),
                  session_start_at=session.starts_at.isoformat(), session_end_at=session.ends_at.isoformat())
        for key, frame in periods.items() if key in {"W", "M"}
    }


def _stored_observation_supporting_rows(row: Mapping):
    if (
        row.get("observation_basis_contract") != KIS_NIGHT_OBSERVATION_CONTRACT
        or row.get("provider") != KIS_NIGHT_PROVIDER
        or row.get("source_label") != "한국투자증권 REST"
        or row.get("provider_date_convention") != KIS_NIGHT_DATE_CONVENTION
        or row.get("market_session") != "kr_night"
        or row.get("exchange") != "XKRX"
        or row.get("unit") != "INDEX_POINTS"
        or row.get("currency") != "KRW"
    ):
        raise ValueError("KIS_STORED_OBSERVATION_SCOPE_MISMATCH")
    product = str(row["product"])
    contract = KisNightContract(
        product=product,
        code=str(row["contract_code"]),
        isin=str(row["contract_isin"]),
        maturity=str(row["contract_maturity"]),
        expiry=date.fromisoformat(str(row["contract_expiry"])),
        master_sha256=row.get("master_sha256"),
        master_line=row.get("master_line"),
        master_received_at=row.get("master_received_at"),
    )
    if not _identity_valid(product, contract.code, contract.isin) or row.get("series_code") != SERIES_CODES.get(product):
        raise ValueError("KIS_STORED_OBSERVATION_IDENTITY_MISMATCH")
    day = date.fromisoformat(str(row["provider_raw_bas_dd"]))
    period = row["night_periods"]["D"]
    received = aware_clock(period["received_at"])
    cutoff = aware_clock(period["cutoff"])
    sent = aware_clock(period["sent_at"])
    session = kis_night_session_for_raw_date(day, received)
    if session is None or not session.ends_at <= sent <= received <= cutoff:
        raise ValueError("KIS_STORED_OBSERVATION_CUTOFF_MISMATCH")
    if not (
        cutoff == aware_clock(row["input_cutoff"])
        and session.starts_at == aware_clock(row["session_start_at"])
        and session.ends_at == aware_clock(row["session_end_at"])
        and str(row["regular_reference_date"]) == session.regular_reference_date.isoformat()
        and str(row["session_date"]) == session.night_session_business_date.isoformat()
        and str(row["expected_reference_date"]) == session.night_session_business_date.isoformat()
        and contract.expiry == kis_delivery_expiry(contract.maturity)
        and session.ui_session_start_date < contract.expiry
        and row["reference_date_match"] is True
        and row["finality_valid"] is True
        and row["session_type"] == "NIGHT"
    ):
        raise ValueError("KIS_STORED_OBSERVATION_SESSION_MISMATCH")
    kind = row["evidence_class"]
    if not (
        kind in _KIS_EVIDENCE
        and kind == period["evidence_class"]
        and period["contract"] == KIS_NIGHT_PERIOD_CONTRACT
        and period["product"] == product
        and period["contract_code"] == contract.code
        and period["isin"] == contract.isin
        and period["period"] == "D"
        and period["status"] == "COMPLETE"
        and row["night_source_record_id"]
        and row["night_source_record_id"] == period["source_ref"]
        and _SHA256.fullmatch(period["source_sha256"])
        and received == aware_clock(row.get("retrieved_at") or row.get("as_of"))
    ):
        raise ValueError("KIS_STORED_OBSERVATION_RECEIPT_MISMATCH")
    if kind == "PROVIDER_RETAINED" and not (
        row.get("night_source_payload_sha256") == period["raw_payload_sha256"] == period["source_sha256"]
        and _SHA256.fullmatch(contract.master_sha256 or "")
        and isinstance(contract.master_line, int) and contract.master_line > 0
        and _master_current(contract.master_received_at, cutoff)
    ):
        raise ValueError("KIS_STORED_OBSERVATION_RAW_BODY_MISMATCH")
    if kind == "RETAINED_EXCERPT" and not (
        row.get("night_source_payload_sha256") is None and period["raw_payload_sha256"] is None
        and row.get("sample_file_sha256") == period["sample_file_sha256"] == period["source_sha256"]
    ):
        raise ValueError("KIS_STORED_OBSERVATION_EXCERPT_MISMATCH")
    stored = period["rows"][0]
    rebuilt = _bar(stored["raw"], contract, "D", session, received)
    if not (
        stored == rebuilt
        and float(row["value"]) == rebuilt["close"]
        and rebuilt["provider_raw_date"] == day.isoformat()
    ):
        raise ValueError("KIS_STORED_OBSERVATION_VALUE_MISMATCH")
    return contract, session, period


def verified_kis_observation(row: Mapping) -> bool:
    """Verify a projected KIS observation still matches its receipted close."""
    try:
        _stored_observation_supporting_rows(row)
    except (IndexError, KeyError, TypeError, ValueError):
        return False
    return True


def verified_kis_period(row: Mapping, key: str) -> bool:
    """Keep a partial period's value tied to its own contract and raw row."""
    try:
        contract, session, daily = _stored_observation_supporting_rows(row)
        frame = row["night_periods"][key]
        candidate = frame["rows"][0]
        received = aware_clock(frame["received_at"])
        sent = aware_clock(frame["sent_at"])
        cutoff = aware_clock(frame["cutoff"])
        return bool(
            key in {"W", "M"}
            and frame["period"] == key
            and frame["contract"] == KIS_NIGHT_PERIOD_CONTRACT
            and frame["product"] == contract.product
            and frame["contract_code"] == contract.code
            and frame["isin"] == contract.isin
            and frame["evidence_class"] == daily["evidence_class"]
            and frame["source_ref"] and _SHA256.fullmatch(frame["source_sha256"])
            and (frame["evidence_class"] != "PROVIDER_RETAINED"
                 or frame["source_sha256"] == frame["raw_payload_sha256"])
            and cutoff == aware_clock(daily["cutoff"])
            and session.ends_at <= sent <= received <= cutoff
            and candidate == _bar(candidate["raw"], contract, key, session, received)
            and date.fromisoformat(candidate["period_start"]) <= session.ui_session_start_date <= date.fromisoformat(candidate["period_end"])
            and frame["status"] in {"IN_PROGRESS", "PARTIAL_PERIOD"}
            and frame["covered_last_session_end_at"] in {None, session.ends_at.isoformat()}
        )
    except (IndexError, KeyError, TypeError, ValueError):
        return False


def verified_kis_period_only(frame: Mapping) -> bool:
    """Replay standalone W/M context without asserting daily coverage."""
    try:
        pin = frame["contract_pin"]
        contract = KisNightContract(**{**pin, "expiry": date.fromisoformat(pin["expiry"])})
        key = frame["period"]
        start = aware_clock(frame["session_start_at"])
        end = aware_clock(frame["session_end_at"])
        sent, received, cutoff = (aware_clock(frame[field]) for field in ("sent_at", "received_at", "cutoff"))
        session = kis_night_session_for_raw_date(start.astimezone(KST).date(), received)
        if not (
            key in {"W", "M"} and session is not None
            and _identity_valid(contract.product, contract.code, contract.isin)
            and contract.expiry == kis_delivery_expiry(contract.maturity)
            and session.ui_session_start_date < contract.expiry
            and session.starts_at == start and session.ends_at == end <= sent <= received <= cutoff
            and frame["session_date"] == session.night_session_business_date.isoformat()
            and frame["contract"] == KIS_NIGHT_PERIOD_CONTRACT
            and frame["product"] == contract.product and frame["contract_code"] == contract.code
            and frame["isin"] == contract.isin and frame["currency"] == "KRW" and frame["unit"] == "INDEX_POINTS"
            and frame["tick"] == str(PRODUCT_METADATA[contract.product].tick)
            and frame["status"] == "PARTIAL_PERIOD" and frame["covered_last_session_end_at"] is None
            and frame["current_daily_alignment"] == "UNVERIFIED" and frame["night_provider_policy"] == KIS_NIGHT_POLICY
            and frame["evidence_class"] in _KIS_EVIDENCE and frame["source_ref"]
            and _SHA256.fullmatch(frame["source_sha256"])
        ):
            return False
        if frame["evidence_class"] == "PROVIDER_RETAINED" and not (
            frame["source_sha256"] == frame["raw_payload_sha256"]
            and _SHA256.fullmatch(contract.master_sha256 or "") and type(contract.master_line) is int
            and contract.master_line > 0 and _master_current(contract.master_received_at, cutoff)
        ):
            return False
        if frame["evidence_class"] == "RETAINED_EXCERPT" and not (
            frame["source_sha256"] == frame["sample_file_sha256"] and frame["raw_payload_sha256"] is None
        ):
            return False
        row = frame["rows"][0]
        day = session.ui_session_start_date
        return (row == _bar(row["raw"], contract, key, session, received)
                and date.fromisoformat(row["period_start"]) <= day <= date.fromisoformat(row["period_end"]))
    except (IndexError, KeyError, TypeError, ValueError):
        return False


def verified_kis_night_comparison(row: Mapping) -> bool:
    """Replay the exact adjacent, same-contract CM daily denominator."""
    try:
        contract, session, daily = _stored_observation_supporting_rows(row)
        close = _decimal(daily["rows"][0]["raw"][_PRICE_FIELDS["close"]])
        expected = _previous_night_fields(contract, session, daily, close)
        return bool(expected["reference_night_proof"] and all(row.get(key) == value for key, value in expected.items()))
    except (IndexError, KeyError, TypeError, ValueError):
        return False


def verified_kis_day_comparison(row: Mapping) -> bool:
    """A stored change cannot supply or overwrite its own DAY denominator."""
    from app.services.night_futures import NIGHT_COMPARISON_SEMANTIC

    try:
        contract, session, period = _stored_observation_supporting_rows(row)
        reference = row.get("reference_day_proof")
        baseline, _ = _day_price(reference, contract, session, period)
        close = _decimal(period["rows"][0]["raw"][_PRICE_FIELDS["close"]])
        return bool(
            baseline is not None
            and row.get("night_provider_policy") is None
            and row.get("reference_session") == "DAY"
            and str(row.get("reference_date")) == session.regular_reference_date.isoformat()
            and row.get("reference_price") == float(baseline)
            and row.get("reference_source_record_id") == reference["source_ref"]
            and row.get("reference_source_payload_sha256") == reference["source_sha256"]
            and row.get("comparison_semantic") == NIGHT_COMPARISON_SEMANTIC
            and row.get("change_value") == float(close - baseline)
            and row.get("change_pct") == float((close / baseline - 1) * 100)
        )
    except (IndexError, KeyError, TypeError, ValueError):
        return False


def verified_kis_comparison(row: Mapping) -> bool:
    if row.get("night_provider_policy") == KIS_NIGHT_POLICY:
        return verified_kis_night_comparison(row)
    return verified_kis_day_comparison(row)
