"""Shared, source-bound entry assessment for B2 input and final presentation.

Price location is one input. The selected candidate's existing risk/reward,
invalidation and obstacle evidence determine execution quality. No new chart
calculations, model judgments or data permissions are introduced here.
"""
from dataclasses import asdict, dataclass
from decimal import Decimal
import json

from app.services.entry_price_basis import frame_matches_price
from app.services.unified_snapshot_contract import digest

CONTRACT = 'selected-entry-execution-context-v1'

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



def _entry_assessment(model_input, timing, context, market, session):
    """Assess the frozen B context once, without promoting reference-only zones."""
    from app.services.new_buyer_base_contract import number
    from app.services.new_buyer_input_owner import _statement, tactical_catalog

    location, warnings, failure = None, [], None
    invalidation_ref, invalidation_price, invalidation_timeframe = None, None, None
    scenario = None

    def assessed(quality, code, note, refs=(), confirmation=None):
        refs = tuple(sorted(refs))
        result = EntryAssessment(quality=quality, reason_code=code,
            location=location or '진입 판단: ' + note, note=note,
            next_confirmation=confirmation, failure_condition=failure,
            warnings=tuple(warnings), evidence_refs=refs,
            confirmed_breakout=_confirmed_breakout(context, refs),
            invalidation_ref=invalidation_ref, invalidation_price=invalidation_price,
            invalidation_timeframe=invalidation_timeframe, scenario=scenario)
        if 'entry_execution_context' in model_input:
            frozen = freeze_assessment(result, selected=timing['selected'],
                price=context['current_price'], context_sha256=model_input['authority_digests']['context'])
            if frozen != model_input['entry_execution_context']:
                raise ValueError('entry_execution_assessment_drift')
        return result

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


def freeze_assessment(value, *, selected, price, context_sha256):
    """JSON projection of the single existing assessment, bound to its inputs."""
    body = json.loads(json.dumps(asdict(value), default=str))
    body.update(contract=CONTRACT, selected=selected, price=price,
                context_sha256=context_sha256)
    return body


def bind_subject(subject, context):
    """Freeze execution quality at the original B-context -> B2 boundary."""
    from app.services.new_buyer_base_contract import timing

    model_input = dict(ticker=subject['ticker'], security_id=subject['security_id'],
        source_generation=subject['source_generation_id'], authority_digests=subject['frozen_authority'])
    if 'selected_entry_scenario' in subject:
        model_input['selected_entry_scenario'] = subject['selected_entry_scenario']
    location_subject = {key: value for key, value in subject.items() if key != 'entry_execution_context'}
    price = subject['current_price']
    result = _entry_assessment(model_input, timing(location_subject), context,
        {'KRW': 'kr', 'USD': 'us'}.get(price.get('currency')), price.get('as_of'))
    return freeze_assessment(result, selected=subject['selected_tactical_candidate'],
        price=price, context_sha256=subject['frozen_authority']['context'])


def timing_with_execution(location, execution):
    """Keep location explicit without labelling every in-zone price favorable."""
    if execution.get('contract') != CONTRACT or execution.get('selected') != location['selected']:
        raise ValueError('entry_execution_timing_binding_mismatch')
    result = dict(location, execution_quality=execution['quality'],
                  execution_reason=execution['reason_code'], execution_context_sha256=digest(execution))
    if location['relation'] == 'INSIDE' and execution['quality'] != 'SUPPORTED':
        result.update(state='WAIT_FOR_CONFIRMATION', reason='SELECTED_ENTRY_EXECUTION_NOT_READY')
    elif location['relation'] != 'UNRESOLVED' and execution['quality'] == 'BLOCKED':
        result.update(state='WAIT_FOR_CONFIRMATION', reason='SELECTED_ENTRY_EXECUTION_NOT_READY')
    return result
