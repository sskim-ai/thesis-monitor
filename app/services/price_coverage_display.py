"""Purpose-specific display of existing price and chart-owner observations.

No source admission, price selection, integrity inspection or ENTRY authority is
performed here. A missing older owner observation remains unknown.
"""

from copy import deepcopy
from math import isfinite


def chart_reference_projection(source):
    stocks = (source.get('packet') or {}).get('stocks') or []
    if len(stocks) != 1:
        return None
    owner = stocks[0].get('technical_chart_state') or {}
    if owner.get('contract') != 'chart-target-availability-v1':
        return None
    return deepcopy({key: owner[key] for key in (
        'contract', 'state', 'target_session', 'reason', 'receipt_sha256',
    ) if key in owner})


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
    states = [o.get('state') if o.get('contract') == 'chart-target-availability-v1'
              else None for o in owners]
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
    return lines
