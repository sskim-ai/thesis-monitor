"""Bound, descriptive source limitations for newly constructed B2 requests.

Execution completion and source coverage are different dimensions. This owner
does not repair bars, recalculate indicators, or grant any valuation permission.
Requests without the explicit marker keep their original rendering and hashes.
"""
from app.services.unified_snapshot_contract import digest

CONTRACT = 'source-quality-presentation-v1'
CONTRACT_V2 = 'source-quality-presentation-v2'
CONTRACT_V3 = 'source-quality-presentation-v3'
CONTRACT_V4 = 'source-quality-presentation-v4'
DISPLAY_CONTRACT = 'investor-source-quality-display-v1'
_LABELS = {'daily': '일봉', 'weekly': '주봉', 'monthly': '월봉'}


def project(context, *, contract=CONTRACT):
    if contract not in (CONTRACT, CONTRACT_V2, CONTRACT_V3, CONTRACT_V4):
        raise ValueError('source_quality_contract_unknown')
    native = context.get('native_technical_context')
    technical = None
    if native is not None:
        periods = []
        for timeframe in _LABELS:
            row = native.get('periods', {}).get(timeframe)
            if row is None:
                continue
            refs = row.get('evidence_refs') or {}
            periods.append(dict(timeframe=timeframe, status=row['status'],
                reasons=list(row.get('reasons', ())), source_sha256=row.get('source_hash'),
                as_of=row.get('as_of'), indicator_count=len(row.get('indicators', {})),
                usable_indicator_count=len(refs),
                withheld_indicator_count=sum(value is None for value in row.get('indicators', {}).values())))
            if contract in (CONTRACT_V2, CONTRACT_V3, CONTRACT_V4):
                periods[-1]['completed_row_count'] = row.get('completed_row_count')
                periods[-1]['calculation_row_count'] = row.get('calculation_row_count')
                periods[-1]['unavailable_indicators'] = {
                    field: row.get('indicator_quality', {}).get(field, 'UNAVAILABLE_FOR_MONITORING')
                    for field in row.get('indicators', {}) if field not in refs}
        technical = dict(input_sha256=digest(native), periods=periods,
            price_structure_available=bool(context.get('technical_structure_context')),
            price_structure_sha256=digest(context.get('technical_structure_context', [])))
    qualification = ((context.get('provider_reference_context') or {}).get('economic_qualification')
                     or context.get('provider_valuation_economic_qualification'))
    result = dict(contract=contract, ticker=context['ticker'], source_generation=context['source_generation'],
        technical=technical, valuation_qualification_sha256=digest(qualification) if qualification else None)
    return dict(**result, sha256=digest(result))


def attach(context):
    context['source_quality_context'] = project(context, contract=CONTRACT_V4)


def verify(context):
    value = context.get('source_quality_context')
    if value is not None and (not isinstance(value, dict) or value != project(context, contract=value.get('contract'))):
        raise ValueError('source_quality_context_changed')
    return value


def verify_projection(value, *, ticker):
    if (not isinstance(value, dict) or value.get('contract') not in (CONTRACT, CONTRACT_V2, CONTRACT_V3, CONTRACT_V4)
            or value.get('ticker') != ticker
            or value.get('sha256') != digest({k: v for k, v in value.items() if k != 'sha256'})):
        raise ValueError('source_quality_summary_changed')


def limitation_periods(value):
    return [row for row in (value.get('technical') or {}).get('periods', ())
            if row['status'] != 'AVAILABLE' or not row['usable_indicator_count']
            or (value.get('contract') in (CONTRACT_V2, CONTRACT_V3, CONTRACT_V4)
                and row['usable_indicator_count'] < row['indicator_count'])]


