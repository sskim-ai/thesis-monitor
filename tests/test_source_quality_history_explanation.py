"""Descriptive Native history limits; no indicator calculation or new gate."""
from copy import deepcopy

import pytest

from app.services import source_quality_presentation as quality


def context(*, completed=186, calculation=187):
    fields = ('MA222', 'MA288', 'BB_288_1.541_MID', 'BB_300_3.33_UPPER',
              'ENV_200_20_LOWER', 'RSI14', 'RETURN_20D', 'RETURN_60D',
              'MACD_OSC_320_640_9', 'VOLUME_MA20', 'DRAWDOWN_52W', 'UNKNOWN_FIELD')
    return dict(ticker='TEST', source_generation='history-explanation-fixture',
        technical_structure_context={'available': True},
        native_technical_context={'periods': {'monthly': {
            'status': 'AVAILABLE', 'as_of': '2026-11-30', 'source_hash': 'a' * 64,
            'completed_row_count': completed, 'calculation_row_count': calculation,
            'indicators': {'MA33': 120.0, **dict.fromkeys(fields)},
            'evidence_refs': {'MA33': 'native:ma33'},
            'indicator_quality': {'MA33': 'PROVIDER_NATIVE',
                **dict.fromkeys(fields, 'UNAVAILABLE_PROVIDER_NULL_OR_MISSING')},
            'reasons': [],
        }}})


def rendered(value):
    quality.attach(value)
    projection = quality.verify(value)
    quality.verify_projection(projection, ticker='TEST')
    return '\n'.join(quality.presentation_lines(projection))


@pytest.mark.parametrize('completed,calculation,required,field', [
    (186, 187, 200, 'ENV_200_20_LOWER'),
    (252, 253, 288, 'MA288'),
    (298, 299, 300, 'BB_300_3.33_UPPER'),
    (13, 14, 15, 'RSI14'),
    (19, 20, 21, 'RETURN_20D'),
    (59, 60, 61, 'RETURN_60D'),
])
def test_known_short_input_explains_missing_rolling_value_without_new_admission(
        completed, calculation, required, field):
    value = context(completed=completed, calculation=calculation)
    before = deepcopy(value)
    text = rendered(value)
    assert value['source_quality_context']['contract'] == quality.CONTRACT_V4
    assert {k: v for k, v in value.items() if k != 'source_quality_context'} == before
    line = next(line for line in text.splitlines() if field in line)
    assert f'선행 이력 부족(계산 입력 {calculation}개 / 필요 {required}개)' in line
    assert '수집 종료 사유 · 현재 입력만으로 확인할 수 없습니다.' in text
    assert '상장' not in text and '조회 페이지 상한' not in text
    # A finite producer value survives even when its nominal window is longer
    # than the returned history; presentation does not perform admission.
    assert '월봉의 제공된 적격 지표와 별도 수락된 가격 구조' in text
    assert value['native_technical_context']['periods']['monthly']['indicators']['MA33'] == 120.0


def test_display_window_or_seeded_indicator_names_do_not_prove_missing_history():
    value = context(completed=30, calculation=306)
    text = rendered(value)
    assert '선행 이력 부족' not in text
    assert '입력 지표 값 미제공·누락, 세부 원인 미확인' in text
    short = rendered(context(completed=5, calculation=6))
    for field in ('MACD_OSC_320_640_9', 'VOLUME_MA20', 'DRAWDOWN_52W', 'UNKNOWN_FIELD'):
        line = next(line for line in short.splitlines() if field in line)
        assert '세부 원인 미확인' in line
        assert '선행 이력 부족' not in line


@pytest.mark.parametrize('calculation', [None, 0, True, '187', 185])
def test_unproven_or_conflicting_input_count_keeps_cause_unknown(calculation):
    text = rendered(context(calculation=calculation))
    assert '선행 이력 부족' not in text


def test_invalid_source_and_nonmissing_quality_keep_their_recorded_reason():
    value = context()
    row = value['native_technical_context']['periods']['monthly']
    row['indicator_quality']['MA222'] = 'INVALID_PROVIDER_VALUE'
    row['indicator_quality']['MA288'] = 'UNAVAILABLE_FOR_MONITORING'
    text = rendered(value)
    assert '공급자 지표 값 검증 실패: MA222' in text
    assert '현재 모니터링 근거로 사용 제한: MA288' in text
    row.update(status='INVALID', evidence_refs={}, reasons=['NATIVE_INDICATOR_SOURCE_ROWS_INVALID'])
    invalid = rendered(value)
    assert '원본 가격 자료의 오류로 사용하지 않습니다.' in invalid
    assert '선행 이력 부족' not in invalid


def test_explicit_collection_boundary_stays_independent_of_warmup_explanation():
    value = context()
    value['native_technical_context']['periods']['monthly']['reasons'] = ['PAGE_BUDGET_REACHED']
    text = rendered(value)
    assert '선행 이력 부족(계산 입력 187개 / 필요 200개)' in text
    assert '조회 페이지 상한 도달이 기록됐습니다.' in text
    assert '공급자에 추가 이력이 없는지는 확인되지 않았습니다.' in text
    # The v3 archive continues to display its original, coarser explanation.
    old = quality.project(value, contract=quality.CONTRACT_V3)
    assert '선행 이력 부족' not in '\n'.join(quality.presentation_lines(old))
