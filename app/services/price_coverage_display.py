"""Purpose-specific display of existing price and chart-owner observations.

No source admission, price selection, integrity inspection or ENTRY authority is
performed here. A missing older owner observation remains unknown.
"""

from copy import deepcopy
from math import isfinite


KR_DISPLAY_CONTRACT = 'kr-completed-chart-reference-display-v1'
_NATIVE_QUALITY_FIELDS = (
    'status', 'usable_for_current_reasoning', 'source_integrity_state',
    'bar_finality_state', 'expected_completed_bar', 'last_completed_bar',
    'feature_count', 'safe_feature_count', 'invalid_feature_count',
    'dependency_blocked_count',
)


_PRICE_ISSUES = {
    'HIGH_LT_CLOSE': '종가가 고가보다 높음', 'LOW_GT_CLOSE': '종가가 저가보다 낮음',
    'HIGH_LT_OPEN': '시가가 고가보다 높음', 'LOW_GT_OPEN': '시가가 저가보다 낮음',
    'LOW_GT_HIGH': '저가가 고가보다 높음', 'NONPOSITIVE_PRICE': '0 이하 가격',
    'NONFINITE_VALUE': '유효하지 않은 수치', 'MISSING_OHLC_FIELD': '가격 필드 누락',
}


def denied_bar_note(prices):
    owner = prices.get('chart_reference') or {}
    if (prices.get('current') is not None or prices.get('rr') is not None
            or _chart_reference_state(owner) != 'DENIED_TARGET_ROW_INTEGRITY'):
        return None
    codes = owner.get('integrity_violations')
    reason = next((_PRICE_ISSUES[c] for c in codes if isinstance(c, str) and c in _PRICE_ISSUES),
                  None) if isinstance(codes, list) else None
    return '완료 일봉 검증 실패' + (' (' + reason + ')' if reason else '') + ' · 현재가격·RR 미산출'


def chart_reference_projection(source, *, include_kr=False):
    stocks = (source.get('packet') or {}).get('stocks') or []
    if len(stocks) != 1:
        return None
    owner = stocks[0].get('technical_chart_state') or {}
    if owner.get('contract') == 'chart-target-availability-v1':
        reference = {key: owner[key] for key in (
            'contract', 'state', 'target_session', 'reason', 'receipt_sha256',
        ) if key in owner}
        integrity = owner.get('integrity')
        if (owner.get('state') == 'DENIED_TARGET_ROW_INTEGRITY' and owner.get('target_session')
                and source.get('ticker') and source['ticker'] == stocks[0].get('ticker')
                and isinstance(integrity, dict) and integrity.get('contract') == 'ohlcv-provider-integrity-v1'
                and integrity.get('valid') is False and integrity.get('bar_count') == 1
                and isinstance(integrity.get('issues'), list)):
            # Pass through only the existing inspection codes. Never copy the invalid prices.
            codes = sorted({issue['violation'] for issue in integrity['issues']
                if isinstance(issue, dict) and issue.get('bar_date') == owner['target_session']
                and issue.get('timeframe') == 'daily' and isinstance(issue.get('violation'), str)
                and issue['violation'] in _PRICE_ISSUES})
            if codes:
                reference['integrity_violations'] = codes
        return deepcopy(reference)
    if not include_kr or source.get('market') != 'kr':
        return None
    price_owner = source.get('completed_session_current_price') or {}
    if (price_owner.get('contract') != 'completed-session-current-price-v1'
            or price_owner.get('market') != 'kr'
            or price_owner.get('ticker') != source.get('ticker')
            or stocks[0].get('ticker') != source.get('ticker')):
        return None
    # Copy the existing completed-row inspection, not the positive price. Native
    # usability is a separate, already-owned observation and cannot approve ENTRY.
    projection = dict(contract=KR_DISPLAY_CONTRACT, completed_row={
        key: price_owner[key] for key in (
            'contract', 'availability', 'source_role', 'adjustment_basis',
            'target_session', 'price_as_of', 'denial_reasons', 'projection_sha256',
            'source_receipt_sha256',
        ) if key in price_owner})
    integrity = price_owner.get('target_integrity') or {}
    projection['completed_row']['target_integrity'] = {
        key: integrity[key] for key in ('contract', 'valid', 'bar_count') if key in integrity}
    native = stocks[0].get('technical_context') or {}
    if (native.get('contract') == 'packet-owned-native-technical-context-v2'
            and native.get('market') == 'kr' and native.get('ticker') == source.get('ticker')):
        projection['native'] = dict(contract=native['contract'],
            status=native.get('status'), quality={
                timeframe: {key: quality[key] for key in _NATIVE_QUALITY_FIELDS if key in quality}
                for timeframe, quality in (native.get('quality') or {}).items()
                if timeframe in ('D', 'W', 'M') and isinstance(quality, dict)})
    return deepcopy(projection)