def presentation_lines(value, *, investor_clarity=False, source_stock=None):
    if investor_clarity:
        return _investor_presentation_lines(value, source_stock or {})
    if value.get('contract') == CONTRACT_V4:
        return _presentation_lines_v3(value, explain_required_history=True)
    if value.get('contract') == CONTRACT_V3:
        return _presentation_lines_v3(value)
    technical = value.get('technical') or {}
    limited = limitation_periods(value)
    if not limited:
        return []
    lines = []
    invalid = [row for row in limited if row['status'] == 'INVALID']
    unavailable = [row for row in limited if row['status'] != 'INVALID'
                   and (row['status'] != 'AVAILABLE' or not row['usable_indicator_count'])]
    partial = [row for row in limited if row['status'] == 'AVAILABLE' and row['usable_indicator_count']]
    if invalid:
        labels = '·'.join(_LABELS[row['timeframe']] for row in invalid)
        source_invalid = any('NATIVE_INDICATOR_SOURCE_ROWS_INVALID' in row['reasons'] for row in invalid)
        lines.append(f"자료 제한 · {labels} 지표는 " +
            ('원본 가격 자료의 오류로 사용하지 않습니다.' if source_invalid else '원본 검증을 통과하지 못해 사용하지 않습니다.'))
    if unavailable:
        labels = '·'.join(_LABELS[row['timeframe']] for row in unavailable)
        lines.append(f'자료 제한 · {labels}의 적격 기술지표를 확보하지 못했습니다.')
    for row in partial:
        label = _LABELS[row['timeframe']]
        names = ', '.join(sorted(row.get('unavailable_indicators', {})))
        lines.append(f"자료 제한 · {label} 적격 지표 {row['usable_indicator_count']}/{row['indicator_count']}개"
            + (f" · 미산출/사용 제한: {names}" if names else '')
            + (f" · 완료봉 {row['completed_row_count']}개" if row.get('completed_row_count') is not None else '')
            + '. 해당 지표만 사용 제한하며 나머지 적격 지표는 유지합니다.')
    available = [row for row in technical.get('periods', ())
                 if row['status'] == 'AVAILABLE' and row['usable_indicator_count']]
    remaining = ['·'.join(_LABELS[row['timeframe']] for row in available) + '의 제공된 적격 지표'] if available else []
    if technical.get('price_structure_available'):
        remaining.append('별도 수락된 가격 구조')
    if remaining:
        lines.append('사용 범위 · ' + '와 '.join(remaining) + '는 각 근거 범위에서 참고합니다.')
    return lines


def _source_states(value, source):
    """Read original typed owners only from this already-bound Source subject."""
    stocks = source.get('packet', {}).get('stocks') or ()
    if (len(stocks) != 1 or source.get('ticker') != value.get('ticker')
            or stocks[0].get('ticker') != value.get('ticker')
            or source.get('fresh_run_id') != value.get('source_generation')):
        return {}, {}
    stock = stocks[0]
    chart = stock.get('technical_chart_state') or {}
    price = stock.get('current_price_state') or {}
    if chart.get('contract') != 'chart-target-availability-v1':
        chart = {}
    if (price.get('contract') != 'completed-current-price-state-v1'
            or price.get('ticker') != value.get('ticker')
            or price.get('source_generation') != value.get('source_generation')):
        price = {}
    return chart, price


def _period_reason(row):
    reasons = set(row.get('reasons', ()))
    if row.get('status') == 'INVALID':
        return ('원본 가격 자료 검증 실패' if 'NATIVE_INDICATOR_SOURCE_ROWS_INVALID' in reasons
                else '원본 지표 검증 실패')
    if 'daily_last_completed_session_mismatch' in reasons:
        return '적격 일봉의 기준일이 현재 대상 세션과 다름'
    if 'COMPLETED_NATIVE_ROWS_UNAVAILABLE' in reasons:
        if type(row.get('calculation_row_count')) is int and row['calculation_row_count'] > 0:
            return '원본 이력은 있으나 현재 적격 완료봉이 없음'
        return '현재 적격 완료봉 미확보'
    if 'NATIVE_INDICATOR_ARTIFACT_UNAVAILABLE' in reasons:
        return '원본 지표 자료 미확보'
    if 'FINALITY_OR_PERIOD_LABEL_UNPROVEN' in reasons:
        return '봉 완료 또는 기간 기준 미확정'
    if 'NATIVE_SCOPE_NOT_MONITORING' in reasons:
        return '현재 모니터링용 사용 범위 미충족'
    if 'NATIVE_COMPLETED_ROW_INDICATORS_UNAVAILABLE' in reasons:
        return '선택 완료봉의 지표 미확보'
    return '현재 적격 지표 미확보, 세부 원인 미제공'


