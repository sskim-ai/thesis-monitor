"""Price, completed-row and Native availability stay independent in F01."""
from copy import deepcopy

import pytest

from app.services.price_coverage_display import chart_reference_projection, coverage_lines


def source():
    return {
        'market': 'kr', 'ticker': 'TEST',
        'completed_session_current_price': {
            'contract': 'completed-session-current-price-v1', 'market': 'kr', 'ticker': 'TEST',
            'availability': 'AVAILABLE', 'source_role': 'adjusted_daily',
            'adjustment_basis': 'adjusted_close', 'current_price': 100,
            'target_session': '2026-12-11', 'price_as_of': '2026-12-11',
            'denial_reasons': [], 'projection_sha256': 'retained-price-owner',
            'source_receipt_sha256': 'retained-source-receipt',
            'target_integrity': {'contract': 'ohlcv-provider-integrity-v1',
                                 'valid': True, 'bar_count': 1},
        },
        'packet': {'stocks': [{
            'ticker': 'TEST',
            'technical_context': {
                'contract': 'packet-owned-native-technical-context-v2',
                'market': 'kr', 'ticker': 'TEST', 'status': 'PARTIAL_SAFE',
                'quality': {timeframe: {
                    'status': 'PARTIAL_SAFE', 'usable_for_current_reasoning': True,
                    'feature_count': count, 'safe_feature_count': count,
                    'invalid_feature_count': 0, 'source_integrity_state': 'VALID',
                    'bar_finality_state': 'FINAL',
                } for timeframe, count in [('D', 38), ('W', 38), ('M', 28)]},
            },
        }]},
    }


def displayed(original, *, present_price=True, include_kr=True):
    return {
        'preopen': ({'close': 100, 'close_ref': 'retained-close', 'close_session': '2026-12-11',
                     'price_basis': 'adjusted_close'} if present_price else
                    {'close_reason': 'COMPLETED_CLOSE_UNAVAILABLE'}),
        'chart_reference': chart_reference_projection(original, include_kr=include_kr),
    }


def test_kr_projection_is_opt_in_and_does_not_change_retained_source():
    original = source()
    before = deepcopy(original)
    assert chart_reference_projection(original) is None
    projection = chart_reference_projection(original, include_kr=True)
    assert projection['completed_row']['projection_sha256'] == 'retained-price-owner'
    assert projection['native']['quality']['M']['safe_feature_count'] == 28
    projection['native']['quality']['M']['safe_feature_count'] = 38
    assert original == before


def test_confirmed_kr_target_row_does_not_claim_all_native_fields_or_entry_permission():
    text = '\n'.join(coverage_lines([displayed(source())]))
    assert '표시용 완료종가 1/1' in text
    assert '차트 기준 원본 확인 1/1 · 차트 원본 사용 제한 0/1' in text
    assert '일봉 사용 가능 1/1 · 주봉 사용 가능 1/1 · 월봉 사용 가능 1/1' in text
    assert '원본 부분 사용 상태 1/1' in text
    assert '전체 지표 완비·진입 적격성과 별도' in text


def test_positive_display_price_without_row_inspection_stays_unknown():
    original = source()
    original['completed_session_current_price'].pop('target_integrity')
    text = '\n'.join(coverage_lines([displayed(original)]))
    assert '표시용 완료종가 1/1' in text
    assert '차트 기준 원본 확인 0/1' in text
    assert '차트 기준 상태 미확인 1/1' in text


@pytest.mark.parametrize('change', ['wrong_session', 'wrong_basis', 'wrong_owner'])
def test_mismatched_completed_row_scope_never_becomes_chart_confirmation(change):
    original = source()
    owner = original['completed_session_current_price']
    if change == 'wrong_session':
        owner['price_as_of'] = '2026-12-10'
    elif change == 'wrong_basis':
        owner['adjustment_basis'] = 'unadjusted_close'
    else:
        owner['ticker'] = 'OTHER'
    text = '\n'.join(coverage_lines([displayed(original)]))
    assert '차트 기준 원본 확인 0/1' in text
    assert '차트 기준 상태 미확인 1/1' in text


def test_native_restriction_and_absence_do_not_change_confirmed_completed_row():
    original = source()
    quality = original['packet']['stocks'][0]['technical_context']['quality']
    quality['D']['usable_for_current_reasoning'] = False
    quality['D']['status'] = 'UNAVAILABLE'
    quality.pop('W')
    text = '\n'.join(coverage_lines([displayed(original)]))
    assert '차트 기준 원본 확인 1/1' in text
    assert '일봉 사용 가능 0/1(사용 제한 1)' in text
    assert '주봉 사용 가능 0/1(상태 미확인 1)' in text
    assert '월봉 사용 가능 1/1' in text


@pytest.mark.parametrize('reason,valid,bars,expected', [
    ('TARGET_ROW_MISSING', True, 0, '기준봉 미확보 1/1'),
    ('TARGET_ROW_INTEGRITY_FAILED', False, 1, '차트 원본 사용 제한 1/1'),
    ('FUTURE_UNKNOWN_REASON', True, 1, '차트 기준 상태 미확인 1/1'),
])
def test_existing_unavailable_owner_reason_is_not_collapsed_into_price_or_native_state(
        reason, valid, bars, expected):
    original = source()
    owner = original['completed_session_current_price']
    owner.update(availability='UNAVAILABLE', current_price=None, price_as_of=None,
                 denial_reasons=[reason])
    owner['target_integrity'].update(valid=valid, bar_count=bars)
    text = '\n'.join(coverage_lines([displayed(original, present_price=False)]))
    assert '표시가격 미확보 1/1' in text
    assert expected in text
    assert '일봉 사용 가능 1/1' in text


def test_us_owner_keeps_identical_projection_and_text_with_kr_opt_in():
    original = source()
    original['market'] = 'us'
    original['packet']['stocks'][0]['technical_chart_state'] = {
        'contract': 'chart-target-availability-v1',
        'state': 'DENIED_TARGET_ROW_INTEGRITY', 'target_session': '2026-12-11',
        'reason': 'retained-denial', 'receipt_sha256': 'retained-us-receipt',
    }
    before = deepcopy(original)
    old = displayed(original, include_kr=False)
    new = displayed(original, include_kr=True)
    assert new == old
    assert coverage_lines([new]) == coverage_lines([old])
    assert '한국 Native' not in '\n'.join(coverage_lines([new]))
    assert original == before
