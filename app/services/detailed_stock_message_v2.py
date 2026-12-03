"""B2-owned New Buyer and backend timing, with unchanged accepted v1 body rows."""
from dataclasses import dataclass
from decimal import Decimal
import re
from typing import Literal

from app.services.detailed_stock_message_service import (
    DetailedStockMessagePlan, DetailedRow, _render_rows, _row, _source_number, detailed_render,
)
from app.services.production_b2_execution import ProductionB2ExecutionAuthorizationV1, ProductionB2ExecutionAuthorizationV2
from app.services.kr_forward_valuation_message import KrForwardMessagePlan, render as render_kr
from app.services.unified_snapshot_contract import ContractModel, digest
from app.services import new_buyer_v2_contract as b2
from app.services import new_buyer_request_owner as canonical
from app.services.entry_price_basis import frame_matches_price
from app.services.filing_excerpt_display import ordinary_filing_quote, qualitative_filing_excerpt


class DetailedStockMessagePlanV2(ContractModel):
    contract: Literal["accepted-detailed-stock-message-v2"] = "accepted-detailed-stock-message-v2"
    base: DetailedStockMessagePlan | KrForwardMessagePlan
    b2_request: dict
    b2_result: dict
    authorization: ProductionB2ExecutionAuthorizationV2 | ProductionB2ExecutionAuthorizationV1
    rows: tuple[DetailedRow, ...]
    acceptance_sha256: str


@dataclass(frozen=True)
class EntryAssessment:
    """One source-bound presentation result for explanation and final action."""

    quality: str
    reason_code: str
    location: str
    note: str
    next_confirmation: str | None = None
    failure_condition: str | None = None
    warnings: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    confirmed_breakout: bool = False
    invalidation_ref: str | None = None
    invalidation_price: Decimal | None = None
    invalidation_timeframe: str | None = None
    scenario: dict | None = None


def _reported_quarter_rows(packet, base):
    if packet.market != "us":
        return ()
    from app.services.issuer_fiscal_week_policy import QUARTER
    source=base.source_stock
    stock=source["packet"]["stocks"][0]
    groups = {}
    for fact in stock.get("fact_catalog", ()):
        basis = fact["fields"].get("reported_quarter_basis")
        if not basis:
            continue
        entry = source.get("source_graph", {}).get(fact["fact_id"],{})
        current, prior = basis["current_duration"], basis["prior_duration"]
        if (fact["fact_type"] != "earnings_comparison" or basis["contract"] != QUARTER
                or basis["normalization"] != "NONE" or {current, prior} != {"P13W", "P14W"}
                or source.get("fresh_run_id") != base.source_generation_id
                or "canonical:"+fact["fact_id"] not in source.get("comparative_fact_refs", ())
                or entry.get("fact_sha256") != digest(fact)
                or entry.get("occurrences") != fact["fields"]["source_occurrences"]
                or entry.get("quality_receipt_sha256") != fact["quality_receipt_sha256"]
                or basis != fact["field_dependency_receipts"].get("reported_quarter_basis")):
            raise ValueError("detailed_v2_reported_quarter_owner_binding")
        key = current, prior, basis["policy_receipt_sha256"]
        groups.setdefault(key, []).append(fact["fact_id"])
    return tuple(_row("business", "reported-quarter-weeks-" + policy[:12],
        f"공시 기준 전년 동기 비교: 이번 분기 {current[1:-1]}주 vs 전년 분기 {prior[1:-1]}주. "
        "분기 길이를 보정하지 않은 공시 금액 기준이며, 전년 기저에 따라 증가율이 크게 보일 수 있습니다.",
        facts=tuple(sorted(refs)), hashes=(policy,), formatting="as-reported-fiscal-quarter-not-normalized-v1")
        for (current, prior, policy), refs in sorted(groups.items()))