def _partial_indicator_reasons(row):
    groups = {}
    for field, code in row.get('unavailable_indicators', {}).items():
        reason = ('필요한 선행 이력 부족' if _required_history_reason(row, field, code)
                  else _INDICATOR_LIMIT_LABELS.get(code, '사용 제한의 세부 원인 미확인'))
        groups[reason] = groups.get(reason, 0) + 1
    return ' · '.join(f'{reason} {count}개' for reason, count in groups.items())


def _investor_presentation_lines(value, source):
    """Compact explanation, leaving original projection/Native eligibility intact."""
    limited = limitation_periods(value)
    if not limited:
        return []
    technical = value.get('technical') or {}
    periods = {row['timeframe']: row for row in technical.get('periods', ())}
    chart, price = _source_states(value, source)
    integrity = chart.get('integrity') or {}
    daily_limited = any(row['timeframe'] == 'daily' and not row['usable_indicator_count'] for row in limited)
    chart_invalid = (daily_limited and chart.get('state') == 'DENIED_TARGET_ROW_INTEGRITY'
                     and integrity.get('valid') is False)
    lines, handled = [], set()
    if chart_invalid:
        high_close = any(issue.get('timeframe') == 'daily'
                         and issue.get('bar_date') == chart.get('target_session')
                         and issue.get('violation') == 'HIGH_LT_CLOSE'
                         for issue in integrity.get('issues', ()))
        reason = ('당일 조정 일봉에서 종가가 고가보다 높게 기록돼' if high_close
                  else '당일 조정 일봉의 원본 가격 검증을 통과하지 못해')
        lines.append('자료 제한 · ' + reason + ' 현재 일봉을 진입 판단에 사용하지 않습니다.')
        handled.add('daily')
        weekly = periods.get('weekly') or {}
        if (not weekly.get('usable_indicator_count') and weekly.get('completed_row_count') == 0
                and 'COMPLETED_NATIVE_ROWS_UNAVAILABLE' in weekly.get('reasons', ())):
            prefix = ('주봉 원본 이력은 있지만' if type(weekly.get('calculation_row_count')) is int
                      and weekly['calculation_row_count'] > 0 else '주봉은')
            lines.append('자료 제한 · ' + prefix + ' 현재 적격 완료봉이 없어 같은 기간의 진입 판단에 쓰지 않습니다.')
            handled.add('weekly')
        if price.get('state') == 'AVAILABLE' and price.get('field_eligibility', {}).get('current_price') is True:
            compatibility = (price.get('numeric_owner') or {}).get('technical_compatibility') or {}
            if (compatibility.get('status') == 'UNPROVEN'
                    and compatibility.get('technical_target_injection_allowed') is False):
                lines.append('가격 범위 · 정규장 종가는 별도로 확보했으나 조정 차트와의 연결은 미확정입니다.')
            else:
                lines.append('가격 범위 · 정규장 종가는 별도로 확보했습니다. 현재 차트 사용 제한은 유지합니다.')
        elif (price.get('state') == 'DENIED_TARGET_ROW_INTEGRITY'
              and price.get('reason_code') == 'completed_close_own_ohlc_integrity_failed'):
            lines.append('가격 범위 · 별도 정규장 종가도 원본 가격 범위 검증을 통과하지 못해 표시를 보류합니다.')
    for row in limited:
        if row['timeframe'] in handled:
            continue
        label = _LABELS[row['timeframe']]
        if row['status'] == 'AVAILABLE' and row['usable_indicator_count']:
            text = f"사용 범위 · {label} 적격 지표 {row['usable_indicator_count']}/{row['indicator_count']}개"
            reason = _partial_indicator_reasons(row)
            lines.append(text + (f' · {reason}' if reason else '') + '.')
        else:
            lines.append('자료 제한 · ' + label + ': ' + _period_reason(row) + '.')
    # Recorded collection boundaries remain visible once per actual reason.
    collection = {}
    for row in limited:
        if {'PROVIDER_END', 'PAGE_BUDGET_REACHED'}.intersection(row.get('reasons', ())):
            collection.setdefault(_collection_limit_line(row), []).append(_LABELS[row['timeframe']])
    lines.extend('·'.join(labels) + ' ' + reason for reason, labels in collection.items())
    available = [row for row in technical.get('periods', ())
                 if row['status'] == 'AVAILABLE' and row['usable_indicator_count']]
    if available:
        labels = '·'.join(_LABELS[row['timeframe']] for row in available)
        lines.append('참고 범위 · ' + labels + '의 제공된 적격 지표만 각 시간축에서 참고합니다.')
    if technical.get('price_structure_available'):
        lines.append('참고 범위 · 별도 수락된 가격 구조는 그 근거 범위에서 유지합니다.')
    elif chart_invalid and {'daily', 'weekly'} <= handled:
        lines.append('판단 범위 · 현재 일·주봉을 통한 진입 구간·RR 확정은 보류합니다.')
    return lines


