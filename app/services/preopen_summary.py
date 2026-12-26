"""Opening actions from accepted regular rows and existing applicability results."""

from collections import defaultdict
from dataclasses import dataclass

from app.services.market_session import NEW_YORK, SEOUL
from app.services.monitoring_summary import B2_OUTPUT_OMISSION_LABELS
from app.services.new_buyer_base_contract import number
from app.services.new_buyer_v2_contract import price_method
from app.services.preopen_applicability import Applicability
from app.services.preopen_market_summary import market_environment_lines
from app.services.price_structure_v3_renderer_service import _price_display


@dataclass(frozen=True)
class OpeningSummaryStock:
    row: dict
    applicability: Applicability | None = None
    price_line: str | None = None
    synthetic_price: bool = False
    supplement: str | None = None
    holder_reason: str | None = None
    economic_reason: str | None = None


_ENTRY_REASONS = {
    'SELECTED_SUPPORT_INVALID': '기존 지지 훼손 여부 확인',
    'SELECTED_WEEKLY_CONFIRMATION': '다음 완료 주봉 확인',
    'SUPPORT_RESISTANCE_OVERLAP': '지지·저항 중첩 해소 확인',
    'COMMON_CHART_RISK': '매도 압력 해소 확인',
    'CURRENT_PRICE_RISK_REWARD_CONDITIONAL': '지지 접근 시 손익비 확인',
    'CURRENT_PRICE_RISK_REWARD_POOR_CHASE': '추격 손익비 불리',
    'CURRENT_PRICE_RISK_REWARD_MISSING': '적격 저항·무효화선 확보 필요',
    'NO_ELIGIBLE_SUPPORT': '적격 지지 구간 확보 필요',
    'ENTRY_FRAME_UNLINKED': '지지·완료봉·가격 기준 연결 확인',
    'PRICE_SESSION_MISMATCH': '종가·차트 기준일 일치 확인',
}
_ECONOMIC_LIMITS = {
    'HISTORICAL_DISTRIBUTION_INSUFFICIENT': '적격 역사배수 표본 부족',
    'FILING_BASIS_UNAVAILABLE': '공식 주당 지표·가격 기준 확인',
    'METHOD_NOT_SELECTED': '가치 시나리오 미선택',
}
_SCOPES_CHECKED = {
    'filings': {'NO_SIGNIFICANT_CHANGE', 'CONFIRMED_CHANGE', 'FILING_REVIEW', 'HEADLINE_REVIEW'},
    'news': {'NO_SIGNIFICANT_CHANGE', 'HEADLINE_REVIEW'},
}
_OPENING_PRICE_CHANGES = {
    'STOP_REACHED': '장전 가격이 기존 무효화선 이하',
    'TARGET_REACHED': '장전 가격이 기존 목표 저항 도달·상회',
    'STRUCTURE_REVIEW': '기존 지지 구조 재검토 상태',
}
_TIMEFRAMES = {'D': '일봉', 'W': '주봉', 'M': '월봉',
               'daily': '일봉', 'weekly': '주봉', 'monthly': '월봉'}


def opening_stock_labels(market, rows, roster):
    if market != 'kr':
        return {}
    labels = {}
    for row in (*roster, *rows):
        ticker = row['ticker']
        security = (row.get('preopen') or {}).get('security')
        if (not isinstance(security, dict) or security.get('ticker') != ticker
                or not security.get('canonical_company_id') or not security.get('canonical_security_id')):
            continue
        name = security.get('company_name')
        if isinstance(name, str):
            name = ' '.join(name.split())
            if name and name != ticker:
                labels[ticker] = f'{name}({ticker})'
    return labels


def _group_lines(label, groups):
    for reason, tickers in groups.items():
        # Keep groups readable when the watchlist grows.
        for start in range(0, len(tickers), 12):
            yield f"{label} · {', '.join(tickers[start:start + 12])} · {reason}"


def _brief_reason(text):
    text = ' '.join(text.split())
    return text if len(text) <= 85 else text[:84].rstrip() + '… (상세 참조)'


def _economic_scenario(review):
    candidate = review.get('candidate')
    if not candidate:
        return None
    currency = candidate['currency']
    low, high = (_price_display(candidate[key], currency) for key in ('low', 'high'))
    line = f'조건부 {price_method(candidate)} 가치 범위 {low}–{high}'
    if review.get('preferred_boundary') == 'NONE':
        line += ' · 선호가 미선택'
    if candidate.get('quote_basis_comparable') is not True:
        line += ' · 현재가 비교 기준 미확정'
    return line


