from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Mapping

from app.services.krx_night_history_service import (
    KRX_NIGHT_CLOSE_PAIR_ONLY,
    KRX_NIGHT_DWM_CONTRACT,
    KrxNightAggregateBar,
    KrxNightTimeframes,
)
from app.services.market_session import preceding_exchange_session_date


from app.services.night_futures_product_scope import (
    SERIES as NIGHT_FUTURES_SERIES,
    LABELS as NIGHT_FUTURES_LABELS,
    FACT_IDS as NIGHT_FUTURES_FACT_IDS,
)
NIGHT_FUTURES_SESSION_BASIS_CONTRACT = "night-futures-session-basis-v1"
NIGHT_FUTURES_SUMMARY_PROJECTION_CONTRACT = "night-futures-summary-canonical-projection-v1"
NIGHT_COMPARISON_SEMANTIC = "completed_night_close_minus_immediately_preceding_day_close"
_SHA256 = re.compile(r"[0-9a-f]{64}")


def night_comparison_label(reference_session: str | None) -> str:
    return {"DAY": "주간장 대비", "NIGHT": "직전 야간 종가 대비"}.get(
        reference_session, "비교 종가 미확보"
    )


@dataclass(frozen=True)
class NightFuturesItem:
    series_code: str
    label: str
    value: float
    change_value: float | None
    change_pct: float | None
    session_date: date
    contract_code: str
    exchange: str
    session_type: str
    reference_session: str | None
    reference_date: date | None
    reference_price: float | None
    comparison_semantic: str
    as_of: str
    source: str
    night_source_record_id: str
    reference_source_record_id: str | None
    night_source_payload_sha256: str | None
    reference_source_payload_sha256: str | None
    reference_date_contract: str
    expected_reference_date: date
    provider_raw_bas_dd: date
    reference_date_match: bool
    finality_valid: bool
    night_trade_date: date | None = None
    regular_reference_date: date | None = None
    observation_time_kst: str | None = None
    contract_maturity: str | None = None
    timeframes: KrxNightTimeframes | None = None
    night_price_basis: str | None = None
    kis_observation: dict[str, object] | None = None

    @property
    def comparison_reason(self) -> object:
        return self.kis_observation.get("comparison_reason") if self.kis_observation else None

    @property
    def provider(self) -> str:
        return str(self.kis_observation.get("provider")) if self.kis_observation else "krx_night_futures"


@dataclass(frozen=True)
class NightFuturesSummary:
    items: list[NightFuturesItem] = field(default_factory=list)
    cautions: list[str] = field(default_factory=list)

    @property
    def source_date(self) -> date | None:
        dates = {item.session_date for item in self.items}
        return next(iter(dates)) if len(dates) == 1 else None

    @property
    def reference_date(self) -> date | None:
        dates = {item.reference_date for item in self.items if item.reference_date is not None}
        return next(iter(dates)) if len(dates) == 1 else None