_INDICATOR_LIMIT_LABELS = {
    'WARMUP_NOT_PROVEN': '계산에 필요한 선행 이력 확인 안 됨',
    'INVALID_PROVIDER_VALUE': '공급자 지표 값 검증 실패',
    'UNAVAILABLE_FOR_MONITORING': '현재 모니터링 근거로 사용 제한',
    'UNAVAILABLE_PROVIDER_NULL_OR_MISSING': '입력 지표 값 미제공·누락, 세부 원인 미확인',
}
_PERIOD_LIMIT_LABELS = {
    'NATIVE_SCOPE_NOT_MONITORING': '현재 모니터링용으로 적격화되지 않은 자료',
    'FINALITY_OR_PERIOD_LABEL_UNPROVEN': '봉 완료 또는 기간 표기 확인 안 됨',
    'COMPLETED_NATIVE_ROWS_UNAVAILABLE': '적격 완료봉 미확보',
    'NATIVE_COMPLETED_ROW_INDICATORS_UNAVAILABLE': '선택 완료봉의 지표 미확보',
    'NATIVE_INDICATOR_ARTIFACT_UNAVAILABLE': '원본 지표 자료 미확보',
    'NATIVE_INDICATORS_UNAVAILABLE': '원본 지표 자료 사용 불가',
    'NO_ELIGIBLE_NATIVE_INDICATOR_EVIDENCE': '현재 판단에 사용할 적격 지표 근거 없음',
}

# Metadata from the pinned Analyst formula contract, never a calculation or a
# second admission rule. MA/BB/Envelope require a full rolling window; RSI14
# requires fourteen differences, and returns require their lag plus one row.
# EMA/MACD, volume windows and drawdown deliberately have no full-window rule:
# the pinned producer seeds EMA and uses min_periods=1 for the latter windows.
# See tests/fixtures/ohlcv-native-f19c54b.technical.py.txt.
_REQUIRED_INPUT_ROWS = {
    **{f'MA{window}': window for window in (33, 111, 144, 222, 288)},
    **{f'BB_{window}_{multiplier}_{side}': window
       for window, multiplier in ((36, '1.541'), (50, '2.25'), (60, '1.541'),
                                  (144, '1.541'), (288, '1.541'), (300, '3.33'))
       for side in ('LOWER', 'MID', 'UPPER')},
    'ENV_200_20_LOWER': 200, 'ENV_200_20_UPPER': 200,
    'RSI14': 15, 'RETURN_20D': 21, 'RETURN_60D': 61,
}


def _required_history_reason(row, field, code):
    """Explain a proven shortage without inferring why collection ended.

    Calculation input count is an upper bound on the rows available at the
    selected completed bar. A smaller display/completed-view count alone does
    not prove a shortage. Available finite Native values retain their original
    eligibility, including producer-seeded indicators on short histories.
    """
    count = row.get('calculation_row_count')
    completed = row.get('completed_row_count')
    required = _REQUIRED_INPUT_ROWS.get(field)
    if (row.get('status') == 'AVAILABLE'
            and code == 'UNAVAILABLE_PROVIDER_NULL_OR_MISSING'
            and type(count) is int and count > 0
            and type(completed) is int and 0 < completed <= count
            and required is not None and count < required):
        return f'선행 이력 부족(계산 입력 {count}개 / 필요 {required}개)'
    return None