def _same_barrier(current, scenario, projection):
    """One retained zone can serve two paths only when its full meaning agrees."""
    left, right = current.get('possible_barrier_basis') or {}, scenario.get('blocker_basis') or {}

    def identity(barrier, path, *, support=False):
        anchors = barrier.get('anchor_refs')
        frame = _TIMEFRAMES.get(barrier.get('timeframe'))
        role = barrier.get('role_basis')
        basis = barrier.get('price_basis') or path.get('price_basis') or projection.get('price_basis')
        overlap = barrier.get('overlap', path.get('overlap', False))
        if 'overlap' in barrier and 'overlap' in path and barrier['overlap'] != path['overlap']:
            return None
        if (not barrier.get('zone_id') or not frame or not role or not basis
                or not isinstance(anchors, (tuple, list)) or not anchors
                or any(not isinstance(ref, str) or not ref for ref in anchors)
                or type(overlap) is not bool):
            return None
        unresolved = role == 'ROLE_TRANSITION_UNCONFIRMED'
        if support and scenario.get('reason') == 'INTERMEDIATE_ROLE_UNCONFIRMED' and not unresolved:
            return None
        return (barrier['zone_id'], frame, tuple(sorted(anchors)), role, basis, overlap,
                number(barrier.get('zone_low')), number(barrier.get('zone_high')))

    key = identity(left, current)
    return key is not None and key == identity(right, scenario, support=True)


def _conditions(row, *, clarify_paths=False, merge_common=False):
    projection = row.get('preopen') or {}
    support = projection.get('support') or {}
    scenario = projection.get('support_scenario') or {}
    current = projection.get('current_scenario') or {}
    currency = projection.get('currency')

    def band(start, end):
        lo, hi = number(start), number(end)
        if currency and lo is not None and hi is not None and 0 < lo <= hi:
            return f'{_price_display(lo, currency)}–{_price_display(hi, currency)}'
        return None

    conditions = []
    if projection.get('technical_state') == 'ADVERSE':
        conditions.append('기술 구조 약세')
    blocked = row.get('entry_quality') == 'BLOCKED'
    if blocked:
        conditions.append('지지 구조 재검토')
    elif support.get('candidate_id'):
        rr2 = band(scenario.get('rr2_low'), scenario.get('rr2_high'))
        support_band = band(support.get('low'), support.get('high'))
        if scenario.get('intersection') == 'DISPLAYABLE' and rr2:
            conditions.append('지지 진입 가정 RR2 ' + rr2)
        elif support_band:
            conditions.append('관찰 지지 ' + support_band)
            if scenario.get('intersection') == 'EMPTY':
                conditions.append('RR2 교집합 없음')
    stop = number(current.get('stop'))
    if currency and current.get('stop_ref') and stop is not None and stop > 0:
        frame = _TIMEFRAMES.get(current.get('stop_timeframe'))
        conditions.append(f"무효화 {_price_display(stop, currency)}" + (f' ({frame} 완료봉)' if frame else ''))
    if not blocked:
        if not clarify_paths:
            # Preserve historical V1/legacy presentation for saved readback.
            barrier = scenario.get('blocker_basis') or current.get('possible_barrier_basis') or {}
            if span := band(barrier.get('zone_low'), barrier.get('zone_high')):
                if scenario.get('overlap'):
                    frame = _TIMEFRAMES.get(barrier.get('timeframe'))
                    label = f'{frame} 저항' if frame else '중첩 저항'
                    conditions.append(f'{label} {span}')
                else:
                    unresolved = (barrier.get('role_basis') == 'ROLE_TRANSITION_UNCONFIRMED'
                                  or scenario.get('reason') == 'INTERMEDIATE_ROLE_UNCONFIRMED')
                    if unresolved and number(current.get('rr')) is not None and row.get('rr'):
                        conditions.append(f"기준본 당시 RR {row['rr']}")
                    conditions.append(f'중간 장벽 {span}' + (' 역할 미확정' if unresolved else ''))
            elif current.get('possible_barrier') is not None or scenario.get('assumption'):
                conditions.append('중간 장벽의 역할 확인')
            return conditions
        # These are different entry paths. A support-entry blocker can be below
        # the baseline close; it must not replace a barrier on the current path.
        current_barrier = current.get('possible_barrier_basis') or {}
        support_barrier = scenario.get('blocker_basis') or {}
        current_span = band(current_barrier.get('zone_low'), current_barrier.get('zone_high'))
        support_span = band(support_barrier.get('zone_low'), support_barrier.get('zone_high'))
        if current_span or support_span:
            if number(current.get('rr')) is not None and row.get('rr'):
                conditions.append(f"기준본 당시 RR {row['rr']}")
            common = bool(merge_common and current_span and support_span
                          and _same_barrier(current, scenario, projection))
            if common:
                unresolved = current_barrier.get('role_basis') == 'ROLE_TRANSITION_UNCONFIRMED'
                conditions.append(f'두 진입 경로 공통 중간 장벽 {current_span}'
                                  + (' 역할 미확정' if unresolved else '')
                                  + (' · 지지와 중첩' if scenario.get('overlap') else ''))
            elif current_span:
                unresolved = current_barrier.get('role_basis') == 'ROLE_TRANSITION_UNCONFIRMED'
                conditions.append(f'기준가 경로 중간 장벽 {current_span}'
                                  + (' 역할 미확정' if unresolved else ''))
            if support_span and not common:
                if scenario.get('overlap'):
                    frame = _TIMEFRAMES.get(support_barrier.get('timeframe'))
                    label = f'{frame} 저항' if frame else '중첩 저항'
                    conditions.append(f'지지 접근 가정 {label} {support_span} · 지지와 중첩')
                else:
                    unresolved = (support_barrier.get('role_basis') == 'ROLE_TRANSITION_UNCONFIRMED'
                                  or scenario.get('reason') == 'INTERMEDIATE_ROLE_UNCONFIRMED')
                    conditions.append(f'지지 접근 가정 중간 장벽 {support_span}'
                                      + (' 역할 미확정' if unresolved else ''))
        else:
            if current.get('possible_barrier') is not None:
                conditions.append('기준가 경로 중간 장벽의 역할 확인')
            if scenario.get('assumption'):
                conditions.append('지지 접근 가정 중간 장벽의 역할 확인')
    return conditions