def _us_sr_rows(packet, base, axes, security_id):
    if packet.market != "us":
        return ()
    from decimal import Decimal, InvalidOperation
    from datetime import date, datetime
    import re
    from app.services.dated_multiframe_research import period_end
    from app.services.market_session import us_market_session
    from app.services.us_dated_source_sr import CONTRACT, REFERENCE, valid_reference_lineage
    source = base.source_stock
    chart = source["packet"]["stocks"][0]["chart_context"]
    ref = chart.get("structure", {}).get("price_structure_v3", {})
    if (ref.get("contract") != CONTRACT or ref.get("scope") != "DATED_REFERENCE_ONLY"
            or ref.get("ticker") != packet.ticker or ref.get("security_id") != security_id
            or ref.get("currency") != "USD" or ref.get("adjustment_basis") != "provider_adjusted_price_v1"
            or ref.get("source_generation") != base.source_generation_id
            or ref.get("source_generation") != source.get("fresh_run_id")
            or not isinstance(ref.get("source_plan_sha256"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", ref["source_plan_sha256"])
            or ref.get("eligible_for_current_price") is not False or ref.get("eligible_for_b2_timing") is not False
            or not valid_reference_lineage(ref)
            or ref.get("as_of") != ref.get("completed_sources", {}).get("daily", {}).get("completed")):
        return ()
    # Dated adjusted S/R has its own receipt/session proof, not the isolated
    # technical-view date and not the separate regular_close amount/basis.
    clock = source["packet"].get("source_time_domains", {})
    try:
        observed = datetime.fromisoformat(ref["observed_at"])
        original = datetime.fromisoformat(clock.get("price_source_frozen_at") or clock["started_at"])
        target = date.fromisoformat(ref["as_of"])
        if (observed.utcoffset() is None or original != observed
                or clock.get("run_id") != ref["source_generation"]
                or us_market_session(observed).latest_completed_regular_session_date != date.fromisoformat(ref['target_session'])):
            return ()
        completed = ref["completed_sources"]
        if set(completed) != {"daily", "weekly", "monthly"}:
            return ()
        for tf, proof in completed.items():
            if (proof.get("bar_state") != "COMPLETE" or proof.get("calendar") != "XNYS"
                    or proof.get("completion_owner") != "normalize_completed_bars"
                    or proof.get("source_role") != "adjusted_" + tf
                    or proof.get("completed_count", 0) < 1
                    or date.fromisoformat(proof["completed"]) > target
                    or period_end(date.fromisoformat(proof["label"]), tf, "us").isoformat() != proof["completed"]
                    or not all(isinstance(proof.get(key), str) and re.fullmatch(r"[a-f0-9]{64}", proof[key])
                        for key in ("receipt_sha256", "normalized_sha256", "original_rows_sha256", "completed_rows_sha256"))):
                return ()
        facts = {f["fact_id"]: f for f in source["packet"]["stocks"][0].get("fact_catalog", ())}
        bound = any(node.get("source") == "sealed_stock_roles" and node.get("ticker") == packet.ticker
            and node.get("fact_sha256") == digest(facts.get(fact_id))
            and all(node.get("roles", {}).get("adjusted_" + tf, {}).get(key) == proof[key]
                for tf, proof in completed.items() for key in ("receipt_sha256", "normalized_sha256"))
            for fact_id, node in source.get("source_graph", {}).items())
        if not bound:
            return ()
    except (KeyError, TypeError, ValueError):
        return ()
    rows = []
    for zone in ref.get("zones", ())[:4]:
        labels = {"support": "지지", "resistance": "저항"}
        refs = zone.get("source_refs", [])
        if (zone.get("side") not in labels or not refs
                or not all(isinstance(x, str) and REFERENCE.fullmatch(x) for x in (zone.get("id"), *refs))):
            continue
        try:
            low, high = Decimal(zone["low"]), Decimal(zone["high"])
        except (InvalidOperation, KeyError, TypeError):
            continue
        if not low.is_finite() or not high.is_finite() or not 0 < low <= high:
            continue
        number = f"${low:,.2f}–${high:,.2f}"
        if low < Decimal("0.01") or low != high and format(low, ".2f") == format(high, ".2f"):
            number = f"${low:f}–${high:f}"
        tier = {"near": "가까운 ", "major": "주요 구조 "}.get(zone.get("tier"), "")
        rows.append(_row("price", zone["id"],
            f"참고 {tier}{labels[zone['side']]}: {number}",
            facts=(zone["id"], *refs), hashes=(digest(ref),),
            formatting="dated-us-reference-zone-v2"))
    if not rows:
        return ()
    excluded = f" · {ref['target_session']} 해당 일봉 불일치 제외" if ref.get('latest_daily_exclusion') else ''
    heading = _row("price", "dated-us-sr-context",
        f"참고 지지·저항: {ref['as_of']} 완료 조정봉 · USD{excluded}\n"
        "완료봉의 참고 지지·저항입니다. 현재가 손익비는 별도의 ENTRY 적격 목표로 계산합니다.",
        facts=tuple(dict.fromkeys(value for row in rows for value in row.source_fact_ids)),
        hashes=(digest(ref),), formatting="dated-us-reference-context-v2")
    return (heading, *rows)



def _selected_support_row(packet, base, timing, security_id, *, new_buyer=None, price_session=None,
                          entry_context=None):
    """Keep the accepted tactical selection separate from a V3 structural zone."""
    accepted = base.accepted_calibration
    entries = accepted.entries
    refs = entries.get("tactical_watch_basis") or []
    if (timing["state"] not in {"WAIT_FOR_ZONE", "FAVORABLE_NOW"}
            or timing["reason"] != "EXACT_SELECTED_ZONE_RELATION"
            or timing["selected"] != accepted.decision.get("tactical_choice")
            or entries.get("tactical_watch_status") != "RESOLVED"
            or base.valuation.security_id != security_id
            or len(refs) != 1 or refs[0] not in timing["evidence_refs"]):
        return None
    if entry_context is not None:
        from app.services.entry_candidate_basis import assess_entry_candidates
        catalog = assess_entry_candidates(entry_context, ticker=packet.ticker,
            security_id=security_id, source_generation_id=base.source_generation_id)
        if not any(row['candidate_id'] == timing['selected'] and row['eligible'] for row in catalog):
            return None
    ref = refs[0]
    matches = [row for row in packet.evidence if row.ref_id == ref and row.label == "chart_support_zone"]
    if len(matches) != 1 or not matches[0].source_ref.startswith("stock.fact_catalog."):
        return None
    evidence = matches[0]
    fact_id = evidence.source_ref.removeprefix("stock.fact_catalog.")
    source = base.source_stock
    stock = source["packet"]["stocks"][0]
    quote = stock["current_price_context"]
    try:
        fact, node, low_reg, low = _source_number(fact_id, "fields.zone_low", source)
        _, _, high_reg, high = _source_number(fact_id, "fields.zone_high", source)
    except (KeyError, ValueError):
        return None
    currency = {"kr": "KRW", "us": "USD"}[packet.market]
    timeframe = fact["fields"].get("timeframe")
    labels = {"daily": "일봉", "weekly": "주봉", "monthly": "월봉"}
    frame = stock["chart_context"].get("timeframes", {}).get(timeframe, {})
    basis = quote.get("price_basis")
    session = price_session
    price = dict(value=quote.get("current_price"), currency=quote.get("currency"),
                 basis=basis, as_of=quote.get("as_of_date"))
    from app.services.new_buyer_base_contract import number
    if (fact["fact_type"] != "chart_support_zone"
            or fact.get("source") not in {"deterministic_ohlcv_structure", "price_structure_wave_fibonacci_v3"}
            or (fact.get("source") == "price_structure_wave_fibonacci_v3"
                and (not fact["fields"].get("price_anchor_refs") or not fact["fields"].get("confirmation_bar")
                     or fact["fields"].get("entry_role") != "support"))
            or node.get("ticker") != packet.ticker or not evidence.source_time
            or evidence.source_time.subject_ticker != packet.ticker
            or evidence.source_time.canonical_fact_sha256 != digest(fact)
            or fact["as_of_date"] != evidence.as_of or evidence.as_of != session
            or not frame_matches_price(dict(frame, currency=fact["fields"].get("currency")),
                                       timeframe=timeframe, frame_as_of=frame.get("as_of_date"),
                                       price=price, session=session)
            or source["fresh_run_id"] != source["packet"]["source_time_domains"]["run_id"]
            or timeframe not in labels or frame.get("quality") != "available"
            or (basis, frame.get("price_basis")) not in {
                ("adjusted_close", "adjusted"), ("unadjusted_close", "unadjusted"), ("regular_close", "unadjusted")}
            or any(value != currency for value in (fact["fields"].get("currency"), quote.get("currency"),
                entries.get("tactical_currency"), low_reg["unit"], high_reg["unit"]))
            or number(low) != number(entries.get("tactical_watch_low"))
            or number(high) != number(entries.get("tactical_watch_high"))
            or not 0 < low <= high):
        return None
    from app.services.price_structure_v3_renderer_service import _price_display

    basis_label = "조정봉" if basis == "adjusted_close" else "비조정봉"
    period = f"{session} {labels[timeframe]}·{basis_label}"
    if timeframe != "daily" and frame.get("as_of_date") != session:
        period = f"{session} 평가·{frame['as_of_date']} {labels[timeframe]} 완료봉·{basis_label}"
    text = f"진입 관찰 지지 구간({period}): " \
           f"{_price_display(low, currency)}–{_price_display(high, currency)}"
    if new_buyer == "AVOID":
        text += " (가격 관찰 참고, 신규 매수 권고 아님)"
    return _row("price", "accepted-tactical-support", text, facts=(ref,),
        hashes=(digest(fact), digest(node), digest(low_reg), digest(high_reg)),
        numeric=(fact_id + ":fields.zone_low", fact_id + ":fields.zone_high"),
        formatting="accepted-tactical-support-registry-v1")


def _completed_price_session(packet, base, security_id):
    """Read the calendar-owned target from the already accepted source stock."""
    from datetime import date

    projection = base.source_stock.get("completed_session_current_price")
    if projection is None:
        return None
    if (projection.get("generation_id") != base.source_generation_id
            or projection.get("market") != packet.market
            or projection.get("ticker") != packet.ticker
            or projection.get("canonical_security_id") != security_id):
        raise ValueError("detailed_v2_price_session_identity_mismatch")
    session = projection.get("target_session")
    if not isinstance(session, str) or date.fromisoformat(session).isoformat() != session:
        raise ValueError("detailed_v2_price_session_required")
    return session


def _entry_gap_details(catalog, context, selected):
    """Separate no usable candidate, selection gaps, and incompatible data."""
    candidate = next((row for row in catalog if row['candidate_id'] == selected), None)
    if any(row['eligible'] for row in catalog):
        if candidate is None or not candidate['eligible']:
            return ('ELIGIBLE_NOT_SELECTED', '적격 지지 후보가 있으나 선택된 진입 구간 확인 필요',
                    '적격 완료봉 지지 후보 선택과 기준가격 위치 확인')
        return ('SELECTED_RELATION_UNCONFIRMED', '선택 지지와 기준가격의 위치 관계 확인 필요',
                '선택 지지와 같은 가격 기준의 위치 관계 확인')
    rows = ([candidate] if candidate is not None else
            context.get('entry_candidate_diagnostics') or catalog)
    reason_sets = [set(row.get('failure_reasons', [])) for row in rows]
    common = set.intersection(*reason_sets) if reason_sets else set()
    # A shared price/frame problem explains why every candidate failed. Avoid
    # replacing it with incidental gaps in an unrelated reference candidate.
    reasons = common or {code for codes in reason_sets for code in codes}
    if (context.get('reference_only_support_reason') == 'NO_QUALIFIED_STRUCTURE_V3_REFERENCE_ONLY'
            and not (reasons - {'STORED_PRICE_RULE_REFERENCE_ONLY',
                                'V3_COMPLETED_FRAME_BASIS_MISSING','SOURCE_USE_OR_CURRENCY_INELIGIBLE'})):
        return ('NO_ELIGIBLE_SUPPORT', '완료봉의 적격 지지 후보 없음 · 표시된 V3 지지는 참고 전용',
                '같은 가격 기준의 적격 지지 후보 형성 확인')
    labels = (
        ({'PRICE_STATEMENT_INVALID_JSON', 'DAILY_STATEMENT_INVALID_JSON',
          'ZONE_STATEMENT_INVALID_JSON', 'SUPPORT_STATEMENT_INVALID_JSON'},
         '가격·차트 근거 JSON 형식 손상'),
        ({'PRICE_STATEMENT_NOT_OBJECT', 'DAILY_STATEMENT_NOT_OBJECT',
          'ZONE_STATEMENT_NOT_OBJECT', 'SUPPORT_STATEMENT_NOT_OBJECT'},
         '가격·차트 근거의 구조화 형식 확인 필요'),
        ({'SOURCE_GENERATION_MISMATCH'}, '가격 기준 확인 필요 — 수집 실행 연결 불일치'),
        ({'TICKER_MISMATCH', 'SECURITY_MISMATCH', 'SECURITY_IDENTITY_MISSING'},
         '가격 기준 확인 필요 — 종목·증권 연결 불일치'),
        ({'DAILY_FRAME_UNAVAILABLE', 'PRICE_EVIDENCE_MISSING'}, '일봉 데이터 부족'),
        ({'DAILY_FRAME_PRICE_INVALID', 'SUPPORT_FRAME_PRICE_INVALID'}, '완료봉 종가 자료 확인 필요'),
        ({'DAILY_FRAME_CURRENCY_MISMATCH', 'SUPPORT_FRAME_CURRENCY_MISMATCH',
          'PRICE_CURRENCY_MISMATCH', 'ZONE_CURRENCY_MISMATCH'}, '가격 기준 확인 필요 — 통화 불일치'),
        ({'DAILY_FRAME_PRICE_BASIS_MISMATCH', 'SUPPORT_FRAME_PRICE_BASIS_MISMATCH',
          'PRICE_BASIS_MISMATCH', 'ZONE_PRICE_BASIS_MISMATCH'}, '가격 기준 확인 필요 — 조정 기준 불일치'),
        ({'DAILY_FRAME_SESSION_MISMATCH', 'PRICE_SESSION_MISMATCH'},
         '가격 기준 확인 필요 — 완료 거래일과 가격·차트 세션 불일치'),
        ({'ZONE_SESSION_MISMATCH'}, '가격 기준 확인 필요 — 완료 거래일과 지지·차트 세션 불일치'),
        ({'DAILY_FRAME_CLOSE_MISMATCH', 'PRICE_VALUE_MISMATCH'},
         '가격 기준 확인 필요 — 기준가격과 일봉 종가 연결 확인 필요'),
        ({'SUPPORT_TIMEFRAME_MISSING_OR_MISMATCH'}, '지지 봉 기간 미확정'),
        ({'DAILY_FRAME_INCOMPLETE', 'SUPPORT_FRAME_INCOMPLETE'}, '완료되지 않은 봉은 진입 근거에서 제외'),
        ({'DAILY_FRAME_EVALUATION_MISMATCH', 'SUPPORT_FRAME_EVALUATION_MISMATCH',
          'SUPPORT_FRAME_SESSION_MISMATCH', 'SUPPORT_FRAME_CLOSE_MISMATCH'},
         '가격 기준 확인 필요 — 완료봉과 현재 평가일 연결 확인 필요'),
        ({'STORED_PRICE_RULE_REFERENCE_ONLY'}, '등록 가격 규칙은 완료봉 지지 근거가 아님'),
        ({'V3_COMPLETED_FRAME_BASIS_MISSING'}, '참고 지지의 완료봉·가격 기준 연결 없음'),
        ({'PRICE_ENTRY_DENIED', 'DAILY_ENTRY_DENIED', 'SUPPORT_ENTRY_DENIED',
          'SUPPORT_FRAME_ENTRY_DENIED'}, '현재 적격 지지 구간 없음'),
        ({'ZONE_BOUNDS_MISMATCH', 'ZONE_VALUE_INVALID'}, '선택 구간과 원본 지지 가격 연결 확인 필요'),
        ({'SUPPORT_EVIDENCE_MISSING_OR_UNSUPPORTED', 'ZONE_EVIDENCE_MISSING_OR_DUPLICATE',
          'SUPPORT_FRAME_UNAVAILABLE'}, '선택된 지지 근거 또는 완료봉 자료 부족'),
    )
    notes = [text for codes, text in labels if reasons & codes]
    unavailable_codes = {'STORED_PRICE_RULE_REFERENCE_ONLY', 'V3_COMPLETED_FRAME_BASIS_MISSING',
        'PRICE_ENTRY_DENIED', 'DAILY_ENTRY_DENIED', 'SUPPORT_ENTRY_DENIED',
        'SUPPORT_FRAME_ENTRY_DENIED', 'SOURCE_USE_OR_CURRENCY_INELIGIBLE',
        'SUPPORT_EVIDENCE_MISSING_OR_UNSUPPORTED', 'ZONE_EVIDENCE_MISSING_OR_DUPLICATE',
        'SUPPORT_FRAME_UNAVAILABLE'}
    if reasons - unavailable_codes:
        return ('DATA_INCOMPATIBLE', ' · '.join(notes[:2]) or '가격·완료봉 근거 연결 확인 필요',
                '가격·완료봉 자료의 연결을 확인한 뒤 진입 위치 재평가')
    note = '현재 적격 지지 구간 없음'
    specific = [value for value in notes if value != note]
    if specific:
        note += ' · ' + ' · '.join(specific[:2])
    return ('NO_ELIGIBLE_SUPPORT', note, '완료봉에 근거한 적격 지지 구간 확보 후 진입 위치 확인')


def _entry_gap_note(catalog, context, selected):
    return _entry_gap_details(catalog, context, selected)[1]


def _entry_assessment(model_input, timing, context, market, session):
    """Assess the frozen B context once, without promoting reference-only zones."""
    from app.services.new_buyer_base_contract import number
    from app.services.new_buyer_input_owner import _statement, tactical_catalog

    location, warnings, failure = None, [], None
    invalidation_ref, invalidation_price, invalidation_timeframe = None, None, None
    scenario = None

    def assessed(quality, code, note, refs=(), confirmation=None):
        refs = tuple(sorted(refs))
        return EntryAssessment(quality=quality, reason_code=code,
            location=location or '진입 판단: ' + note, note=note,
            next_confirmation=confirmation, failure_condition=failure,
            warnings=tuple(warnings), evidence_refs=refs,
            confirmed_breakout=_confirmed_breakout(context, refs),
            invalidation_ref=invalidation_ref, invalidation_price=invalidation_price,
            invalidation_timeframe=invalidation_timeframe, scenario=scenario)

    if context is None:
        return assessed('INSUFFICIENT_EVIDENCE', 'CONTEXT_MISSING', '진입 근거 상세 없음')
    if (digest(context) != model_input["authority_digests"]["context"]
            or context["ticker"] != model_input["ticker"]
            or context["source_evidence_binding"]["source_generation_id"] != model_input["source_generation"]):
        raise ValueError("detailed_v2_entry_context_mismatch")
    if session is None:
        return assessed('INSUFFICIENT_EVIDENCE', 'SESSION_MISSING', '완료 거래일 근거 확인 필요')
    if context["current_price"].get("as_of") not in (None, session):
        return assessed('INSUFFICIENT_EVIDENCE', 'PRICE_SESSION_MISMATCH',
            '완료 거래일과 가격·차트 세션 불일치',
            confirmation='완료 거래일과 가격·차트 자료의 기준일 일치 확인')
    catalog = tactical_catalog(context, model_input["ticker"], model_input["security_id"],
                               source_generation_id=model_input['source_generation'])
    candidate = next((r for r in catalog if r["candidate_id"] == timing["selected"]), None)
    if not candidate or timing["relation"] == "UNRESOLVED" or not candidate["relation_basis_proven"]:
        code, note, confirmation = _entry_gap_details(catalog, context, timing['selected'])
        return assessed('INSUFFICIENT_EVIDENCE', code, note, confirmation=confirmation)
    location = "가격 위치: 선택된 관찰 지지 구간 " + {
        "INSIDE": "안", "ABOVE": "위", "BELOW": "아래 — 구조 재확인"}[timing['relation']]
    permissions = {r["ref_id"] for r in context["source_use_projection"]["source_permissions"]
                   if "ENTRY" in r["allowed_uses"]}
    quote = context["current_price"]
    currency = {"kr": "KRW", "us": "USD"}[market]
    price = number(quote.get("value"))
    daily_id = "canonical:chart:daily"
    evidence = {r["ref_id"]: r for r in context["decision_evidence"]
                if r["ref_id"] in permissions and (r["as_of"] == session or
                    r["ref_id"] in {"canonical:chart:weekly", "canonical:chart:monthly"}
                    and frame_matches_price(_statement(r), timeframe=r["ref_id"].rsplit(":", 1)[1],
                                            frame_as_of=r["as_of"], price=quote, session=session))}
    def matching_frame(frame):
        row = evidence.get("canonical:chart:" + str(frame), {})
        return frame_matches_price(_statement(row), timeframe=frame, frame_as_of=row.get("as_of"),
                                   price=quote, session=session)

    frames = {_statement(evidence.get(ref, {})).get("timeframe") for ref in candidate["evidence_refs"]}
    if (not set(timing["evidence_refs"]) <= evidence.keys() or quote.get("as_of") != session
            or quote.get("currency") != currency or not matching_frame("daily")
            or not frames or not all(matching_frame(frame) for frame in frames)):
        return assessed('INSUFFICIENT_EVIDENCE', 'ENTRY_FRAME_UNLINKED',
            '같은 세션·가격 기준의 진입 품질 근거 없음',
            confirmation='선택 지지·완료봉·기준가격의 연결 확인')
    refs = set(timing["evidence_refs"]) | {daily_id} | {"canonical:chart:" + f for f in frames}
    low, high = number(candidate["low"]), number(candidate["high"])
    from app.services.entry_candidate_basis import selected_entry_scenario
    scenario = selected_entry_scenario(context, candidate)
    if scenario is not None or 'selected_entry_scenario' in model_input:
        if scenario != model_input.get('selected_entry_scenario'):
            raise ValueError('detailed_selected_scenario_mismatch')
    if scenario:
        proof = scenario['evidence_ref']
        refs.add(proof)
        stop = number(scenario.get('invalidation'))
        frame = scenario['timeframe']
        if stop is not None and frame in ('daily', 'weekly') and 0 < stop < low:
            invalidation_ref, invalidation_price, invalidation_timeframe = proof, stop, frame
            failure = ('완료 주봉 종가가 선택 무효화선 아래면 구조 재검토' if frame == 'weekly'
                       else '선택 무효화선 아래 완료 일봉 종가 2회 연속, 또는 해당 선 아래 종가와 거래량비율 1.2배 이상·분산 매도 동반 시 구조 재검토')
        else:
            stop = None
        status = scenario.get('status')
        if stop is not None and (price <= stop or status in ('hard_invalid', 'accelerated_invalid')):
            return assessed('BLOCKED', 'SELECTED_SUPPORT_INVALID', '현재 기준선 대비 선택 지지 위험', refs,
                            '선택 구조와 완료봉 종가 재평가')
        if status in ('recovered_review', 'lower_timeframe_review', 'higher_timeframe_review'):
            return assessed('CAUTION', 'SELECTED_WEEKLY_CONFIRMATION', '선택 주봉 구조 확인 필요', refs,
                            '다음 완료 주봉과 선택 기준선의 관계 확인')
        if scenario.get('active_obstacle') or scenario.get('current_overlap'):
            return assessed('CAUTION', 'SUPPORT_RESISTANCE_OVERLAP', '현재가 기준 적격 저항 중첩', refs,
                            '현재 저항 중첩의 해소 확인')
        if scenario.get('band_overlap'):
            warnings.append('가정 지지 접근 구간의 저항 중첩')
        if scenario.get('band_reason') == 'INTERMEDIATE_ROLE_UNCONFIRMED':
            warnings.append('하단 가정 진입 시 중간 구조의 역할 미확정')
        if scenario.get('possible_current_barrier') is not None:
            warnings.append('현재 목표보다 가까운 역할 미확정 구간도 관찰 필요')
        state_ref = 'canonical:chart:structure:state'
        state = _statement(evidence.get(state_ref, {}))
        reasons = set(state.get('reasons', ()))
        if 'distribution' in reasons:
            return assessed('CAUTION', 'COMMON_CHART_RISK', '분산 매도 수급', refs | {state_ref}, '실제 매도 압력 해소 확인')
        # Near resistance is a price observation, not another independent
        # veto on an already calculated favorable risk/reward.
        upside = number(scenario.get('current_upside_pct'))
        if upside is not None and upside <= 2:
            warnings.append('근접 저항: 상승 여력과 무효화 위험폭 함께 검토')
        if status == 'wick_only_review':
            warnings.append('저가는 기준선 아래였지만 완료 종가는 기준선 이상')
        if scenario.get('observed_support_reclaim'):
            warnings.append('지지 확인 이후 현재 고정 구간 하단 기준 종가 이탈·재회복 관측')
        # A global breakout may belong to a different candidate. Do not use
        # it as the selected scenario's own confirmation.
        target, ratio = number(scenario.get('current_target')), number(scenario.get('current_rr'))
        rating = scenario.get('classification')
        if (stop is None or target is None or not stop < price < target or ratio is None or ratio <= 0
                or rating not in ('attractive', 'conditional', 'poor_chase')):
            return assessed('INSUFFICIENT_EVIDENCE', 'CURRENT_PRICE_RISK_REWARD_MISSING',
                            '선택 지지의 현재가 손익비 미산출', refs, '유효한 무효화선과 가까운 저항 확인')
        if rating == 'attractive':
            return assessed('SUPPORTED', 'CURRENT_PRICE_RISK_REWARD_ATTRACTIVE', '선택 지지의 현재가 손익비가 지지함', refs)
        return assessed('CAUTION', 'CURRENT_PRICE_RISK_REWARD_' + rating.upper(),
                        '현재가 손익비가 조건부' if rating == 'conditional' else '현재가 추격 손익비가 불리함',
                        refs, '선택 지지와 손익비 2배 가격 조건 재확인')
    rr_ref = "canonical:chart:structure:risk_reward:current_price"
    inv_ref = "canonical:chart:structure:invalidation"
    inv = _statement(evidence.get(inv_ref, {}))
    linked_invalidation = (evidence.get(inv_ref, {}).get("label") == "chart_invalidation"
        and inv.get("chart_only") is True and inv.get("timeframe") in frames
        and inv.get("currency") == currency and number(inv.get("support_low")) == low
        and number(inv.get("price")) is not None and 0 < number(inv["price"]) < low)
    if linked_invalidation:
        refs.add(inv_ref)
        invalidation_ref, invalidation_price = inv_ref, number(inv['price'])
        invalidation_timeframe = inv['timeframe']
        frame_label = {"daily": "일봉", "weekly": "주봉", "monthly": "월봉"}[inv['timeframe']]
        # These are the existing producer's rule thresholds, not observed prices.
        failure = (
            '완료 일봉 종가가 선택 무효화선 아래에서 2회 연속 마감하거나, '
            '해당 선 아래 종가에 거래량비율 1.2배 이상·분산 매도가 함께 확인되면 구조 재검토'
            if inv['timeframe'] == 'daily' else
            '완료 주봉 종가가 선택 무효화선 아래면 구조 재검토'
            if inv['timeframe'] == 'weekly' else f'선택 {frame_label}의 무효화 조건 충족 시 구조 재검토')
        if inv.get("status") in {"hard_invalid", "accelerated_invalid"}:
            note = "해당 지지의 차트 무효화 조건 충족"
            frame = {"daily": "일봉", "weekly": "주봉"}.get(inv.get("trigger_timeframe"))
            dates = inv.get("trigger_dates")
            if frame and isinstance(dates, list) and dates:
                note += f" · 완료 {frame} 기준일 " + ", ".join(str(day) for day in dates)
            return assessed('BLOCKED', 'SELECTED_SUPPORT_INVALID', note, refs,
                            '무효화된 선택 지지의 구조 재평가')
        if inv.get("status") in {"higher_timeframe_review", "lower_timeframe_review", "recovered_review"}:
            weekly = f"완료 주봉(기준일 {inv['weekly_bar_date']})" if inv.get("weekly_bar_date") else "완료 주봉"
            if inv["status"] == "higher_timeframe_review":
                return assessed('CAUTION', 'LEGACY_CROSS_FRAME_COMPARISON',
                    f"{weekly}과 현재 선택 일봉 기준선의 위치 비교 · 과거 지지 이탈 여부 미확인",
                    refs)
            elif inv["status"] == "recovered_review":
                note = f"{weekly} 종가는 현재 선택 지지의 무효화선 아래 · 현재 일봉 종가는 해당 선 이상"
            else:
                note = "선택 주봉 지지에 대한 일봉 경고 · 주봉 무효화는 완료 주봉 확인 필요"
            return assessed('CAUTION', 'SELECTED_WEEKLY_CONFIRMATION', note, refs,
                            '다음 완료 주봉 종가가 선택 지지 무효화선 이상인지 확인')
        if inv.get("status") == "wick_only_review":
            return assessed('CAUTION', 'WICK_ONLY', '저가는 현재 무효화선 아래였지만 종가는 해당 선 이상',
                            refs, '다음 완료 일봉 종가의 무효화선 유지 확인')
        if (inv.get('status') == 'intact' and inv.get('timeframe') == 'daily'
                and inv.get('comparison_basis') == 'CURRENT_SELECTED_SUPPORT'
                and inv.get('historical_break_evidence') == 'NOT_ESTABLISHED'
                and inv.get('hard_weekly') is True):
            weekly = f"완료 주봉(기준일 {inv['weekly_bar_date']})" if inv.get('weekly_bar_date') else '완료 주봉'
            warnings.append(f"{weekly} 종가는 현재 선택 일봉의 무효화선 아래 · 과거 지지 이탈 여부 미확인")
    for ref, row in evidence.items():
        fields = _statement(row)
        if fields.get("currency") != currency:
            continue
        if (ref.startswith("canonical:chart:structure:nearest_resistance:") and
                row["label"] == "chart_resistance_zone" and matching_frame(fields.get("timeframe"))):
            floor, ceiling = number(fields.get("zone_low")), number(fields.get("zone_high"))
            if None not in (floor, ceiling) and 0 < floor <= ceiling and floor <= high and low <= ceiling:
                return assessed('CAUTION', 'SUPPORT_RESISTANCE_OVERLAP', '관찰 지지 구간과 저항이 겹침',
                    refs | {ref, "canonical:chart:" + fields["timeframe"]}, '선택 지지와 저항의 중첩 해소 확인')
    rr = _statement(evidence.get(rr_ref, {}))
    # These are the structure producer's price/volume conclusions on the bound
    # chart. Its HOLDER and hypothetical support-entry scenarios are not signals here.
    state_ref = "canonical:chart:structure:state"
    state = _statement(evidence.get(state_ref, {})) if evidence.get(state_ref, {}).get("label") == "chart_state" else {}
    reasons = state.get("reasons", ())
    if state.get("state") == "WAIT" and state.get("user_semantics") == "price_structure_wait_not_sell_command":
        conditions = {"support_resistance_overlap": ("지지·저항 중첩", "선택 지지와 저항의 중첩 해소 확인"),
            "strong_or_medium_resistance_within_2pct": ("근접 저항",
                "가까운 저항까지 간격 2% 초과 또는 저항 위 2회 연속 종가·거래량비율 1.2배 이상 확인"),
            "distribution": ("분산 매도 수급", "분산 매도 분류 해소 확인"),
            "rr_below_1_5": ("현재가 손익비 주의", "현재가 손익비 2배 이상 확인(기존 진입 검토 기준)")}
        notes = [text[0] for code, text in conditions.items() if code in reasons]
        if notes:
            confirmation = ' · '.join(text[1] for code, text in conditions.items() if code in reasons)
            return assessed('CAUTION', 'PRICE_STRUCTURE_WAIT', "가격 구조 확인 필요: " + ", ".join(notes),
                            refs | {state_ref}, confirmation)
    if (evidence.get(rr_ref, {}).get("label") == "chart_risk_reward_current_price"
            and rr.get("currency") == currency and rr.get("rr_basis") == rr.get("scenario") == "current_price"
            and number(rr.get("entry")) == price and number(rr.get("ratio")) is not None
            and number(rr.get("invalidation")) is not None and number(rr.get("target")) is not None
            and 0 < number(rr["invalidation"]) < price < number(rr["target"]) and number(rr["ratio"]) > 0):
        rating = rr.get("classification")
        if rating in ("attractive", "conditional", "poor_chase"):
            if rating == "attractive" and not (linked_invalidation and inv.get("status") == "intact"
                    and number(inv["price"]) == number(rr["invalidation"])):
                return assessed('INSUFFICIENT_EVIDENCE', 'RISK_REWARD_INVALIDATION_UNLINKED',
                    '현재가 손익비와 선택 지지의 무효화 근거 연결 부족', refs | {rr_ref},
                    '선택 지지 무효화선과 현재가 손익비 기준의 일치 확인')
            note = {"attractive":"현재가 기준 손익비 근거가 지지함", "conditional":"현재가 기준 손익비가 조건부임",
                    "poor_chase":"현재가 기준 추격 손익비가 불리함"}[rating]
            if (state.get("state") == "CONFIRM_ENTRY" and state.get("user_semantics") == "confirmed_breakout_not_buy_command"
                    and {"two_close_breakout", "volume_ratio_confirmed"}.issubset(reasons)):
                note += " · 종가 돌파와 거래량 확인"
                refs.add(state_ref)
            return assessed('SUPPORTED' if rating == 'attractive' else 'CAUTION',
                'CURRENT_PRICE_RISK_REWARD_' + rating.upper(), note, refs | {rr_ref},
                None if rating == 'attractive' else '현재가 손익비 2배 이상 확인(기존 진입 검토 기준)')
    return assessed('INSUFFICIENT_EVIDENCE', 'CURRENT_PRICE_RISK_REWARD_MISSING',
        '현재가 기준의 적격 손익비·확인 근거 부족', refs,
        '현재가·선택 지지 무효화선·가까운 저항을 연결한 손익비 확인')


def _entry_quality(model_input, timing, context, market, session):
    """Compatibility view of the single assessment used by production rendering."""
    result = _entry_assessment(model_input, timing, context, market, session)
    return result.quality, ' · '.join((result.note, *result.warnings)), result.evidence_refs


def _buyer_action(stance, relation, quality, *, reason_class=None, confirmed_breakout=False,
                  assessment=None, technical=None):
    if stance == "AVOID":
        return "신규 매수 회피"
    structural_review = relation == "BELOW" or quality == "BLOCKED"
    review = ("현재 기준선 대비 선택 지지 구조 재검토" if assessment and assessment.scenario
              else "지지 이탈 구조 재검토")
    if stance == "WAIT":
        reasons = {
            "BUSINESS_MIXED": "사업 근거 혼재 해소 대기",
            "ECONOMIC_UNCERTAINTY": "구체적 기업·가격 불확실성 확인 대기",
            "BUSINESS_GATE_NOT_MET": "사업 근거 확인 대기",
            "BUSINESS_EVIDENCE_UNCERTAINTY": "사업 근거의 불확실성 해소 대기",
            "VALUATION_UNRESOLVED": "가치평가 자료 확인 대기",
            "VALUATION_NEUTRAL": "가치평가 매력 개선 대기",
            "VALUATION_BURDENSOME": "가치평가 부담 완화 대기",
            "CONFIDENCE_UNCERTAINTY": "판단을 제한하는 근거 확인 대기",
        }
        action = reasons.get(reason_class, "신규매수 판단 근거 확인 대기")
        return action + " · " + review if structural_review else action
    if structural_review:
        return review
    if technical is not None and quality == 'SUPPORTED' and relation in {'INSIDE', 'ABOVE'}:
        state, change = technical.get('state'), technical.get('change')
        if state == 'ADVERSE':
            return '기술지표 개선 또는 확인 신호 대기'
        # State is the current entry-relevant judgment. Change is explanatory,
        # not a second veto. MIXED expresses meaningful conflict, not failure
        # to satisfy an independent approval flag.
        if state == 'MIXED':
            return '조건부 신규 매수 검토 가능'
        if state == 'INSUFFICIENT' and (relation == 'INSIDE' or confirmed_breakout):
            return '조건부 신규 매수 검토 가능 · 기술적 확인 필요'
        if state == 'SUPPORTIVE' and (relation == 'ABOVE' or change == 'DETERIORATING'
                                      or (assessment and getattr(assessment, 'warnings', ()))):
            return '조건부 신규 매수 검토 가능'
        if assessment and assessment.scenario and assessment.scenario.get('status') == 'wick_only_review':
            if state == 'SUPPORTIVE' or confirmed_breakout:
                return '조건부 신규 매수 검토 가능'
            return '완료 종가 회복 유지와 기술지표 개선 확인 대기'
        if relation == 'ABOVE' and confirmed_breakout:
            return '조건부 신규 매수 검토 가능'
    if relation == "ABOVE":
        if confirmed_breakout:
            return "돌파·거래량 확인 완료, 선택된 지지 구간 기준의 진입은 가격 조정 대기"
        return "가격 조정 또는 신규 확인 신호 대기"
    if relation != "INSIDE":
        if assessment is not None and assessment.next_confirmation:
            return assessment.next_confirmation + " 대기"
        return "진입 조건 미확인·대기"
    if quality != 'SUPPORTED' and assessment is not None:
        return (assessment.next_confirmation + ' 대기' if assessment.next_confirmation
                else '추가 확인 조건 미정·대기')
    return "신규 매수 검토 가능" if quality == "SUPPORTED" else "추가 가격 확인 대기"


def _entry_location(model_input, timing, context, market, session):
    return _entry_assessment(model_input, timing, context, market, session).location


def _confirmed_breakout(context, refs):
    """Only a typed confirmation already accepted by _entry_quality can qualify."""
    from app.services.new_buyer_input_owner import _statement

    state_ref = "canonical:chart:structure:state"
    if context is None or state_ref not in refs:
        return False
    row = next((row for row in context["decision_evidence"] if row["ref_id"] == state_ref), {})
    state = _statement(row)
    return (row.get("label") == "chart_state" and state.get("state") == "CONFIRM_ENTRY"
            and state.get("user_semantics") == "confirmed_breakout_not_buy_command"
            and {"two_close_breakout", "volume_ratio_confirmed"}.issubset(state.get("reasons", ())))


def _technical_label(technical):
    state = technical.get('state')
    change = technical.get('change')
    label = {'SUPPORTIVE':'지지', 'MIXED':'혼재', 'ADVERSE':'약화',
             'INSUFFICIENT':'자료 부족'}.get(state, '미산출')
    trend = {'IMPROVING':'최근 회복', 'DETERIORATING':'최근 악화', 'STABLE':'최근 변화 제한'}.get(change)
    if trend:
        return {'ADVERSE':'구조 약세', 'MIXED':'추세 혼재'}.get(state, label) + ' · ' + trend
    return label


def _price_wait_conditions(sc):
    if not sc:
        return ''
    current = ''
    if sc.get('current_rr_reason') == 'ACTIVE_RESISTANCE_OVERLAP':
        current = '선택 지지 접근 또는 현재 저항 중첩 해소 확인'
    elif sc.get('possible_current_barrier') is not None and sc.get('current_rr') is not None:
        current = ('현재가 기준 손익비 불리 · 중간 장벽 역할 확인'
                   if sc.get('classification') == 'poor_chase'
                   else '현재 목표 기준 손익비와 중간 장벽 역할 함께 확인')
    elif sc.get('classification') == 'poor_chase':
        current = '현재가 기준 손익비 불리'
    band = ''
    if sc.get('rr2_intersection') == 'EMPTY':
        band = '선택 지지에도 손익비 2배 구간 없음 · 지지·목표 구조 변화 확인'
    elif sc.get('band_reason') == 'INTERMEDIATE_ROLE_UNCONFIRMED':
        band = '지지 접근 가정의 중간 장벽 역할 확인'
    elif sc.get('band_reason') == 'SUPPORT_RESISTANCE_OVERLAP':
        band = '선택 지지와 저항 중첩 해소 확인'
    return ' · '.join(part for part in (current, band) if part)


def final_entry_action(output, model_input, assessment):
    """One action owner for both detailed and cohort presentation."""
    technical = output.get('technical_assessment')
    action = _buyer_action(output['new_buyer'], output['timing_context']['relation'], assessment.quality,
        reason_class=output['reason_class'], confirmed_breakout=assessment.confirmed_breakout,
        assessment=assessment, technical=technical if b2.c60_technical_input(model_input) else None)
    if technical and technical['state'] == 'ADVERSE':
        if action in {'신규 매수 검토 가능','조건부 신규 매수 검토 가능'}:
            action = '기술지표 개선 또는 확인 신호 대기'
        elif action != '기술지표 개선 또는 확인 신호 대기':
            action += ' · 기술 구조 약세 추가 확인' if technical.get('change') else ' · 기술지표 약화 추가 확인'
    conditions = _price_wait_conditions(getattr(assessment, 'scenario', None))
    if conditions and assessment.quality != 'BLOCKED':
        if output['new_buyer'] in {'WAIT', 'AVOID'}:
            action += ' · 가격 관찰: ' + conditions
        elif action in {'가격 조정 또는 신규 확인 신호 대기', '선택 지지와 손익비 2배 가격 조건 재확인 대기'}:
            action = conditions + ' 대기'
        elif '대기' in action:
            action += ' · 가격 관찰: ' + conditions
    return action


def _entry_lines(output, model_input, entry_context, market, session, *, assessment=None):
    timing = output["timing_context"]
    result = assessment or _entry_assessment(model_input, timing, entry_context, market, session)
    technical = output.get('technical_assessment')
    action = final_entry_action(output, model_input, result)
    reason = {"BUSINESS_MIXED":"사업 근거 혼재", "BUSINESS_GATE_NOT_MET":"사업 근거 요건 미충족",
              "ECONOMIC_UNCERTAINTY":"현재 가격에서 중요한 경제적 불확실성",
              "BUSINESS_EVIDENCE_UNCERTAINTY":"사업 근거 불확실", "VALUATION_UNRESOLVED":"가치평가 근거 부족",
              "CONFIDENCE_UNCERTAINTY":"확신을 제한하는 근거", "ACTIVE_ADVERSE_UNCOMPENSATED":"활성 중대 위험",
              "VALUATION_NEUTRAL":"중립적 가치평가", "VALUATION_BURDENSOME":"부담스러운 가치평가",
              "QUALIFIED_VALUATION_CONTEXT_SUPPORTIVE":"사업과 가치평가 근거가 지지"}.get(
                  output["reason_class"], "신규매수 판단 근거 확인 필요")
    detail = result.location if result.note in result.location else f"{result.location} · {result.note}"
    if result.warnings:
        detail += '\n추가 관찰: ' + ' · '.join(result.warnings)
    if result.next_confirmation:
        detail += '\n가격 확인 조건: ' + result.next_confirmation
    elif result.quality in {'CAUTION', 'INSUFFICIENT_EVIDENCE'}:
        detail += '\n가격 확인 조건: 추가 확인 조건 미정'
    if result.failure_condition:
        detail += '\n구조 재검토 조건: ' + result.failure_condition
    lines = [f"신규매수 근거: {reason}"]
    refs = set(result.evidence_refs)
    if 'economic_reason' in output:
        valuation = output['valuation_context']
        economic_refs = set(valuation['business_evidence_refs'] + valuation['valuation_evidence_refs']
                            + output['reason_evidence_refs'])
        explanation = b2.economic_reason(output['economic_reason'], economic_refs | b2.historical_price_refs(model_input))
        label = {'SUPPORTIVE':'경제적 가격 지지','NEUTRAL':'중립','BURDENSOME':'가격 부담',
                 'UNRESOLVED':'적격 배수 자료 부족'}[valuation['state']]
        lines.append(f'기업·가격 판단: {label} — {_sentence_lines(explanation)}')
        refs.update(economic_refs)
        refs.update(output.get('provider_reference_refs', ()))
    lines.append(detail)
    if technical is not None:
        explanation = b2.technical_reason(technical['reason'], technical['evidence_refs'])
        label = _technical_label(technical)
        lines.append(f'기술지표 판단: {label} — {_sentence_lines(explanation)}')
        refs.update(technical['evidence_refs'])
    lines.append(f'최종 신규매수 행동: {action}')
    return tuple(lines), tuple(sorted(refs))


def _entry_invalidation_row(packet, base, assessment, session):
    """Show an existing selected-support level only through its numeric owner."""
    ref = assessment.invalidation_ref
    if not ref or not ref.startswith('canonical:') or not session:
        return None
    fact_id = ref.removeprefix('canonical:')
    scoped = assessment.scenario is not None
    path = 'fields.entry_scenario.invalidation' if scoped else 'fields.price'
    try:
        fact, node, registry, value = _source_number(fact_id, path, base.source_stock)
    except (KeyError, ValueError):
        return None
    currency = {'kr': 'KRW', 'us': 'USD'}[packet.market]
    fields = fact['fields']
    timeframe = assessment.invalidation_timeframe
    from app.services.new_buyer_base_contract import number
    owner = fields.get('entry_scenario', {}) if scoped else fields
    if (fact['fact_type'] != ('chart_support_zone' if scoped else 'chart_invalidation') or fact['as_of_date'] != session
            or owner.get('chart_only') is not True or fields.get('timeframe') != timeframe
            or fields.get('currency') != currency or registry['unit'] != currency
            or node.get('ticker') != packet.ticker or number(value) != number(assessment.invalidation_price)):
        return None
    from app.services.price_structure_v3_renderer_service import _price_display
    label = {'daily': '일봉', 'weekly': '주봉', 'monthly': '월봉'}[timeframe]
    return _row('price', 'selected-support-invalidation',
        f'선택 지지 무효화선({session} {label}): {_price_display(value, currency)} · 완료봉 조건으로 판정',
        facts=(ref,), hashes=(digest(fact), digest(node), digest(registry)),
        numeric=(fact_id + ':' + path,), formatting='selected-support-invalidation-registry-v1')


def _entry_scenario_row(packet, base, assessment, session):
    from app.services.new_buyer_base_contract import number
    from app.services.price_structure_v3_renderer_service import _price_display
    sc = assessment.scenario
    if not sc or sc['as_of'] != session:
        return None
    ref = sc['evidence_ref']
    fact_id = ref.removeprefix('canonical:')
    hashes, paths, lines = set(), [], []
    unit = {'us':'USD', 'kr':'KRW'}[packet.market]
    def display(key, *, ratio=False, pct=False):
        path = 'fields.entry_scenario.' + key
        owner, dot, field = key.partition('.')
        expected = sc.get(owner)
        if dot:
            expected = expected.get(field) if isinstance(expected, dict) else None
        if expected is None:
            return None
        try:
            f, n, r, value = _source_number(fact_id, path, base.source_stock)
        except (KeyError, ValueError):
            return None
        if (f['fact_type'] != 'chart_support_zone' or f['as_of_date'] != session
                or n.get('ticker') != packet.ticker or f['fields'].get('currency') != unit
                or f['fields']['entry_scenario'].get('chart_only') is not True
                or r['unit'] != ('x' if ratio else 'pct' if pct else unit) or number(value) != number(expected)):
            return None
        hashes.update((digest(f), digest(n), digest(r)))
        paths.append(fact_id + ':' + path)
        return (('2배 미만(반올림 경계)' if number(value) < 2 and f'{value:.2f}' == '2.00'
                 else f'{value:.2f}배') if ratio else f'{value:.2f}%' if pct else _price_display(value, unit))
    def barrier_range(key):
        if sc.get(key) == 'SAME_AS_CURRENT_BARRIER':
            key = 'possible_current_barrier_basis'
        basis = sc.get(key)
        if not isinstance(basis, dict):
            return None
        frame = {'daily':'일봉', 'weekly':'주봉', 'monthly':'월봉'}.get(basis.get('timeframe'))
        low, high = display(key + '.zone_low'), display(key + '.zone_high')
        return f'{frame} {low}–{high}' if frame and low and high else None

    target, rr = display('current_target'), display('current_rr', ratio=True)
    if rr and sc.get('classification') in ('conditional', 'poor_chase') and (number(rr.removesuffix('배')) or 0) >= 2:
        rr = '2배 미만(반올림 경계)'
    reason_labels = {'ACTIVE_RESISTANCE_OVERLAP': '현재가 저항 중첩',
        'SUPPORT_RESISTANCE_OVERLAP': '지지·저항 중첩',
        'INTERMEDIATE_ROLE_UNCONFIRMED': '중간 구조 역할 미확정',
        'RESISTANCE_UNAVAILABLE': '가까운 적격 저항 미확보',
        'INVALIDATION_UNAVAILABLE': '무효화선 미확보',
        'PRICE_AT_OR_BELOW_INVALIDATION': '현재가가 무효화선 이하',
        'invalidation_unavailable': '무효화선 미확보',
        'non_positive_upside_or_downside': '유효 상승·하락폭 없음'}
    if target:
        lines.append('현재가 손익비에 적용한 ENTRY 적격 저항 하단 ' + target + (' · 손익비 ' + rr if rr else ' · 손익비 미산출'))
    elif sc.get('current_rr_reason'):
        lines.append('현재 손익비 미산출: ' + reason_labels.get(sc['current_rr_reason'], '가격 구조 재확인 필요'))
    if target and not rr and sc.get('current_rr_reason'):
        lines.append('미산출 사유: ' + reason_labels.get(sc['current_rr_reason'], '가격 구조 재확인 필요'))
    up, down = display('current_upside_pct', pct=True), display('current_downside_pct', pct=True)
    if up and down:
        lines.append(f'저항까지 상승 여력 {up} · 무효화선까지 하락 위험폭 {down}')
    barrier = display('possible_current_barrier')
    if barrier:
        zone = barrier_range('possible_current_barrier_basis')
        if zone:
            lines.append('현재가 기준 관찰 장벽 ' + zone + ' · 저항 역할 미확정')
        else:
            lines.append(('현재 목표까지 중간 장벽 하단 ' if target else '관찰 장벽 하단 ')
                         + barrier + ' · 저항 역할 미확정')
    current_ceiling = display('current_rr2_ceiling_inward')
    if current_ceiling:
        lines.append('현재 목표 고정 RR 2배 수학적 상한 ' + current_ceiling + ' (관찰 지지 아님)')
    band, ceiling = display('band_target'), display('rr2_ceiling_inward')
    if band and ceiling:
        overlap = sc.get('rr2_intersection')
        a, b = display('rr2_low'), display('rr2_high')
        note = (a + '–' + b if a and b else '표시 정밀도보다 좁음' if overlap == 'BELOW_DISPLAY_PRECISION'
                else '교집합 없음' if overlap == 'EMPTY' else '미확인')
        midpoint_rr = display('band_rr', ratio=True)
        assumed = ' (기존 저항 재접근 가정)' if sc.get('band_target_assumption') else ''
        label = '기존 구조 참고' if assessment.quality == 'BLOCKED' else '지지 접근 가정'
        lines.append(f'{label}: 가정 진입에 적용한 적격 저항 {band}{assumed}' +
                     (f' · 중간값 RR {midpoint_rr}' if midpoint_rr else '') +
                     f' · 손익비 2배 상한(내향 표시) {ceiling} · 지지 교집합 {note}')
    elif sc.get('band_reason') or sc.get('invalidation_reason'):
        blocker = barrier_range('band_blocker_basis')
        lines.append('가정 진입 가격대 미산출: ' +
                     reason_labels.get(sc.get('band_reason'), '유효한 무효화·저항 조건 미확정') +
                     (' (' + blocker + ')' if blocker else ''))
    if not lines:
        return None
    return _row('price', 'selected-support-rr', '\n'.join(lines), facts=(ref,),
        hashes=tuple(sorted(hashes)), numeric=tuple(dict.fromkeys(paths)), formatting='selected-support-scenario-v1')


def _provider_reference_row(context):
    reference = context.get('provider_reference_context')
    if not reference:
        return None
    from app.services.price_structure_v3_renderer_service import _price_display
    provider = 'Kiwoom' if reference['provider']=='kiwoom' else 'Finnhub'
    currency = reference['currency']
    lines, refs = [], set()
    for item in reference['direct']:
        label = {'eps':'EPS(기간 미명시)','bps':'BPS(기간 미명시)',
                 'epsTTM':'EPS(TTM 표기)','bookValuePerShareQuarterly':'BVPS(분기 표기)'}[item['field']]
        amount = _price_display(item['value'],currency)
        if item['zero_is_provider_observation_not_proven_zero_earnings']:
            amount += ' (공급자 0 관측, 실적 0 확정 아님)'
        note = ''
        if 'reference_quote_quotient' in item:
            quote = reference['reference_quote']
            basis = {'adjusted_close':'조정종가','close':'종가','regular_close':'정규장 종가'}.get(quote['basis'],quote['basis'])
            note = (f" · {quote['as_of']} {basis} {_price_display(quote['value'], currency)} 기준"
                    f" 단순 몫 {item['reference_quote_quotient']:.2f}배 (원값 기준·공급자 배수와 산식 별도)")
            refs.add(item['comparison_metric_ref'])
        lines.append(f'{provider} 직접 {label}: {amount}'+note)
        refs.add(item['ref_id'])
    for item in reference['history']:
        whole = item['all']
        recent = item.get('recent_five_years')
        label = item['metric']
        def display(window):
            text = (f"{window['positive_periods']}/{window['observed_periods']} 양수 관측"
                    f" · {window['first_period']}~{window['last_period']}")
            if window['positive_periods']:
                text += (f" · P25/50/75 {window['percentile_25']:.2f}/"
                         f"{window['percentile_50']:.2f}/{window['percentile_75']:.2f}배")
                if 'current_percentile' in window:
                    text += f" · 현재 배수 이하 관측 {window['current_percentile']:.1f}%"
            if window['nonpositive_periods'] or window['missing_value_periods'] or window['conflicting_periods']:
                text += (f" · 비양수 {window['nonpositive_periods']}, 누락 "
                         f"{window['missing_value_periods']}, 충돌 {window['conflicting_periods']}")
            if not window['price_sample_sufficient']:
                text += ' · 가격 산출용 표본 제한'
            return text
        lines.append(f'{provider} 분기 {label} 최근 5년: '+(display(recent) if recent else '관측 없음'))
        if not recent or recent['positive_periods'] == 0:
            lines.append(f'{provider} 분기 {label} 전체: '+display(whole))
        refs.add(item['ref_id'])
        if item.get('current_metric_ref'):
            refs.add(item['current_metric_ref'])
    if not lines:
        return None
    retrieved = reference['retrieval_timestamp'][:10]
    metric_day = reference.get('metric_asof')
    lines.append(f'공급자 조회 {retrieved} · 지표일 {metric_day or "미명시"}'
                 ' · 자체 산출 주간 배수와 별개 · 정확한 산식/주식 기준·재무일 미확정')
    return _row('valuation','provider-native-reference','\n'.join(lines),
        facts=tuple(sorted(refs)),hashes=(reference['raw_sha256'],reference['source_receipt_sha256']),
        formatting='provider-native-quarterly-reference-v1')


def _cited_official_values(diagnostics, output, facts=None):
    """Use a cited registered current multiple, or the cited original filing occurrences."""
    rows = []
    methods = output.get('economic_price_review', {}).get('method_reviews', {})
    cited = set(output.get('valuation_context', {}).get('valuation_evidence_refs', ()))
    cited.update(ref for method in methods.values() for ref in method['evidence_refs'])
    selected = [(ref, facts[ref]) for ref in sorted(cited) if facts and ref in facts]
    official = {fact['metric']: (ref, fact) for ref, fact in selected
                if fact.get('source_kind') == 'OFFICIAL_CURRENT_MULTIPLE'}
    occurrences = output.get('official_valuation_refs', {})
    for family in sorted(occurrences.keys() | official.keys()):
        refs = occurrences.get(family, ())
        data = diagnostics['official'][family]
        proof = data.get('reported_per_share') or {}
        ids = set(proof.get('occurrence_ids') or ())
        complete = bool(ids and ids <= set(refs))
        if family in official:
            ref, bound = official[family]
            current = bound['source_fact']['official_current_multiple']
            proof = dict(value=current['denominator'], method=current['filing_method'], currency=current['currency'],
                period_start=current['denominator_period_start'], period_end=current['denominator_period_end'],
                publication_date=current['publication_date'], occurrence_ids=current['occurrence_ids'],
                evidence_refs=current['evidence_refs'], quote_basis_comparable=True, simple_multiple=current['value'])
            registry_key = ref + ':' + bound['registry']['field_path']
            row = dict(family=family, denominator=True, **proof, source_ref=ref, registry_key=registry_key,
                provider=current['provider'], filings=current['filing_accessions'], quote=current['numerator'],
                quote_label=('KIS 비조정 정규장 종가' if current.get('price_comparison_basis') ==
                    'KIS_REGULAR_DAILY_WITH_KIWOOM_RAW_WEEK' else
                    {'close': '종가', 'regular_close': '정규장 종가', 'adjusted_close': '조정 종가'}[current['price_basis']]),
                quote_session=current['price_session'], input_sha256=digest(bound))
            for other_ref, other in selected:
                if other.get('source_kind') == 'ATOMIC_PROVIDER_SNAPSHOT' and other['metric'] == family:
                    native = other['source_fact']['provider_snapshot']
                    row['cited_snapshot'] = dict(ref=other_ref, provider=native['provider'], field=native['provider_field'],
                        as_of=native['metric_asof'], retrieved=native['retrieval_timestamp'], value=native['value'],
                        hash=digest(other), registry_key=other_ref + ':' + other['registry']['field_path'])
            rows.append(row)
            complete = True
        elif complete:
            rows.append(dict(family=family, denominator=True, **proof))
        for item in data.get('filing_observations', ()):
            if item['occurrence_id'] not in refs:
                continue
            if complete and (item['period_start'], item['period_end'], item['value']) == (
                    proof.get('period_start'), proof['period_end'], proof['value']):
                continue
            currency = item.get('currency') or {'USD/shares': 'USD'}.get(item.get('unit'))
            if currency in ('USD', 'KRW') and item['metric'] in ('basic_eps', 'diluted_eps'):
                rows.append(dict(family=family, denominator=False, method=item['metric'], currency=currency,
                    value=item['value'], period_start=item['period_start'], period_end=item['period_end'],
                    publication_date=item['publication_date'], occurrence_ids=[item['occurrence_id']],
                    evidence_refs=[item.get('primary_sha256') or item.get('xml_sha256')],
                    **({'current_vintage_annual_reference': True}
                       if item.get('current_vintage_annual_reference') is True else {})))
    return rows


def _official_value_line(row):
    from app.services.price_structure_v3_renderer_service import _price_display

    period = row['period_end']
    if row.get('period_start') and (row['period_start'] != period or 'source_ref' not in row):
        period = row['period_start'] + '~' + period
    if row['family'] == 'PBR':
        measure = ('보통주 귀속 자본과 기말 주식수로 계산한 BPS' if 'source_ref' in row else '기말 보통주 BPS')
    else:
        measure = '희석 EPS' if 'DILUTED' in row['method'].upper() else '기본 EPS'
        if row['denominator']:
            if row['method'] == 'DART_TRAILING_WEIGHTED_ORDINARY_BASIC_EPS':
                measure = '최근 12개월 보통주 귀속이익과 가중평균 주식수로 계산한 기본 EPS'
            else:
                measure = ('연속 네 분기 합산 ' if 'FOUR_QUARTER' in row['method'] else '연간 ') + measure
        elif row.get('current_vintage_annual_reference'):
            measure = f"이번 공시에 기재된 FY{row['period_end'][:4]} 연간 참고 {measure}"
    amount = Decimal(str(row['value']))
    display = _price_display(abs(amount), row['currency'])
    if row['family'] == 'PER':
        # EPS is published per share and may have finer precision than a tradable quote.
        decimals = max(0 if row['currency'] == 'KRW' else 2, -amount.as_tuple().exponent)
        if row['method'] == 'DART_TRAILING_WEIGHTED_ORDINARY_BASIC_EPS':
            decimals = min(decimals, 2)
        literal = f'{abs(amount):,.{decimals}f}'
        display = literal + '원' if row['currency'] == 'KRW' else '$' + literal
    line = f"공시 {measure} {'-' if amount < 0 else ''}{display} ({period}, 공시일 {row['publication_date']})"
    if 'source_ref' in row:
        source = {'sec_edgar': 'SEC', 'opendart': 'OpenDART'}[row['provider']]
        close = _price_display(row['quote'], row['currency'])
        line = (f"{source} {line} · {row['quote_session']} {row['quote_label']} {close} 기준 "
                f"{row['family']} {row['simple_multiple']:,.2f}배")
        snapshot = row.get('cited_snapshot')
        if snapshot:
            provider = {'finnhub': 'Finnhub', 'kiwoom': 'Kiwoom'}[snapshot['provider']]
            when = snapshot['as_of'] or ('기준일 미제공, 조회 ' + snapshot['retrieved'][:10])
            line += f" · {provider} 보고 {snapshot['field']} {snapshot['value']:,.2f}배 ({when})"
    elif row.get('quote_basis_comparable') is True and row.get('simple_multiple') is not None:
        quote = row.get('official_price_context') or {}
        if quote.get('source_kind') == 'KIS_UNADJUSTED_REGULAR_CLOSE':
            close = _price_display(quote['value'], row['currency'])
            line += (f" · {quote['as_of']} KIS 비조정 정규장 종가 {close} 기준 "
                     f"{row['family']} {row['simple_multiple']:,.2f}배")
        else:
            line += f" · 기준 종가로 계산한 {row['family']} {row['simple_multiple']:,.2f}배"
    return line


def _economic_price_projection(context, output):
    """Keep the accepted method decision with the exact backend candidate for Summary and the next open."""
    diagnostics = context.get('economic_price_diagnostics')
    if diagnostics is None:
        return None
    historical = context.get('historical_price_context') or {}
    review = output.get('economic_price_review') or {}
    selected = next((r for r in historical.get('candidates', ())
                     if r['candidate_id'] == review.get('candidate_id')), None)
    candidate = None
    if selected is not None:
        candidate = {k: selected[k] for k in ('candidate_id', 'candidate_sha256', 'method_family',
            'currency', 'low', 'high', 'evidence_refs')}
        candidate.update(origin=selected.get('origin'), quote_basis_comparable=selected.get('quote_basis_comparable') is True)
        for key in ('official_price_context', 'chart_price_context', 'history_sample', 'current_denominator_period'):
            if key in selected:
                candidate[key] = selected[key]
        if any(key in candidate for key in ('official_price_context', 'history_sample')):
            candidate['quantile_band'] = selected['quantile_band']
    methods = review.get('method_reviews', {})
    business_refs = set(output.get('valuation_context', {}).get('business_evidence_refs', ()))
    cited = business_refs | {ref for method in methods.values() for ref in method['evidence_refs']}
    economy = context.get('economic_context', {})
    business = economy.get('business_assessment') or {}
    assessments = (*business.get('risk_materiality', ()), *business.get('facets', ()))
    # One accepted CORE explanation whose full evidentiary basis B2 actually cited.
    thesis = next((r for r in assessments
                   if r.get('evidence_refs') and set(r['evidence_refs']) <= cited), None)
    inputs = {}
    if not diagnostics['arithmetic_count']:
        for origin in ('official', 'provider'):
            inputs[origin] = {method: dict(denominator_status=data['denominator_status'],
                history_status=data['history_status']) for method, data in diagnostics[origin].items()}
    projection = dict(candidate=candidate, preferred_boundary=review.get('preferred_boundary', 'NONE'),
        arithmetic_count=diagnostics['arithmetic_count'], selectable_count=diagnostics['selectable_count'],
        selection_limits=diagnostics['selection_limits'], methods=methods, business=thesis,
        business_evidence_refs=sorted(business_refs), decision_business_refs=economy.get('business_reason_refs', {}),
        official_refs=output.get('official_valuation_refs', {}), official_values=_cited_official_values(diagnostics, output, context.get('qualified_usable_valuation_facts')),
        inputs=inputs)
    if b2.BUSINESS_METHOD_PROMPT_SUFFIX in context.get('prompt_version', ''):
        projection['business_method_links'] = {
            name: match for name, method in methods.items()
            if (match := next((row for row in assessments if row.get('evidence_refs')
                and set(row['evidence_refs']) <= set(method['evidence_refs'])), None))
        }
    if archive := diagnostics.get('archive_history'):
        projection['archive_history'] = archive
        if any('exclusion_counts' in sample for sample in archive.values()):
            projection['archive_method_status'] = {
                metric: dict(denominator=data['denominator_status'],
                             quote_comparable=(data.get('reported_per_share') or {}).get('quote_basis_comparable'),
                             history=data['history_status'],
                             candidates=sum(b2.price_method(row) == metric for row in historical.get('candidates', ())),
                             method_review=methods.get(metric, {}).get('suitability'))
                for metric, data in diagnostics['official'].items()
                if metric in archive
            }
        if candidate is not None:
            outcome = ('PREFERRED_BOUNDARY_SELECTED' if projection['preferred_boundary'] in ('LOW', 'HIGH')
                       else 'VALUE_RANGE_SELECTED')
        elif projection['arithmetic_count']:
            outcome = 'METHOD_NOT_SELECTED'
        else:
            inputs_ready = [diagnostics['official'][metric] for metric in archive
                if diagnostics['official'][metric]['denominator_status'] == 'QUALIFIED']
            history_short = inputs_ready and all(row['history_status'] != 'QUALIFIED' for row in inputs_ready)
            outcome = ('HISTORICAL_DISTRIBUTION_INSUFFICIENT' if history_short else 'FILING_BASIS_UNAVAILABLE')
        projection['archive_outcome'] = outcome
    return projection


def _price_input_gaps(inputs, *, stated_archive=None):
    denominator = {'NONPOSITIVE': '주당지표가 양수가 아님', 'BASIS_UNRESOLVED': '주당지표 기준 미확정',
                   'MISSING': '주당지표 미확보'}
    history = {'INSUFFICIENT': '역사배수 표본 부족', 'MISSING': '역사배수 미확보'}
    reasons = []
    for source, label in (('official', '공식'), ('provider', '공급자')):
        grouped = {}
        for method in ('PER', 'PBR'):
            data = inputs[source].get(method)
            if data is None:
                continue
            stated = (stated_archive or {}).get(method, {}) if source == 'official' else {}
            denominator_gap = denominator.get(data['denominator_status'])
            history_gap = history.get(data['history_status'])
            if stated.get('denominator') == data['denominator_status'] == 'NONPOSITIVE':
                denominator_gap = None
            if stated.get('history') == data['history_status'] == 'INSUFFICIENT':
                history_gap = None
            gaps = [gap for gap in (denominator_gap, history_gap) if gap]
            if gaps:
                grouped.setdefault('·'.join(gaps), []).append(method)
        reasons.extend(label + ' ' + '/'.join(families) + ' ' + gap for gap, families in grouped.items())
    return ', '.join(reasons)


_PRICE_ORIGIN = {
    'CANONICAL_HISTORICAL': '기존 적격 역사배수',
    'OFFICIAL_PIT_WEEKLY': '공시·완료장 종가 주간 이력',
    'PROVIDER_QUARTERLY_REFERENCE': '공급자 분기',
}


_ARCHIVE_PRICE_RELATION = {
    'BELOW': '범위 하단 미만', 'INSIDE': '범위 안', 'ABOVE': '범위 상단 초과',
    'UNRESOLVED': '동일 주식·가격 기준 미확정',
}


def _candidate_price_basis_lines(candidate):
    from app.services.price_structure_v3_renderer_service import _price_display

    labels = {'close': '종가', 'regular_close': '정규장 종가', 'adjusted_close': '조정 종가'}
    lines = []
    for key, prefix in (('official_price_context', '공식 배수 기준'), ('chart_price_context', '차트 기준')):
        quote = candidate.get(key)
        if not quote or quote.get('value') is None:
            continue
        basis = ('KIS 비조정 정규장 종가' if quote.get('source_kind') == 'KIS_UNADJUSTED_REGULAR_CLOSE'
                 else labels.get(quote.get('basis'), '종가'))
        relation = _ARCHIVE_PRICE_RELATION.get(quote.get('relation_to_band'), _ARCHIVE_PRICE_RELATION['UNRESOLVED'])
        close = _price_display(quote['value'], quote['currency'])
        lines.append(f"{prefix} {quote['as_of']} {basis} {close} · {relation}")
    return lines


def _archive_coverage_line(family, sample):
    valid, target = sample.get('valid_weeks', 0), sample.get('target_weeks', 0)
    line = f'{family} 공시·완료장 이력 유효 {valid}/{target}주'
    if sample.get('first_valid_session') and sample.get('last_valid_session'):
        line += f" · {sample['first_valid_session']}~{sample['last_valid_session']}"
    if 'observed_weeks' in sample:
        line += f" · 가격·분모 원표 확인 {sample['observed_weeks']}주"
    if excluded := sample.get('nonpositive_weeks'):
        line += f' · 비양수 분모 {excluded}주 제외'
        if valid:
            line += ' · 양수 구간 분포'
    return line


_PIT_EXCLUSION_LABELS = (
    ('과거 공시 목록 미확인', ('UNRESOLVED_INCOMPLETE_DISCOVERY', 'MISSING_PUBLIC_FILING')),
    ('해당 버전 원문 미확보', ('MISSING_FILED_VERSION_ORIGINAL', 'MISSING_DEPENDENT_FILING_ORIGINAL')),
    ('정정·원표 상충', ('CONFLICT_FILING_VERSION', 'CONFLICT_DENOMINATOR', 'UNRESOLVED_DEPENDENT_FILING_SUPERSEDED')),
    ('가격·주식 기준 미확정', ('UNRESOLVED_DENOMINATOR_PRICE_SHARE_BASIS', 'UNRESOLVED_PRICE_BASIS',
                            'UNRESOLVED_PRICE_CAPTURE_TIME', 'MISSING_PRICE', 'CONFLICT_SAME_SESSION_PRICE',
                            'CONFLICT_SAME_SESSION_REGULAR_AND_ARCHIVE')),
)


def _archive_method_line(family, sample, state):
    metric = 'EPS' if family == 'PER' else 'BPS'
    status = []
    if state['denominator'] == 'NONPOSITIVE':
        status.append(f'현재 {metric} 비양수')
    elif state['denominator'] != 'QUALIFIED':
        status.append(f'현재 공시 {metric} 미확정')
    elif state['quote_comparable'] is False:
        status.append('현재 공식 가격·주식 기준 미확정')
    if state['history'] != 'QUALIFIED':
        status.append('같은 방법의 유효 역사 표본 부족')
    excluded = sample.get('exclusion_counts', {})
    status.extend(label for label, reasons in _PIT_EXCLUSION_LABELS if any(excluded.get(code) for code in reasons))
    if any(count for code, count in excluded.items()
           if code.startswith(('DART_', 'NO_', 'COMMON_', 'UNRESOLVED_DENOMINATOR_', 'MISSING_DENOMINATOR'))
           and code != 'UNRESOLVED_DENOMINATOR_PRICE_SHARE_BASIS'):
        status.append('과거 공시 분모 검증 미충족')
    if state['candidates'] and state['method_review'] is None:
        status.append('방법 선택 미관측')
    return _archive_coverage_line(family, sample) + ''.join(f' · {message}' for message in status)


def _candidate_denominator_period_line(candidate):
    period = candidate.get('current_denominator_period')
    if not period or not period.get('period_end') or not period.get('publication_date'):
        return None
    interval = period['period_end']
    if period.get('period_start') and period['period_start'] != interval:
        interval = f"{period['period_start']}~{interval}"
    metric = 'EPS' if b2.price_method(candidate) == 'PER' else 'BPS'
    return f"산출에 사용한 공시 {metric} 기간 {interval} · 공개 {period['publication_date']}"


def _economic_price_lines(projection, *, compact=False, merge_summary_repeats=False):
    from decimal import ROUND_FLOOR
    from app.services.new_buyer_base_contract import number
    from app.services.price_structure_v3_renderer_service import _price_display

    candidate = projection['candidate']
    methods = projection['methods']
    side = projection['preferred_boundary']
    family = None
    if candidate:
        family = b2.price_method(candidate)
        currency = candidate['currency']
        low, high = (_price_display(candidate[key], currency) for key in ('low', 'high'))
        origin = _PRICE_ORIGIN.get(candidate['origin'], '역사적')
        line = f'조건부 경제적 가치 시나리오({origin} {family}) {low}–{high}'
        if not candidate['quote_basis_comparable']:
            line += ' · 현재가와 동일 가격 기준 미확정'
        lines = [line]
        lines.extend(_candidate_price_basis_lines(candidate))
        if period := _candidate_denominator_period_line(candidate):
            lines.append(period)
        if side == 'NONE':
            lines.append('경제적 선호 경계 미선택')
        else:
            boundary = number(candidate[side.lower()])
            boundary = boundary.quantize(number(1 if currency == 'KRW' else '.01'), rounding=ROUND_FLOOR)
            lines.append('경제적 선호 경계(' + ('하단' if side == 'LOW' else '상단') + ') '
                         + (_price_display(boundary, currency) if boundary > 0 else '표시 정밀도 미만'))
    elif not projection['arithmetic_count']:
        stated_archive = projection.get('archive_method_status') if merge_summary_repeats else None
        gaps = _price_input_gaps(projection['inputs'], stated_archive=stated_archive)
        lines = ['가격 후보 미생성' + (' · ' + gaps if gaps else '')]
    elif not projection['selectable_count']:
        limits = {'ACTIVE_RISK': '현재 중대 위험', 'BUSINESS_GATE': '기업 근거 요건',
                  'CONFIDENCE_VETO': '확신 제한', 'VALUATION_UNRESOLVED': '가치평가 미확정'}
        causes = [limits[k] for k in projection['selection_limits'] if k in limits]
        lines = ['가격 후보 선택 제한' + (' · ' + '·'.join(causes) if causes else '')]
    else:
        lines = ['가격 후보 검토 후 가치 시나리오 미선택']
    if archive := projection.get('archive_history'):
        if state := projection.get('archive_method_status'):
            lines.extend(_archive_method_line(family, sample, state[family]) for family, sample in sorted(archive.items())
                         if family in state)
        else:
            # Previously frozen Summary rows were signed with the earlier text.
            outcome = projection['archive_outcome']
            gap = {'FILING_BASIS_UNAVAILABLE': '공시 분모 또는 가격·주식 기준 미확보',
                   'HISTORICAL_DISTRIBUTION_INSUFFICIENT': '적격 역사분포 부족으로 산출 보류'}.get(outcome)
            if gap and not projection['arithmetic_count']:
                lines.insert(0, gap)
            lines.extend(_archive_coverage_line(family, sample) for family, sample in sorted(archive.items()))
    official_values = projection['official_values']
    if merge_summary_repeats:
        official_values = {digest(row): row for row in official_values}.values()
    official = [_official_value_line(row) for row in official_values]
    labels = {'PRIMARY': '주 방법', 'SUPPORTING': '보조 방법', 'UNSUITABLE': '부적합', 'INSUFFICIENT': '판단 유보'}
    order = sorted(methods, key=lambda method: (method != family, methods[method]['suitability'] != 'PRIMARY', method))
    linked = projection.get('business_method_links')
    reviews = []
    shown_business_reasons = set()
    thesis = projection['business']
    for method in (order[:1] if compact and ('archive_outcome' not in projection or linked is not None) else order):
        result = methods[method]
        method_label = f"{method} {labels[result['suitability']]}"
        if (merge_summary_repeats and thesis and thesis['reason'] == result['reason']
                and set(thesis['evidence_refs']) == set(result['evidence_refs'])):
            reviews.append(f"{_business_reason_label(thesis)} · {method_label} · {result['reason']}")
            thesis = None
            continue
        if linked is not None and not compact and method in linked:
            cause = linked[method]
            reason = cause['reason']
            if reason != result['reason'] and reason not in shown_business_reasons:
                label = _business_reason_label(cause)
                reviews.append(f'{method} 판단에 사용한 {label} · {reason}')
                shown_business_reasons.add(reason)
        reviews.append(f"{method_label} · {result['reason']}")
    business_line = []
    if thesis and (linked is None or compact or thesis not in linked.values()):
        business_line.append(_business_reason_label(thesis) + ' · ' + thesis['reason'])
    if linked is not None:
        return business_line + reviews + official + lines
    return lines + official + reviews + business_line


def _business_reason_label(assessment):
    return {'CURRENT_MATERIAL': '현재 중대 위험', 'ORDINARY_BURDEN': '일반 사업 부담',
            'UNRESOLVED': '사업 위험의 중요도 미확정'}.get(assessment.get('assessment'), '사업 판단 근거')


def _historical_price_row(context, output, assessment, *, scenario_row=None):
    """Render only the exact frozen deterministic candidates, never model numbers."""
    historical = context.get('historical_price_context')
    projection = _economic_price_projection(context, output)
    typed_refs, typed_hashes, registered = set(), set(), set()
    for item in (projection or {}).get('official_values', ()):
        if 'source_ref' in item:
            typed_refs.update((item['source_ref'], *item['occurrence_ids']))
            typed_hashes.add(item['input_sha256'])
            registered.add(item['registry_key'])
            if native := item.get('cited_snapshot'):
                typed_refs.add(native['ref'])
                typed_hashes.add(native['hash'])
                registered.add(native['registry_key'])
    if not historical or not historical['candidates']:
        if projection is None:
            return None
        thesis = projection['business'] or {}
        refs = set(projection['business_evidence_refs']) | set(thesis.get('evidence_refs', ()))
        refs.update(ref for citations in projection['official_refs'].values() for ref in citations)
        if 'business_method_links' in projection:
            refs.update(ref for method in projection['methods'].values() for ref in method['evidence_refs'])
        hashes = {h for item in projection['official_values'] for h in item['evidence_refs'] if h}
        hashes.update(s['archive_sha256'] for s in projection.get('archive_history', {}).values()
                      if s.get('archive_sha256'))
        hashes.add(digest(projection))
        return _row('valuation', 'historical-price-context', '\n'.join(_economic_price_lines(projection)),
            facts=tuple(sorted(refs | typed_refs)), hashes=tuple(sorted(hashes | typed_hashes)),
            numeric=tuple(sorted(registered)), formatting='accepted-economic-price-review')
    from decimal import ROUND_FLOOR
    from app.services.new_buyer_base_contract import number
    from app.services.price_structure_v3_renderer_service import _price_display
    currency = historical['currency']
    candidates = historical['candidates']
    review = output['economic_price_review']
    selected = next((r for r in candidates if r['candidate_id'] == review['candidate_id']), None)
    lines, used = [], []
    combined = False
    methods = {'HISTORICAL_TRAILING_PE_QUANTILE':'PER', 'HISTORICAL_PB_QUANTILE':'PBR'}
    for family, label in methods.items():
        for origin in (None, *_PRICE_ORIGIN):
            rows = [r for r in candidates if r['method_family'] == family and r.get('origin') == origin]
            if not rows:
                continue
            row = next((r for r in rows if r['a_selected_tier']), None)
            if row is None:
                row = next((r for r in rows if r['quantile_band']=='P50_P75'), rows[0])
            low, high = (_price_display(row[k], currency) for k in ('low','high'))
            relation = {'BELOW':'현재가 하단 미만','INSIDE':'현재가 범위 안','ABOVE':'현재가 상단 초과',
                        'UNRESOLVED':'현재가와 동일 가격 기준 미확정'}[row['relation_to_price']]
            band = row['quantile_band'].replace('_','–')
            name = _PRICE_ORIGIN.get(origin, '역사적') + ' ' + label
            if origin == 'PROVIDER_QUARTERLY_REFERENCE':
                name = 'Finnhub 분기 ' + label
            if row.get('official_price_context'):
                lines.append(f'{name} 참고({band}): {low}–{high}')
                if row is not selected:
                    lines.extend(_candidate_price_basis_lines(row))
            else:
                lines.append(f'{name} 참고({band}): {low}–{high} · {relation}')
            used.append(row)
    if historical['method_conflict']:
        lines.append('평가 방법 상충 · 단일 가치 범위 미확정')
    if historical.get('provider_method_conflict'):
        lines.append('공급자 PER·PBR 참고 범위 상충 · 단일 가치 범위 미확정')
    if projection is not None:
        lines.extend(_economic_price_lines(projection))
    if selected is not None:
        used.append(selected)
        label = methods[selected['method_family']]
        if selected.get('origin')=='PROVIDER_QUARTERLY_REFERENCE':
            label = 'Finnhub 분기 '+label
        low, high = (_price_display(selected[k], currency) for k in ('low','high'))
        if projection is None:
            lines.append(f'조건부 경제적 가치 시나리오({label}): {low}–{high} · 이익·자본 및 배수 가정 유지 전제')
        if review['preferred_boundary'] in ('LOW','HIGH'):
            ceiling = number(selected[review['preferred_boundary'].lower()])
            precision = number(1 if currency == 'KRW' else '0.01')
            ceiling = ceiling.quantize(precision, rounding=ROUND_FLOOR)
            if ceiling > 0:
                if projection is None:
                    lines.append('경제적 선호 가격 상한: ' + _price_display(float(ceiling), currency)
                                 + ' · 현재 투자 매력의 자동 제한 아님')
                sc = assessment.scenario or {}
                # Use the very same registered numeric bounds already approved
                # by the C60 scenario renderer. Do not expose denied numbers
                # through a second, derived intersection.
                registry_keys = {sc.get('evidence_ref', '').removeprefix('canonical:')
                                 + ':fields.entry_scenario.' + key for key in ('rr2_low','rr2_high')}
                if (output['new_buyer'] != 'AVOID' and assessment.quality != 'BLOCKED'
                        and (selected.get('quote_basis_comparable') is True
                             or projection is None and not selected.get('origin'))
                        and sc.get('rr2_intersection') == 'DISPLAYABLE'
                        and context.get('selected_entry_scenario') == sc
                        and sc.get('currency') == currency
                        and scenario_row is not None
                        and registry_keys <= set(scenario_row.numeric_registry_keys)):
                    lo, hi = number(sc.get('rr2_low')), number(sc.get('rr2_high'))
                    if lo is not None and hi is not None and lo > 0 and hi >= lo:
                        upper = min(hi, ceiling)
                        note = (_price_display(float(lo), currency) + '–' + _price_display(float(upper), currency)
                                if upper >= lo else '교집합 없음')
                        lines.append('경제적 선호·기술 RR 조건의 관찰 구간: ' + note
                                     + ' · 투자 논지 및 기술 구조 유지 전제')
                        combined = True
    elif projection is None:
        selectable = (context['business_gate']['v2_business_gate_pass']
                      and not context['active_risk_refs'] and not context['confidence_veto_refs']
                      and context['valuation_evaluability']['evaluability_state'] == 'EVALUABLE')
        lines.append('경제적 가치 시나리오 미확정 · 역사적 참고 범위만 유지' if selectable
                     else '기존 기업·가치평가 조건에 따른 경제적 시나리오 선택 제한')
    refs = {ref for row in used for ref in row['evidence_refs']}
    hashes = {row['candidate_sha256'] for row in used}
    if projection is not None:
        refs.update(projection['business_evidence_refs'])
        refs.update(ref for citations in projection['official_refs'].values() for ref in citations)
        refs.update((projection['business'] or {}).get('evidence_refs', ()))
        refs.update(ref for method in projection['methods'].values() for ref in method['evidence_refs'])
        hashes.add(digest(projection))
        hashes.update(h for item in projection['official_values'] for h in item['evidence_refs'] if h)
        hashes.update(s['archive_sha256'] for s in projection.get('archive_history', {}).values()
                      if s.get('archive_sha256'))
    if combined:
        refs.add(assessment.scenario['evidence_ref'])
        hashes.add(scenario_row.acceptance_sha256)
    return _row('valuation', 'historical-price-context', '\n'.join(lines),
        facts=tuple(sorted(refs | typed_refs)), hashes=tuple(sorted(hashes | typed_hashes)),
        numeric=tuple(sorted(registered | (registry_keys if combined else set()))),
        formatting='existing-deterministic-historical-reference-v1')


def _sentence_lines(text):
    # Long accepted explanations remain verbatim. Offer the existing transport
    # a line boundary between sentences before it ever needs to split a paragraph.
    return re.sub(r'(?<=[.!?]) (?=[^\s])', '\n', text) if len(text) > 240 else text


def _cited_filing_rows(context, output, source):
    """Only show filing evidence used by the accepted economic judgment."""
    version = context.get('prompt_version', '')
    causal_display = b2.BUSINESS_METHOD_PROMPT_SUFFIX in version
    contract_clauses = b2.DART_CONTRACT_CLAUSES_SUFFIX in version
    available = {r['ref_id']: r for r in context.get('economic_context', {}).get('observations', ())}
    native = {r['ref_id']: r for r in source['packet']['stocks'][0].get('reported_filing_context', ())}
    rows = []
    filing_quotes = {}
    cited = list(output['valuation_context'].get('business_evidence_refs', ()))
    methods = output.get('economic_price_review', {}).get('method_reviews', {})
    cited.extend(ref for method in sorted(methods) for ref in methods[method]['evidence_refs'])
    if causal_display:
        cited.extend(output.get('reason_evidence_refs', ()))
    axes = context.get('economic_context', {}).get('business_reason_refs', {})
    cited.extend(ref for axis in ('overall', 'holder') for ref in axes.get(axis, ()))
    for ref in dict.fromkeys(cited):
        item = available.get(ref)
        if ref not in native or item is None or item['kind'] != native[ref]['kind']:
            continue
        record = native[ref]['observation']
        kind = item['kind']
        dart_amount = kind == 'DART_BUSINESS_METRIC_CONTEXT_ONLY'
        if dart_amount or kind in ('REPORTED_SEGMENT_CONTEXT_ONLY', 'REPORTED_OPERATING_CONTEXT_ONLY'):
            reg = native[ref]['numeric_registry_entry']
            if (not reg['registered'] or reg['fact_id'] != ref or reg['value'] != record['value']
                    or reg['unit'] != (record['unit'] if dart_amount else record['currency'])
                    or reg['semantic_type'] != record['metric']):
                continue
            period = record['period_start'] + '~' + record['period_end']
            if record.get('period_role') == 'point_in_time':
                period = record['period_end'] + ' 기준'
            if dart_amount:
                if (reg.get('fact_type') != 'dart_business_metric' or not reg.get('prose_allowed')
                        or reg.get('field_path') != 'fields.' + record['metric']):
                    continue
                scope = {'consolidated':'연결', 'separate':'별도', 'business_section':'사업의 내용'}[record['statement_basis']]
                from app.services.numeric_semantic_registry import canonical_display_value, resolve_numeric_semantic
                spec, unit = resolve_numeric_semantic(reg['fact_type'], reg['field_path'], {'unit': record['unit']})
                if spec is None:
                    continue
                value = canonical_display_value(spec, record['value'], unit)
                if unit == 'KRW' and abs(record['value']) >= 100_000_000:
                    from app.services.canonical_fact_service import compact_krw_amount
                    compact = compact_krw_amount(record['value'])
                    if compact is not None:
                        value = ('약 ' if record['value'] % 100_000_000 else '') + compact
                text = (f"{record['subject']} · {spec.approved_labels[0]} {value} "
                        f"({period}, {scope}, {record['document']} · {record['section']})")
                if record.get('notes'):
                    # Preserve complete qualitative qualifications without granting additional numbers.
                    notes = [re.sub(r'^(?:주\s*\d+\s*[).:]|[※*])\s*', '', n) for n in record['notes']]
                    quoted = [n for n in notes if n and not any(c.isdigit() for c in n)]
                    text += '\n표 주석 · ' + (' '.join(quoted) if quoted else '적용 범위 및 산정 기준은 해당 표의 주석 참조.')
            else:
                if kind == 'REPORTED_OPERATING_CONTEXT_ONLY':
                    names = '연결재무제표'
                else:
                    names = ' / '.join(member.split(':')[-1].removesuffix('Member') for member in record['dimensions'].values())
                text = (f"{names} · {reg['approved_labels'][0]} {reg['value']:,} {reg['unit']} "
                        f"({period}, {record['document']})")
            keys = (ref + ':' + reg['field_path'],)
        elif kind in ('FILING_EXCERPT_CONTEXT_ONLY', 'DART_BUSINESS_EXCERPT_CONTEXT_ONLY'):
            if causal_display and digest(record) != ref:
                continue
            label = {'COMPANY_REPORTED_OBSERVATION': '회사 보고 내용', 'MANAGEMENT_EXPLANATION': '회사의 원인 설명',
                     'MANAGEMENT_OUTLOOK_OR_ESTIMATE': '경영진 전망·계획 또는 추정', 'CONTRACT_TERMS':'계약 조건',
                     'DEVELOPMENT_STATUS':'개발 진행 단계', 'DISCLOSURE_LIMIT':'공시 제한·미확정 사항'}[record['classification']]
            text = f"{label} · {record['document']} (공시 {record['filing_date']})"
            excerpts = [record['excerpt']]
            if kind == 'DART_BUSINESS_EXCERPT_CONTEXT_ONLY':
                text += f" · {record['section']}"
                if record['classification'] == 'CONTRACT_TERMS':
                    # Each separately labelled contract clause comes from a distinct source cell.
                    excerpts = record['excerpt'].split(' / ')
                    subject = record.get('contract_subject')
                    if contract_clauses and subject:
                        # Terms from different named contracts in the same
                        # report must keep their own caption and source anchor.
                        if (ordinary_filing_quote(subject, dart=True, preserve_period_labels=True)
                                or re.fullmatch(r'[A-Z]{2,8}\d{3,8}[A-Z]?', subject)):
                            text += ' · ' + subject
                        text += f" · XML {record['line']}행"
            dart = kind == 'DART_BUSINESS_EXCERPT_CONTEXT_ONLY'
            if causal_display:
                period = record.get('report_end')
                scope = {'consolidated': '연결', 'separate': '별도'}.get(record.get('statement_basis'))
                text += ''.join(f' · {part}' for part in (f'보고기간 말 {period}' if period else None, scope) if part)
            display = []
            undisplayed = False
            for literal in excerpts:
                contract_stage = (contract_clauses and bool(record.get('contract_subject'))
                                  and literal.startswith('개발진행경과: '))
                if ordinary_filing_quote(literal, dart=dart, preserve_period_labels=causal_display,
                                         contract_stage=contract_stage):
                    display.append('“' + literal + '”')
                elif causal_display and literal.strip():
                    summary = qualitative_filing_excerpt(literal, dart=dart,
                        classification=record['classification'], preserve_contract_clauses=contract_clauses)
                    if summary:
                        display.append('회사 설명 요지 · ' + summary)
                    else:
                        undisplayed = True
            if undisplayed:
                display.append('표시 보류 · 등록 수치와 연결되지 않은 원문 구절은 해당 공시 참조')
            if not display:
                continue
            filing = (record.get('source_document_id') or ref, record['raw_artifact_sha256'], text)
            position, prior_quotes = filing_quotes.get(filing, (len(rows), ()))
            combined_quotes = tuple(dict.fromkeys((*prior_quotes, *display)))
            filing_quotes[filing] = position, combined_quotes
            text += '\n' + '\n'.join(combined_quotes)
            if prior_quotes:
                first = rows[position]
                refs = (*first.source_fact_ids, ref)
                rows[position] = _row('business', 'cited-filing-' + refs[0], text, facts=refs,
                    hashes=(*refs, record['raw_artifact_sha256']), formatting='cited-filing-context')
                continue
            keys = ()
        else:
            continue
        rows.append(_row('business', 'cited-filing-' + ref, text, facts=(ref,), numeric=keys,
                         hashes=(ref, record['raw_artifact_sha256']), formatting='cited-filing-context'))
    return rows


def _judgment_text(decision, axes, entry_lines, *, step2=False, price=None):
    score = decision["directional_buy_score"]
    if step2:
        from app.services.detailed_stock_message_service import reference_price_display
        quote = ('기준가격: '+reference_price_display(price.price,price.currency)
                 if price is not None and price.price is not None else '기준가격: 미확보')
        return "\n".join([entry_lines[-1], 'AI 분석 판단: '+decision['overall_direction'],
            '신규 매수자: '+axes['fundamental_attractiveness'],
            '보유자: '+{'HOLDABLE':'HOLD','REVIEW':'REVIEW','REDUCE':'REDUCE'}[decision['holder']],
            decision['holder_reason'], quote,
            f'판단 균형: BUY {score:.1f} : SELL {10-score:.1f}',
            '판단 확신도: '+{'HIGH':'높음','MEDIUM':'중간','LOW':'낮음'}[decision['confidence']]])
    return "\n".join([
        "AI 분석 판단: " + decision["overall_direction"],
        f"판단 균형: BUY {score:.1f} : SELL {10-score:.1f}",
        "판단 확신도: " + {"HIGH": "높음", "MEDIUM": "중간", "LOW": "낮음"}[decision["confidence"]],
        "신규 매수자: " + {"ATTRACTIVE": ("기업·가격 투자 매력 있음" if 'economic_reason' in axes else "기업 매력 있음"), "WAIT": "조건 확인 대기", "AVOID": "신규 매수 회피"}[
            axes["fundamental_attractiveness"]],
        *entry_lines,
        "보유자: " + {"HOLDABLE": "HOLD", "REVIEW": "REVIEW", "REDUCE": "REDUCE"}[decision["holder"]],
        decision["holder_reason"],
    ])


def _method_scenario_row(context, output):
    from app.services.valuation_method_owner import projection, presentation_lines, numeric_registry
    value = projection(context, output)
    if value is None:
        return None
    candidate = value['candidate']
    refs = (() if candidate is None else (candidate['candidate_id'],
        *candidate['denominator']['evidence_refs'], *(r['ref_id'] for r in candidate['evidence'])))
    return _row('valuation', 'independent-method-scenario', '\n'.join(presentation_lines(value)),
        facts=refs, hashes=(value['catalog_sha256'], value['owner_receipt_sha256'], digest(value)),
        numeric=tuple(r['key'] for r in numeric_registry(value)),
        formatting='accepted-independent-economic-method-v1')


def build_detailed_plan_v2(*, packet, base, b2_request, b2_result, authorization, entry_context=None):
    presentation = base
    if isinstance(base, KrForwardMessagePlan):
        render_kr(packet, base)
        base = base.base
    if not isinstance(base, DetailedStockMessagePlan):
        raise ValueError("detailed_v2_complete_business_owner_required")
    detailed_render(packet, base)
    context = canonical.semantic_input(b2_request)
    if (authorization.generation_id != base.execution_generation_id
            or authorization.source_generation_id != base.source_generation_id
            or context["source_generation"] != base.source_generation_id
            or context["ticker"] != base.ticker or authorization.ticker != base.ticker
            or context["security_id"] != authorization.security_id
            or authorization.core_sha256 != digest(base.core)
            or authorization.pass_a_sha256 != digest(base.pass_a)
            or authorization.pass_b_sha256 != digest(base.accepted_calibration.decision)
            or digest(context["authority_digests"]) != authorization.authority_sha256):
        raise ValueError("detailed_v2_current_authority_mismatch")
    if (b2_result.get("generation_id") != base.execution_generation_id
            or b2_result.get("ticker") != base.ticker
            or b2_result.get("security_id") != authorization.security_id
            or b2_result.get("authorization_sha256") != digest(authorization.model_dump(mode="json"))
            or b2_result.get("request_sha256") != authorization.request_sha256
            or b2_result.get("output_sha256") != digest(b2_result.get("output"))
            or b2_result.get("status") != "PASS"):
        raise ValueError("detailed_v2_accepted_b2_required")
    try:
        canonical.verify_accepted_output(b2_result, b2_request)
    except (KeyError, ValueError) as exc:
        raise ValueError('detailed_v2_semantic_reject') from exc
    output = b2_result["output"]["new_buyer_shadow"]
    axes = b2.presentation_plan(output, context)
    decision = base.accepted_calibration.decision
    price_session = _completed_price_session(packet, base, authorization.security_id)
    assessment = _entry_assessment(context, output['timing_context'], entry_context, packet.market, price_session)
    entry_lines, entry_refs = _entry_lines(output, context, entry_context, packet.market, price_session,
                                         assessment=assessment)
    step2 = context.get('step2_quality_version') == 1
    text = _judgment_text(decision, axes, entry_lines, step2=step2, price=base.valuation)
    row = _row("judgment", "axes-v2", text,
        facts=tuple(sorted(set(output["reason_evidence_refs"] + output["active_risk_refs"]
            + output["valuation_context"]["valuation_evidence_refs"] + axes["entry_timing"]["evidence_refs"]) | set(entry_refs))),
        hashes=(base.acceptance_sha256, digest(b2_result), digest(authorization.model_dump(mode="json"))),
        formatting="accepted-independent-b2-axes-v2")
    rows = (row, *(r for r in presentation.rows if r.section != "judgment"))
    if step2:
        rows += tuple(_cited_filing_rows(context, output, base.source_stock))
        # These are the exact accepted entry/economic lines, not a second model.
        for i, line in enumerate(entry_lines[:-1]):
            section = 'valuation' if line.startswith(('신규매수 근거:', '기업·가격 판단:')) else 'price'
            rows += (_row(section, 'step2-entry-'+str(i), line, facts=tuple(entry_refs),
                hashes=(digest(b2_result),digest(authorization.model_dump(mode='json'))),
                formatting='accepted-independent-b2-axes-v2'),)
    if packet.market == "us":
        rows += (*_reported_quarter_rows(packet, base), *_us_sr_rows(packet, base, axes, authorization.security_id))
    support = _selected_support_row(packet, base, axes["entry_timing"], authorization.security_id,
        new_buyer=axes["fundamental_attractiveness"], price_session=price_session, entry_context=entry_context)
    scenario_row = None
    if support is not None:
        rows += (support,)
        invalidation = _entry_invalidation_row(packet, base, assessment, price_session)
        if invalidation is not None:
            rows += (invalidation,)
        scenario_row = _entry_scenario_row(packet, base, assessment, price_session)
        if scenario_row is not None:
            rows += (scenario_row,)
    provider_reference = _provider_reference_row(context)
    if provider_reference is not None:
        rows += (provider_reference,)
    historical = _historical_price_row(context, output, assessment, scenario_row=scenario_row)
    if historical is not None:
        if 'valuation_method_owner' in context and not context.get('historical_price_context', {}).get('candidates'):
            # The historical path is unavailable, not every economic method.
            historical = _row(historical.section, historical.row_id.split(':', 1)[1],
                historical.text.replace('가격 후보 미생성', '역사 배수 가격 후보 미생성'),
                facts=historical.source_fact_ids, hashes=historical.source_hashes,
                numeric=historical.numeric_registry_keys, formatting=historical.formatting_contract)
        rows += (historical,)
    elif step2 and 'valuation_method_owner' not in context:
        rows += (_row('valuation','historical-price-unavailable',
            '경제적 선호 가격 미산출 · 적격 주당지표·역사적 배수 조합 미확보',
            facts=(),hashes=(digest(b2_request),),formatting='existing-deterministic-historical-reference-v1'),)
    method = _method_scenario_row(context, output)
    if method is not None:
        rows += (method,)
    binding = dict(base=presentation.acceptance_sha256, request=digest(b2_request), result=digest(b2_result),
        authorization=digest(authorization.model_dump(mode="json")), rows=[r.model_dump(mode="json") for r in rows])
    return DetailedStockMessagePlanV2(base=presentation, b2_request=b2_request, b2_result=b2_result,
        authorization=authorization, rows=rows, acceptance_sha256=digest(binding))


def render_detailed_v2(packet, plan, *, entry_context=None):
    expected = build_detailed_plan_v2(packet=packet, base=plan.base, b2_request=plan.b2_request,
        b2_result=plan.b2_result, authorization=plan.authorization, entry_context=entry_context)
    if expected != plan:
        raise ValueError("detailed_v2_plan_changed")
    model_input = canonical.semantic_input(plan.b2_request)
    if model_input.get('step2_quality_version') == 1:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        base = plan.base.base if isinstance(plan.base, KrForwardMessagePlan) else plan.base
        session = _completed_price_session(packet, base, plan.authorization.security_id)
        generated = datetime.fromisoformat(base.source_stock['packet']['generated_at'])
        header = [f'{packet.company_name}({packet.ticker})',
            '기준 완료장: '+(session or '미확보'),
            '분석 기준 시각(KST): '+generated.astimezone(ZoneInfo('Asia/Seoul')).strftime('%Y-%m-%d %H:%M')]
        text = _render_rows(packet, plan.rows, header=header,
            section_order=('judgment','core','business','valuation','price','flow',
                           'thesis_state','warnings','monitoring','reevaluation'))
    else:
        text = _render_rows(packet, plan.rows)
    forbidden = {"기존 등록 가격 규칙", "데이터 주의", "다음 확인", "미확인"}
    if any(line.strip() in forbidden for line in text.splitlines()):
        raise ValueError("detailed_v2_removed_heading")
    base = plan.base.base if isinstance(plan.base, KrForwardMessagePlan) else plan.base
    result = {"text": text, "generation_id": base.execution_generation_id,
              "plan_sha256": plan.acceptance_sha256, "content_sha256": digest(text), "status": "PASS"}
    if type(plan.authorization) is ProductionB2ExecutionAuthorizationV2:
        result['NO_SEND'] = True
    return result