def _chart_reference_state(owner):
    if owner.get('contract') == 'chart-target-availability-v1':
        return owner.get('state')
    if owner.get('contract') != KR_DISPLAY_CONTRACT:
        return None
    completed = owner.get('completed_row') or {}
    integrity = completed.get('target_integrity') or {}
    if (completed.get('contract') != 'completed-session-current-price-v1'
            or completed.get('source_role') != 'adjusted_daily'
            or completed.get('adjustment_basis') != 'adjusted_close'
            or not completed.get('target_session')
            or integrity.get('contract') != 'ohlcv-provider-integrity-v1'):
        return None
    if (completed.get('availability') == 'AVAILABLE'
            and completed.get('price_as_of') == completed['target_session']
            and not completed.get('denial_reasons')
            and integrity.get('valid') is True and integrity.get('bar_count') == 1):
        return 'TARGET_ROW_INTEGRITY_PASS_AUTHORITY_SEPARATE'
    if completed.get('availability') != 'UNAVAILABLE':
        return None
    if 'TARGET_ROW_MISSING' in (completed.get('denial_reasons') or ()):
        return 'TARGET_ROW_UNAVAILABLE'
    if integrity.get('valid') is False and integrity.get('bar_count', 0) > 0:
        return 'DENIED_TARGET_ROW_INTEGRITY'
    return None


def _kr_native_lines(owners):
    scoped = [owner for owner in owners if owner.get('contract') == KR_DISPLAY_CONTRACT]
    if not scoped:
        return []
    count = len(scoped)
    native = [owner.get('native') or {} for owner in scoped]
    parts = []
    for timeframe, label in (('D', '일봉'), ('W', '주봉'), ('M', '월봉')):
        quality = [(item.get('quality') or {}).get(timeframe) or {} for item in native]
        usable = sum(item.get('usable_for_current_reasoning') is True for item in quality)
        restricted = sum(item.get('usable_for_current_reasoning') is False for item in quality)
        unknown = count - usable - restricted
        part = f'{label} 사용 가능 {usable}/{count}'
        if restricted:
            part += f'(사용 제한 {restricted})'
        if unknown:
            part += f'(상태 미확인 {unknown})'
        parts.append(part)
    partial = sum(item.get('status') == 'PARTIAL_SAFE' for item in native)
    if partial:
        parts.append(f'원본 부분 사용 상태 {partial}/{count}')
    return ['한국 Native 지표 · ' + ' · '.join(parts)
            + ' · 시간축별 허용 범위이며 전체 지표 완비·진입 적격성과 별도']


def completed_price_present(price):
    value = price.get('close')
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and isfinite(value) and value > 0 and bool(price.get('close_ref'))
            and bool(price.get('close_session')))


def coverage_lines(rows):
    if not rows:
        return []
    count = len(rows)
    prices = [row.get('preopen') or {} for row in rows]
    confirmed = [p for p in prices if completed_price_present(p)]
    denied = sum(not completed_price_present(p)
                 and p.get('close_reason') == 'COMPLETED_CLOSE_UNAVAILABLE' for p in prices)
    lines = [f'표시용 완료종가 {len(confirmed)}/{count} · 표시가격 미확보 {denied}/{count}'
             + (f' · 가격 범위 미확인 {count-len(confirmed)-denied}/{count}'
                if len(confirmed)+denied < count else '')]
    labels = {'adjusted_close': '조정종가', 'regular_close': '정규장 종가',
              'unadjusted_close': '비조정종가'}
    parts = [f'{label} {sum(p.get("price_basis") == basis for p in confirmed)}'
             for basis, label in labels.items()
             if any(p.get('price_basis') == basis for p in confirmed)]
    unknown = sum(p.get('price_basis') not in labels for p in confirmed)
    if unknown:
        parts.append(f'종가 기준 미확인 {unknown}')
    if len(confirmed) < count:
        parts.append(f'표시종가 없음 {count-len(confirmed)}')
    lines.append('표시가격 구성 · ' + ' · '.join(parts))
    owners = [row.get('chart_reference') or {} for row in rows]
    states = [_chart_reference_state(owner) for owner in owners]
    usable = states.count('TARGET_ROW_INTEGRITY_PASS_AUTHORITY_SEPARATE')
    restricted = states.count('DENIED_TARGET_ROW_INTEGRITY')
    unavailable = states.count('TARGET_ROW_UNAVAILABLE')
    unknown = count-usable-restricted-unavailable
    parts = [f'차트 기준 원본 확인 {usable}/{count}', f'차트 원본 사용 제한 {restricted}/{count}']
    if unavailable:
        parts.append(f'기준봉 미확보 {unavailable}/{count}')
    if unknown:
        parts.append(f'차트 기준 상태 미확인 {unknown}/{count}')
    lines.append(' · '.join(parts) + ' · 표시종가와 진입 적격성은 별도')
    lines.extend(_kr_native_lines(owners))
    return lines