def _collection_limit_line(row):
    """Describe recorded collection boundaries without inferring them from counts."""
    reasons = set(row.get('reasons', ()))
    provider_end = 'PROVIDER_END' in reasons
    page_budget = 'PAGE_BUDGET_REACHED' in reasons
    if provider_end and page_budget:
        return ('수집 종료 사유 · 공급자 반환 종료와 조회 페이지 상한 도달이 함께 기록돼 '
                '하나의 종료 원인으로 확정하지 않습니다.')
    if provider_end:
        return ('수집 종료 사유 · 공급자 반환 종료가 기록됐습니다. '
                '상장 이후 이력을 모두 확보했다는 뜻은 아닙니다.')
    if page_budget:
        return ('수집 종료 사유 · 조회 페이지 상한 도달이 기록됐습니다. '
                '공급자에 추가 이력이 없는지는 확인되지 않았습니다.')
    return '수집 종료 사유 · 현재 입력만으로 확인할 수 없습니다.'


def _presentation_lines_v3(value, *, explain_required_history=False):
    """Explain only bound field/period reasons; no indicator recalculation or admission."""
    limited = limitation_periods(value)
    if not limited:
        return []
    lines = []
    unavailable = [row for row in limited if row['status'] != 'INVALID'
                   and (row['status'] != 'AVAILABLE' or not row['usable_indicator_count'])]
    if unavailable:
        labels = '·'.join(_LABELS[row['timeframe']] for row in unavailable)
        lines.append(f'자료 제한 · {labels}의 적격 기술지표를 확보하지 못했습니다.')
    for row in limited:
        label = _LABELS[row['timeframe']]
        count = (f" · 완료봉 {row['completed_row_count']}개"
                 if row.get('completed_row_count') is not None else '')
        if row['status'] == 'INVALID':
            reason = ('원본 가격 자료의 오류로 사용하지 않습니다.'
                      if 'NATIVE_INDICATOR_SOURCE_ROWS_INVALID' in row.get('reasons', ())
                      else '원본 검증을 통과하지 못해 사용하지 않습니다.')
            lines.append(f'자료 제한 · {label} 지표는 {reason}' + count)
        else:
            lines.append(f"자료 제한 · {label} 적격 지표 "
                         f"{row['usable_indicator_count']}/{row['indicator_count']}개" + count)
            period_reasons = [_PERIOD_LIMIT_LABELS[code] for code in dict.fromkeys(row.get('reasons', ()))
                              if code in _PERIOD_LIMIT_LABELS]
            if period_reasons:
                lines.append('기간 제한 사유 · ' + ' · '.join(period_reasons))
            groups = {}
            for field, code in sorted(row.get('unavailable_indicators', {}).items()):
                reason = (_required_history_reason(row, field, code)
                          if explain_required_history else None)
                reason = reason or _INDICATOR_LIMIT_LABELS.get(code, '사용 제한의 세부 원인 미확인')
                groups.setdefault(reason, []).append(field)
            for reason, names in groups.items():
                lines.append(f"지표 제한 사유 · {reason}: {', '.join(names)}")
            if not groups and row['status'] != 'AVAILABLE':
                lines.append('지표 제한 사유 · 해당 기간의 적격 기술지표를 확보하지 못했습니다.')
        lines.append(_collection_limit_line(row))
    technical = value.get('technical') or {}
    available = [row for row in technical.get('periods', ())
                 if row['status'] == 'AVAILABLE' and row['usable_indicator_count']]
    remaining = ['·'.join(_LABELS[row['timeframe']] for row in available) + '의 제공된 적격 지표'] if available else []
    if technical.get('price_structure_available'):
        remaining.append('별도 수락된 가격 구조')
    if remaining:
        lines.append('사용 범위 · ' + '와 '.join(remaining) + '는 각 근거 범위에서 참고합니다.')
    return lines


PROMPT = '''The source_quality_context describes source availability independently of execution
completion and investment opinion. Invalid or unavailable native periods supply
no indicator evidence. Do not infer daily or weekly momentum from monthly data.
Independently supplied qualified price-structure evidence retains its own scope.
The renderer will disclose these source limits; explain only the actual material
interpretive gap in your qualitative reason. A successful run does not prove
complete news, indicator, or valuation coverage.'''