def _omission(status, *, modern=False):
    if status.endswith('_UNISSUED_TIMEOUT'):
        stage = status.removesuffix('_UNISSUED_TIMEOUT') if modern else status.split('_', 1)[0]
        return f"{stage} · 본 분석 시간 초과 · 상세 미완료"
    if modern:
        for suffix, label in (('_NOT_ATTEMPTED_DEADLINE', '미시도 (보호 일정·실행 마감)'),
                              ('_NOT_ATTEMPTED_BUDGET', '미시도 (실행 계획 호출 한도)')):
            if status.endswith(suffix):
                return status.removesuffix(suffix) + ' · ' + label
    from app.services.monitoring_summary import RECOVERY_OMISSION_LABELS

    return {
        **B2_OUTPUT_OMISSION_LABELS,
        **RECOVERY_OMISSION_LABELS,
        'UNKNOWN_LIMIT': '제한 근거 · 신규·보유 판단 미확정',
        'LEGACY': '과거 형식 · 구조화 판단 미확보',
    }.get(status, '본 분석 미완료 · 상세 미발행')


def _method_limitation(row):
    """Old method availability is not the saved economic decision's rationale."""
    review = row.get('price_review') or {}
    if (review.get('archive_outcome') == 'HISTORICAL_DISTRIBUTION_INSUFFICIENT'
            and row.get('valuation_history_policy') != 'CURRENT_MULTIPLES_ONLY_V1'):
        return '구 기준본의 적격 역사배수 표본 부족 · 경제 판단과 별도인 방법 제한'
    return None


def _prior_limitation_lines(row):
    """Quote the saved limitation metadata at its own assessment date."""
    view = row.get('financial_limitation')
    if (not isinstance(view, dict) or view.get('reason') != 'EXISTING_FINANCIAL_FRESHNESS_STALE'
            or any(not isinstance(view.get(key), str) or not view[key].strip()
                   for key in ('selected_period', 'filing_date', 'market_date'))
            or type(view.get('age_days')) is not int or view['age_days'] < 0
            or type(view.get('cadence_days')) is not int or view['cadence_days'] <= 0):
        return []
    from app.services.financial_limitation_presentation import limitation_lines

    return ['기준본 당시 자료 제한 · ' + line for line in limitation_lines(view, compact=True)]