def _date_value(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _gate_ready_products(market: object) -> tuple[set[str], date | None] | None:
    if not isinstance(market, dict):
        return None
    gate = market.get("night_futures_gate")
    if not isinstance(gate, dict):
        return None
    if not any(
        key in gate for key in ("expected_session", "ready_products", "query_attempted", "state")
    ):
        return None
    raw_ready = gate.get("ready_products")
    ready_values = raw_ready if isinstance(raw_ready, list) else []
    ready = {str(item) for item in ready_values if str(item) in NIGHT_FUTURES_SERIES}
    return ready, _date_value(gate.get("expected_reference_date") or gate.get("expected_session"))


def _session_is_fresh(item: dict[str, object]) -> tuple[bool, date | None]:
    session_date = (
        _date_value(item.get("session_date"))
        or _date_value(item.get("trade_date"))
        or _date_value(item.get("observed_at"))
    )
    expected_date = _date_value(
        item.get("expected_reference_date") or item.get("expected_latest_session_date")
    )
    session_freshness = str(item.get("session_freshness") or "").lower()
    quality_status = str(item.get("quality_status") or "").lower()

    if session_freshness:
        fresh = session_freshness in {"fresh", "revised"}
    elif expected_date is not None and session_date is not None:
        fresh = expected_date == session_date and quality_status in {"fresh", "revised"}
    else:
        # Night-futures timestamps are session-specific. Generic daily freshness is
        # insufficient when the expected completed KRX session is not recorded.
        fresh = False
    if expected_date is not None and session_date != expected_date:
        fresh = False
    return fresh, session_date


def _verified_session_basis(
    item: dict[str, object],
    *,
    session_date: date,
) -> tuple[bool, date | None, float | None]:
    reference_date = _date_value(item.get("reference_date"))
    reference_price = _number(item.get("reference_price"))
    current_price = _number(item.get("current_session_price"))
    value = _number(item.get("value"))
    change_value = _number(item.get("change_value"))
    change_pct = _number(item.get("change_pct"))
    provider_change = _number(item.get("provider_change_point"))
    provider_change_match = item.get("provider_change_match")
    expected_product_reference_date = _date_value(
        item.get("expected_reference_date") or item.get("expected_latest_session_date")
    )
    provider_raw_bas_dd = _date_value(
        item.get("provider_raw_bas_dd") or item.get("trade_date") or item.get("session_date")
    )
    night_sha = str(item.get("night_source_payload_sha256") or "")
    reference_sha = str(item.get("reference_source_payload_sha256") or "")
    expected_change_pct = (
        (current_price - reference_price) / reference_price * 100
        if current_price is not None and reference_price is not None and reference_price != 0
        else None
    )
    expected_comparison_date = preceding_exchange_session_date("XKRX", session_date)
    provider_cross_check_valid = provider_change is None or bool(
        provider_change_match is True
        and change_value is not None
        and math.isclose(
            provider_change,
            change_value,
            rel_tol=0,
            abs_tol=1e-8,
        )
    )
    if "provider_change_basis" in item or "reference_settlement_price" in item:
        # The displayed return remains NIGHT minus preceding DAY close. Only
        # the provider's audit delta can use the same DAY row's settlement.
        settlement = _number(item.get("reference_settlement_price"))
        provider_cross_check_valid = bool(
            item.get("provider_change_basis") == "PRECEDING_DAY_SETTLEMENT"
            and provider_change_match is True
            and provider_change is not None
            and current_price is not None
            and settlement is not None and math.isfinite(settlement) and settlement > 0
            and math.isclose(provider_change, current_price - settlement,
                             rel_tol=0, abs_tol=1e-8)
        )
    valid = bool(
        item.get("session_basis_contract") == NIGHT_FUTURES_SESSION_BASIS_CONTRACT
        and str(item.get("exchange") or "") == "XKRX"
        and str(item.get("market_session") or "").lower() == "kr_night"
        and str(item.get("session_type") or "").upper() == "NIGHT"
        and str(item.get("reference_session") or "").upper() == "DAY"
        and expected_comparison_date is not None
        and reference_date == expected_comparison_date
        and str(item.get("contract_code") or "").strip()
        and str(item.get("retrieved_at") or item.get("session_close") or "").strip()
        and str(item.get("source_url") or item.get("provider") or "").strip()
        and str(item.get("night_source_record_id") or "").strip()
        and str(item.get("reference_source_record_id") or "").strip()
        and _SHA256.fullmatch(night_sha)
        and _SHA256.fullmatch(reference_sha)
        and item.get("comparison_semantic") == NIGHT_COMPARISON_SEMANTIC
        and reference_price is not None
        and current_price is not None
        and value is not None
        and math.isclose(value, current_price, rel_tol=0, abs_tol=1e-8)
        and change_value is not None
        and math.isclose(
            change_value,
            current_price - reference_price,
            rel_tol=0,
            abs_tol=1e-8,
        )
        and change_pct is not None
        and expected_change_pct is not None
        and math.isclose(
            change_pct,
            expected_change_pct,
            rel_tol=0,
            abs_tol=1e-6,
        )
        and provider_cross_check_valid
        and (
            expected_product_reference_date is None
            or expected_product_reference_date == session_date
        )
        and provider_raw_bas_dd == session_date
        and ("reference_date_match" not in item or item.get("reference_date_match") is True)
        and ("finality_valid" not in item or item.get("finality_valid") is True)
    )
    return valid, reference_date, reference_price


def _validated_timeframes(
    value: object,
    *,
    series_code: str,
    contract_code: str,
    session_date: date,
    close: float,
) -> KrxNightTimeframes | None:
    if not isinstance(value, Mapping):
        return None
    try:
        frames = KrxNightTimeframes.model_validate(value)
    except ValueError:
        return None
    if (
        frames.contract != KRX_NIGHT_DWM_CONTRACT
        or frames.series_code != series_code
        or frames.contract_code != contract_code
        or frames.reference_date != session_date
        or frames.daily.reference_date != session_date
        or not math.isclose(frames.daily.close, close, rel_tol=0, abs_tol=1e-8)
        or any(
            frame.series_code != series_code
            or frame.contract_code != contract_code
            or frame.reference_date != session_date
            for frame in (frames.daily, frames.weekly, frames.monthly)
            if frame is not None
        )
    ):
        return None
    return frames


def summarize_night_futures(
    market: object,
    *,
    enforce_gate: bool = True,
) -> NightFuturesSummary:
    from app.services.kis_night_rest import (
        KIS_NIGHT_PROVIDER,
        verified_kis_comparison,
        verified_kis_observation,
    )

    observations = market.get("observations", []) if isinstance(market, dict) else []
    rows = {
        str(item["series_code"]): item
        for item in observations
        if isinstance(item, dict) and item.get("series_code") in NIGHT_FUTURES_SERIES
    }
    if not rows:
        gate = market.get("night_futures_gate", {}) if isinstance(market, dict) else {}
        if isinstance(gate, dict) and gate.get("query_attempted"):
            return NightFuturesSummary(
                cautions=[
                    "한국 야간선물은 최신 완료 세션 데이터를 확인하지 못해 "
                    "오늘 개장 전 신호에서 제외했습니다."
                ]
            )
        return NightFuturesSummary()

    gate_selection = _gate_ready_products(market) if enforce_gate else None
    items: list[NightFuturesItem] = []
    excluded: list[str] = []
    for series_code in NIGHT_FUTURES_SERIES:
        row = rows.get(series_code)
        if row is None:
            excluded.append(series_code)
            continue
        fresh, session_date = _session_is_fresh(row)
        value = _number(row.get("value"))
        if not fresh or session_date is None or value is None:
            excluded.append(series_code)
            continue
        if gate_selection is not None:
            ready_products, expected_session = gate_selection
            if (
                series_code not in ready_products
                or expected_session is None
                or session_date != expected_session
            ):
                excluded.append(series_code)
                continue
        kis = str(row.get("provider") or "").lower() == KIS_NIGHT_PROVIDER
        if kis:
            if not verified_kis_observation(row):
                excluded.append(series_code)
                continue
            verified = verified_kis_comparison(row)
            reference_date = _date_value(row.get("reference_date")) if verified else None
            reference_price = _number(row.get("reference_price")) if verified else None
        else:
            verified, reference_date, reference_price = _verified_session_basis(
                row,
                session_date=session_date,
            )
            if not verified or reference_date is None or reference_price is None:
                excluded.append(series_code)
                continue
        contract_code = str(row.get("contract_code"))
        timeframes = None if kis else _validated_timeframes(
            row.get("night_timeframes"),
            series_code=series_code,
            contract_code=contract_code,
            session_date=session_date,
            close=value,
        )
        items.append(
            NightFuturesItem(
                series_code=series_code,
                label=NIGHT_FUTURES_LABELS[series_code],
                value=value,
                change_value=_number(row.get("change_value")) if verified else None,
                change_pct=_number(row.get("change_pct")) if verified else None,
                session_date=session_date,
                contract_code=contract_code,
                exchange=str(row.get("exchange")),
                session_type="NIGHT",
                reference_session=str(row["reference_session"]).upper() if verified else None,
                reference_date=reference_date,
                reference_price=reference_price,
                comparison_semantic=str(row.get("comparison_semantic") or "") if verified else "",
                as_of=str(row.get("retrieved_at") or row.get("session_close") or ""),
                source=str(row.get("source_url") or row.get("provider") or ""),
                night_source_record_id=str(row.get("night_source_record_id")),
                reference_source_record_id=str(row.get("reference_source_record_id")) if verified else None,
                night_source_payload_sha256=(str(row["night_source_payload_sha256"]) if row.get("night_source_payload_sha256") else None),
                reference_source_payload_sha256=(str(row["reference_source_payload_sha256"])
                    if verified and row.get("reference_source_payload_sha256") else None),
                reference_date_contract=str(
                    row.get("reference_date_contract") or "legacy-night-reference-date-contract"
                ),
                expected_reference_date=(
                    _date_value(
                        row.get("expected_reference_date")
                        or row.get("expected_latest_session_date")
                    )
                    or session_date
                ),
                provider_raw_bas_dd=(
                    _date_value(
                        row.get("provider_raw_bas_dd")
                        or row.get("trade_date")
                        or row.get("session_date")
                    )
                    or session_date
                ),
                reference_date_match=(
                    bool(row.get("reference_date_match")) if "reference_date_match" in row else True
                ),
                finality_valid=(
                    bool(row.get("finality_valid")) if "finality_valid" in row else True
                ),
                night_trade_date=_date_value(row.get('night_trade_date')),
                regular_reference_date=_date_value(row.get('regular_reference_date')),
                observation_time_kst=row.get('observation_time_kst'),
                contract_maturity=(
                    str(row.get("contract_maturity") or row.get("expiry"))
                    if row.get("contract_maturity") or row.get("expiry")
                    else None
                ),
                timeframes=timeframes,
                night_price_basis=(
                    KRX_NIGHT_CLOSE_PAIR_ONLY
                    if row.get("night_timeframes") is None
                    and row.get("night_price_basis") == KRX_NIGHT_CLOSE_PAIR_ONLY
                    else None
                ),
                kis_observation=_compact_kis_observation(row, comparison_verified=verified) if kis else None,
            )
        )

    if not items:
        cautions = [
            "한국 야간선물은 최신 완료 세션 데이터를 확인하지 못해 오늘 개장 전 신호에서 제외했습니다."
        ]
    else:
        cautions = [
            f"{NIGHT_FUTURES_LABELS[series_code].replace(' 최근월물', '')} 야간선물은 "
            "최신 세션 확인이 되지 않아 제외했습니다."
            for series_code in excluded
        ]
    return NightFuturesSummary(items=items, cautions=cautions)


def night_futures_context_row(item: NightFuturesItem) -> dict[str, object]:
    if item.kis_observation is not None:
        return {
            **item.kis_observation,
            "label": item.label,
            "as_of": item.as_of,
            "source": item.source,
            "fact_id": NIGHT_FUTURES_FACT_IDS[item.series_code],
            "field_path": "fields.change_pct" if item.change_pct is not None else "fields.value",
            "state": "CURRENT_DIRECTIONAL" if item.change_pct is not None else "CURRENT_OBSERVATION",
        }
    return {
        **{key: value for key, value in item.__dict__.items() if key not in {"timeframes", "kis_observation"}
           and not (key in {'night_trade_date','regular_reference_date','observation_time_kst','night_price_basis'} and value is None)},
        "night_timeframes": (
            item.timeframes.model_dump(mode="json") if item.timeframes is not None else None
        ),
        "fact_id": NIGHT_FUTURES_FACT_IDS[item.series_code],
        "field_path": "fields.change_pct",
        "state": "CURRENT_DIRECTIONAL",
    }


def _compact_kis_observation(row: dict, *, comparison_verified: bool) -> dict:
    from app.services.kis_night_rest import verified_kis_period

    value = dict(row)
    night_comparison = comparison_verified and row.get("reference_session") == "NIGHT"
    value["night_periods"] = {
        key: {**period, "rows": period["rows"][:2 if key == "D" and night_comparison else 1]}
        for key, period in row["night_periods"].items()
        if key == "D" or verified_kis_period(row, key)
    }
    if not comparison_verified:
        if any(row.get(field) is not None for field in ("change_pct", "change_value", "reference_price")):
            value["comparison_reason"] = ("NIGHT_CLOSE_SEMANTIC_OR_IDENTITY_UNVERIFIED"
                if row.get("reference_session") == "NIGHT" else "DAY_CLOSE_SEMANTIC_OR_IDENTITY_UNVERIFIED")
        for field in (
            "change_value", "change_pct", "reference_session", "reference_date", "reference_price",
            "reference_source_record_id", "reference_source_payload_sha256", "comparison_semantic",
            "session_basis_contract", "reference_day_proof",
        ):
            value[field] = None
        if "reference_night_proof" in value:
            value["reference_night_proof"] = None
    return value


def night_futures_timeframe_facts(
    item: NightFuturesItem,
) -> list[dict[str, object]]:
    if item.kis_observation is not None:
        return _kis_timeframe_facts(item)
    if item.timeframes is None:
        return []
    result: list[dict[str, object]] = []
    for frame in (
        item.timeframes.daily,
        item.timeframes.weekly,
        item.timeframes.monthly,
    ):
        if frame is None:
            continue
        fields = frame.model_dump(mode="json")
        fields.update(
            {
                "label": NIGHT_FUTURES_LABELS[item.series_code],
                "state": "CURRENT_DIRECTIONAL",
            }
        )
        result.append(
            {
                "fact_id": frame.fact_id,
                "fact_type": "night_futures_timeframe",
                "as_of_date": frame.reference_date.isoformat(),
                "source": "official_krx_same_contract_history",
                "fields": fields,
            }
        )
    return result


def _kis_timeframe_facts(item: NightFuturesItem) -> list[dict[str, object]]:
    observation = item.kis_observation or {}
    frames = observation.get("night_periods") or {}
    return [
        kis_timeframe_fact(
            frame, series_code=item.series_code, session_date=item.session_date.isoformat(),
            maturity=item.contract_maturity, source=item.source,
            date_convention=observation["provider_date_convention"] if key == "D" else "provider_period_label",
        )
        for key in ("D", "W", "M") if (frame := frames.get(key)) and frame.get("rows")
    ]


def kis_timeframe_fact(frame, *, series_code, session_date, maturity, source,
                       date_convention="provider_period_label"):
    period = frame["period"]
    newest = frame["rows"][0]
    return {
            "fact_id": f"{NIGHT_FUTURES_FACT_IDS[series_code]}:{period.lower()}",
            "fact_type": "night_futures_timeframe",
            "as_of_date": session_date,
            "source": source,
            "fields": {
                **{key: newest[key] for key in ("open", "high", "low", "close", "volume", "provider_raw_date", "period_start", "period_end")},
                "timeframe": {"D": "DAILY", "W": "WEEKLY", "M": "MONTHLY"}[period],
                "status": frame["status"],
                "state": "PERIOD_REFERENCE" if period != "D" else "CURRENT_OBSERVATION",
                "label": NIGHT_FUTURES_LABELS[series_code],
                "series_code": series_code,
                "unit": frame["unit"],
                "contract_code": frame["contract_code"],
                "contract_isin": frame["isin"],
                "contract_maturity": maturity,
                "provider": "kis",
                "source_record_id": frame["source_ref"],
                "source_sha256": frame["raw_payload_sha256"],
                "evidence_class": frame["evidence_class"],
                "provider_date_convention": date_convention,
                "received_at": frame["received_at"],
                "covered_last_session_end_at": frame["covered_last_session_end_at"],
            },
    }


def _is_night_futures_summary_item(value: object) -> bool:
    if isinstance(value, str):
        return "야간선물" in value or any(
            series_code in value for series_code in NIGHT_FUTURES_SERIES
        )
    if not isinstance(value, dict):
        return False
    return bool(
        str(value.get("series_code") or "") in NIGHT_FUTURES_SERIES
        or str(value.get("fact_id") or "").startswith("market:night_futures:")
        or value.get("category") == "kr_night_futures"
    )


def canonicalize_night_futures_market_summary(
    market: object,
) -> dict[str, object]:
    """Project gate-approved returns into summary items without a raw bypass."""
    result = dict(market) if isinstance(market, dict) else {}
    raw_items = result.get("items")
    items = list(raw_items) if isinstance(raw_items, list) else []
    retained = [item for item in items if not _is_night_futures_summary_item(item)]
    summary = summarize_night_futures(result)
    for item in summary.items:
        has_comparison = item.change_pct is not None
        retained.append(
            {
                "contract": NIGHT_FUTURES_SUMMARY_PROJECTION_CONTRACT,
                "fact_id": NIGHT_FUTURES_FACT_IDS[item.series_code],
                "field_path": "fields.change_pct" if has_comparison else "fields.value",
                "series_code": item.series_code,
                "label": f"{NIGHT_FUTURES_LABELS[item.series_code]} 야간선물",
                "value": item.change_pct if has_comparison else item.value,
                "session": item.session_date.isoformat(),
                "expected_reference_date": item.expected_reference_date.isoformat(),
                "provider_raw_bas_dd": item.provider_raw_bas_dd.isoformat(),
                "reference_date_match": item.reference_date_match,
                "finality_valid": item.finality_valid,
                "state": "CURRENT_DIRECTIONAL" if has_comparison else "CURRENT_OBSERVATION",
                **({"provider": item.provider, "unit": "pct" if item.reference_session == "NIGHT" else "INDEX_POINTS",
                    "comparison_reason": item.comparison_reason}
                   if item.kis_observation is not None else {}),
                **({"reference_session": "NIGHT", "comparison_semantic": item.comparison_semantic}
                   if item.reference_session == "NIGHT" else {}),
            }
        )
    result["items"] = retained
    return result


def render_night_futures(summary: NightFuturesSummary) -> str:
    if any(item.series_code not in NIGHT_FUTURES_SERIES for item in summary.items):
        raise ValueError('unconfigured_night_product_in_display')
    if not summary.items:
        return ""
    source_date = summary.source_date
    reference_date = summary.reference_date
    detailed = bool(summary.items) and all(item.timeframes for item in summary.items)
    if any(item.kis_observation is not None for item in summary.items):
        date_label = " · 완료 세션"
    elif detailed:
        date_label = f" · 기준 {source_date:%m/%d}" if source_date is not None else ""
    else:
        date_label = (
            f" · {source_date:%m/%d} 새벽 종료 · {reference_date:%m/%d} 주간장 대비"
            if source_date is not None and reference_date is not None
            else ""
        )
    lines: list[str] = []
    for item in summary.items:
        if item.kis_observation is not None:
            lines.extend(_render_kis_item(item))
            continue
        if item.timeframes is not None:
            maturity = item.timeframes.contract_maturity.replace("-", "")
            lines.append(f"• {item.label} ({maturity})")
            for frame, label in (
                (item.timeframes.daily, "일봉"),
                (item.timeframes.weekly, "주봉"),
                (item.timeframes.monthly, "월봉"),
            ):
                if frame is None:
                    lines.append(f"  - {label}: 자료 부족 (동일 만기 이력 미확보)")
                    continue
                status = {
                    "IN_PROGRESS": "진행중",
                    "SAME_CONTRACT_PARTIAL_PERIOD": "동일만기 일부",
                }.get(frame.status)
                heading = f"{label}({status})" if status else label
                return_text = _timeframe_return_text(frame)
                lines.append(
                    f"  - {heading}: O {frame.open:,.2f} · H {frame.high:,.2f} · "
                    f"L {frame.low:,.2f} · C {frame.close:,.2f}{return_text}"
                )
            continue
        line = f"• {item.label} {item.value:,.2f}"
        if item.change_value is not None:
            line += f" · {item.change_value:+,.2f}pt"
        if item.change_pct is not None:
            line += f" ({item.change_pct:+.2f}%)"
        lines.append(line)
    return f"🌙 한국 야간선물{date_label}\n" + "\n".join(lines)


def _render_kis_item(item: NightFuturesItem) -> list[str]:
    from app.services.kis_night_rest import KIS_NIGHT_POLICY
    from app.services.night_futures_product_scope import PRODUCT_METADATA

    row = item.kis_observation or {}
    start = datetime.fromisoformat(str(row["session_start_at"]))
    end = datetime.fromisoformat(str(row["session_end_at"]))
    name = PRODUCT_METADATA[row["product"]].name
    delivery = f"{int(str(item.contract_maturity)[-2:])}월물"
    line = (f"• {name} {delivery} {item.value:,.2f}pt · {start:%m/%d %H:%M}~{end:%m/%d %H:%M}"
            f" · 한투 표기 {item.provider_raw_bas_dd:%m/%d}")
    if item.change_pct is not None:
        comparison_basis = "직전 야간 종가" if item.reference_session == "NIGHT" else "주간 종가"
        comparison = (f"{item.reference_date:%m/%d} 동일 계약 {comparison_basis} "
                      f"{item.reference_price:,.2f}pt 대비 {item.change_pct:+.2f}%")
    elif row.get("night_provider_policy") == KIS_NIGHT_POLICY:
        comparison = "동일 계약 비교 종가 미확보"
    else:
        comparison = "주간장 대비 미산출 (동일 계약 주간 종가 미확인)"
    states = {"IN_PROGRESS": "진행 중", "PARTIAL_PERIOD": "일부 기간"}
    periods = row["night_periods"]
    frames = " · ".join(
        f"{name} {states.get(periods[key]['status'], '참고')}"
        if key in periods else f"{name} 미확보"
        for key, name in (("W", "주봉"), ("M", "월봉"))
    )
    return [line, f"  {comparison} · {frames}"]


def _timeframe_return_text(frame: KrxNightAggregateBar) -> str:
    if frame.return_pct is None:
        return " · 수익률 산출 불가"
    label = {
        "DAILY": "주간장 대비",
        "WEEKLY": "주간",
        "MONTHLY": "월간",
    }[frame.timeframe]
    return f" · {label} {frame.return_pct:+.2f}%"


def is_night_futures_warning(value: object) -> bool:
    text = str(value or "").lower()
    return "krx_night_futures" in text or "night_session" in text