def _stock_lines(stocks, labels, *, current, full_risk=False, clarify_scopes=False, modern=False,
                 preserve_avoid_reason=False):
    observation, waiting, holder_risks = [], defaultdict(list), []
    method_notes = defaultdict(list)
    held, limited = defaultdict(list), defaultdict(list)
    for item in stocks:
        row, result = item.row, item.applicability
        ticker, status = row['ticker'], row['status']
        subject = labels.get(ticker, ticker)
        if status != 'COMPLETE':
            reason = _omission(status, modern=modern)
            if clarify_scopes and (prior_limitations := _prior_limitation_lines(row)):
                reason += ' · ' + ' · '.join(prior_limitations)
            limited[reason].append(subject)
            continue
        if not current:
            continue
        economic = row.get('economic')
        projection = row.get('preopen') or {}
        review = row.get('price_review') or {}
        thesis = review.get('business') or {}
        thesis_risk = ((thesis['reason'] if full_risk else _brief_reason(thesis['reason'])) if thesis.get('reason') and
                       thesis.get('assessment') in {'CURRENT_MATERIAL', 'UNRESOLVED'} else None)
        entry_reason = projection.get('entry_reason')
        reason = _ENTRY_REASONS.get(entry_reason)
        action = row.get('action_class')
        conditions = _conditions(row, clarify_paths=clarify_scopes, merge_common=modern)
        if modern and (limitation := _method_limitation(row)):
            method_notes[limitation].append(subject)
        if entry_reason == 'CURRENT_PRICE_RISK_REWARD_CONDITIONAL' and any(
            line.startswith('지지 진입 가정 RR2 ') for line in conditions
        ):
            reason = None
        economic_scenario = _economic_scenario(review)
        if (method := row.get('economic_method')) and method.get('candidate'):
            from app.services.valuation_method_owner import presentation_lines
            economic_scenario = presentation_lines(method, compact=True)[0]
        price_change = _OPENING_PRICE_CHANGES.get(result.price.status) if result else None
        price_signal = ([price_change or result.action, item.price_line]
                        if result and (price_change or result.review in {'CONFIRMED', 'CONFIRMED_CONDITIONAL'})
                        else [])
        if economic == 'ATTRACTIVE':
            label = {'REVIEW_NOW': '종가 기준 검토 가능', 'CONDITIONAL': '종가 기준 조건부 검토',
                     'AVOID': '종가 기준 신규 회피'}.get(action, '진입 조건 확인 대기')
            observation.append(' · '.join(filter(None, [
                subject, '경제적 매력', label, reason, economic_scenario, *conditions, *price_signal,
            ])))
        elif price_signal:
            observation.append(' · '.join(filter(None, [subject, *price_signal])))
        avoidance = economic == 'AVOID' or action == 'AVOID'
        if avoidance:
            risk = ('기존 중대 위험' if projection.get('active_material_risk') else
                    '기업·가격 회피 조건 재검토')
            if thesis.get('assessment') == 'CURRENT_MATERIAL' and thesis_risk:
                risk = thesis_risk
            if preserve_avoid_reason:
                details = [item.economic_reason,
                           '기존 중대 위험' if projection.get('active_material_risk') else None,
                           thesis_risk]
                risk = ' · '.join(dict.fromkeys(part for part in details if part)) or risk
            waiting['신규 회피', risk].append(subject)
        elif economic == 'WAIT':
            economic_reason = item.economic_reason if modern else _ECONOMIC_LIMITS.get(review.get('archive_outcome'))
            if not economic_reason and review.get('selection_limits'):
                economic_reason = next((text for flag, text in (
                    ('BUSINESS_GATE', '기업 근거 보강'), ('CONFIDENCE_VETO', '확신 제한 근거 확인'),
                    ('VALUATION_UNRESOLVED', '가치평가 미확정'),
                ) if flag in review['selection_limits']), None)
            if modern and not economic_reason:
                economic_reason = '경제 판단 근거 미확인 · 기준본 상세 참조'
                if row.get('action'):
                    economic_reason += ' · 기존 행동 조건 ' + row['action']
            condition = ' · '.join(filter(None, [economic_reason, reason, economic_scenario, *conditions]))
            waiting['매수 대기', condition or '기존 기업·가격 조건 충족 확인'].append(subject)
        elif economic != 'ATTRACTIVE':
            waiting['신규 판단', '구조화 매수 판단 미확인'].append(subject)
        holder = row.get('holder')
        if holder == 'HOLD':
            if modern and item.holder_reason:
                holder_risks.append(f'{subject} · 보유 유지 · {item.holder_reason}')
            else:
                held['기존 보유 판단'].append(subject)
        elif holder in {'REVIEW', 'REDUCE'}:
            label = '보유 재검토' if holder == 'REVIEW' else '보유 축소'
            risk = thesis_risk
            if avoidance and risk and thesis.get('assessment') == 'CURRENT_MATERIAL':
                risk = '위 신규 회피의 사업 위험 재확인'
            if item.holder_reason:
                risk = item.holder_reason
            elif not risk:
                risk = ('기존 중대 위험 재확인' if projection.get('active_material_risk') else
                        '기업 위험·보유 조건 재확인 (상세 참조)')
            holder_risks.append(f'{subject} · {label} · {risk}')
    disposition = [line for (label, reason), tickers in waiting.items()
                   for line in _group_lines(label, {reason: tickers})]
    disposition.extend(holder_risks)
    disposition.extend(_group_lines('보유 유지', held))
    disposition.extend(_group_lines('독립 방법 제한', method_notes))
    disposition.extend(_group_lines('제한', limited))
    disposition.extend(labels.get(item.row['ticker'], item.row['ticker']) + ' · ' + item.supplement
                       for item in stocks if item.supplement)
    return observation, disposition


def _coverage_line(coverage, topic, denominator, *, clarify_scope=False):
    by_stock = defaultdict(list)
    captured, responded = False, set()
    for row in coverage:
        if row.get('topic') == topic and row.get('ticker'):
            by_stock[row['ticker']].append(row['status'])
            capture = row.get('http_capture')
            if isinstance(capture, dict):
                captured = True
                if any(type(attempt.get('http_status')) is int
                       and 200 <= attempt['http_status'] < 300
                       and attempt.get('read_outcome') == 'PARSED'
                       for attempt in capture.get('attempts', ()) if isinstance(attempt, dict)):
                    responded.add(row['ticker'])
    checked = sum(all(status in _SCOPES_CHECKED[topic] for status in statuses)
                  for statuses in by_stock.values())
    label = '공시' if topic == 'filings' else '뉴스'
    if not by_stock:
        return f'{label} 확인 범위 미확인'
    scope = f'{label} 범위 확인 {checked}/{denominator}종목' if denominator else f'{label} 범위 확인 {checked}종목'
    if clarify_scope and captured:
        response = (f'{label} 조회 응답 {len(responded)}/{denominator}종목' if denominator
                    else f'{label} 조회 응답 {len(responded)}종목')
        return response + ' · ' + scope
    return scope


def render_opening_summary(market, window, base, sources, generated_at, *,
                           stocks, labels, changes, base_status, supplemented=0, compact=False,
                           clarify_scopes=False, modern=False, preserve_avoid_reason=False):
    country, zone, clock_name = ('한국', SEOUL, 'KST') if market == 'kr' else ('미국', NEW_YORK, 'ET')
    total = len(stocks)
    completed = sum(stock.row['status'] in {'COMPLETE', 'LEGACY', 'UNKNOWN_LIMIT'} for stock in stocks)
    omitted = total - completed
    ready = sum(stock.row['status'] == 'COMPLETE' for stock in stocks)
    stamp = generated_at.astimezone(zone)
    heading = [f'[{country} 장전 요약] {window.opening_session} · {stamp:%H:%M} {clock_name}',
               f'기준 완료장 {window.base_session} · 본 분석 {base_status}']
    if base.cutoff:
        heading.append(f'본 분석 자료 기준 {base.cutoff.astimezone(zone):%Y-%m-%d %H:%M} {clock_name}')
    if total:
        scope = '현재 기준' if base.is_current else f'{base.session} 과거 참고'
        heading.append((f'{scope} · 기준본 문안 {completed}/{total} · 기준본 미발행 {omitted} · '
                        f'기준본 판단 완료 {ready}') if compact else
                       f'{scope} · 문안 {completed}/{total} · 미발행 {omitted} · 판단 완료 {ready}')
        if supplemented:
            heading.append(f'장전 보충 완료 {supplemented}종목 · 현재 완료 {ready}/{total}종목')
    else:
        heading.append('대상·미발행 수 미확인')

    observations, disposition = _stock_lines(stocks, labels, current=base.is_current, full_risk=compact,
        clarify_scopes=clarify_scopes, modern=modern, preserve_avoid_reason=preserve_avoid_reason)
    if not base.is_current:
        observations.append('현재 적용할 본 분석 미확보 · 현재 신규 후보 확인 보류')
    statuses = [item.applicability for item in stocks if item.applicability and not item.synthetic_price]
    prices = sum(result.price.confirmed for result in statuses)
    compare = sum(result.price.close_change_pct is not None for result in statuses)
    raw_only = sum(result.price.raw_close_reference is not None for result in statuses)
    chart_compare = compare - raw_only
    immediate = sum(result.review == 'CONFIRMED' for result in statuses)
    conditional = sum(result.review == 'CONFIRMED_CONDITIONAL' for result in statuses)
    today = [
        (f'장전 실제 가격 {prices}종목 · 무조정 종가 비교 {raw_only}종목 · 차트 기준 비교 {chart_compare}종목'
         if raw_only else f'장전 실제 가격 {prices}종목 · 종가 비교 {compare}종목')
        if prices else '장전 실제 가격 미확보',
        f'장전 신규 검토 {immediate}종목 · 조건부 {conditional}종목' if chart_compare else
        '장전 신규 검토 미확인 · 개장 후 가격과 기존 진입 조건 대조',
    ]
    from app.services.preopen_collection_report import opening_quote_report_line
    if quote_note := opening_quote_report_line(
        sources['coverage'], (item.row.get('ticker') for item in stocks)):
        today.append(quote_note)
    if synthetic := sum(item.synthetic_price for item in stocks):
        today.append(f'장전 합성 시세 재생 {synthetic}종목 · 종가 비교 '
                     f'{sum(item.applicability.price.close_change_pct is not None for item in stocks if item.synthetic_price)}종목')
    today.append(' · '.join(_coverage_line(sources['coverage'], topic, total, clarify_scope=clarify_scopes)
                            for topic in ('filings', 'news')))
    if tickers := [labels.get(item.row['ticker'], item.row['ticker']) for item in stocks
                   if item.applicability and not item.synthetic_price
                   and item.applicability.review in {'CONFIRMED', 'CONFIRMED_CONDITIONAL'}]:
        today.extend(_group_lines('장전 확인 대상', {'개장 후 기존 진입 조건 재확인': tickers}))
    if tickers := [labels.get(item.row['ticker'], item.row['ticker']) for item in stocks
                   if item.applicability and not item.synthetic_price
                   and item.applicability.price.status in _OPENING_PRICE_CHANGES]:
        today.extend(_group_lines('무효화·저항·구조 재확인', {'기존 완료봉 조건 대조': tickers}))

    changes_fallback = ('중요 신규 변경 확인 기록 없음 · 확인 범위는 아래 참조'
                        if any(row.get('topic') in {'filings', 'news'} for row in sources['coverage'])
                        else '장전 공시·뉴스 추가 관측 미확보')
    from app.services.preopen_collection_report import opening_event_note
    note = opening_event_note(sources['coverage'], total,
        prior_unknown=(sources.get('collection_report') or {}).get('prior_collector_outcome') == 'UNCONFIRMED',
        identity_only=(getattr(base, 'lookup_source', None) or {}).get('kind') == 'CURRENT_REGISTRATION_IDENTITY_ONLY')
    if note:
        changes_fallback = note
        if changes:
            today.append(note)
    sections = (
        ('시장 환경', market_environment_lines(market, window, base, sources,
                                           as_of=min(window.collection_end, generated_at),
                                           modern=modern), '적격 시장 관측 미확보'),
        ('신규 투자자 관찰', observations, '관찰할 경제적 매력·장전 가격 조건 없음 또는 미확인'),
        ('매수 대기·회피와 보유 위험', disposition, '현재 적용 가능한 구조화 판단 미확보'),
        ('공시·뉴스 확인 사항', changes, changes_fallback),
        ('오늘 할 일', today, ''),
    )
    if compact:
        heading.append('시장 관측은 장전 브리핑 참조 · 기존 판단과 오늘 확인 조건을 구분')
        sections = sections[1:]
    return '\n\n'.join(['\n'.join(heading), *(
        '\n'.join([f'[{title}]', *(lines or [fallback])]) for title, lines, fallback in sections
    )])
