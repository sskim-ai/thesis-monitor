from copy import deepcopy

import pytest

from app.services.dart_batch2_context import display_table, paired_groups
from app.services.technical_review_display import _observations, _selected
from app.services.technical_paths import routes
from tests.test_dart_batch2_context import segment
from tests.test_dated_technical_review import case


def sample():
    frames, levels, candidate = case()
    for p, hi, kind in [(116, 117, 'resistance'), (120, 120, 'past_high'), (145, 145, 'extension')]:
        levels.append(dict(low=p, high=hi, kind=kind, frame='daily', ratio=1.618))
    sc = dict(candidate['scenario'], candidate_id='s', as_of='2026-01-15')
    return dict(frames=frames, levels=levels, paths={'s':routes(candidate, frames, levels)}, as_of=sc['as_of']), sc


def test_distinct_goals_stay_route_bound_and_do_not_rank_by_payoff():
    review, sc = sample()
    old = deepcopy((review, sc))
    lines = _selected(review, sc, str, comparative=True)
    cases = [s for s in lines if '조건부 중기' in s]
    assert len(cases) == 2
    assert '115' in cases[0] and '107' in cases[0] and '120' not in cases[0]
    assert '115' in cases[1] and '120' in cases[1] and '116' not in cases[1]
    assert '145' not in str(lines) and '재회복 후 다시 평가' in str(lines)
    assert '공식 손익비 미산출' in cases[0]
    assert (review, sc) == old
    assert len([s for s in _selected(review, sc, str) if '조건부 중기' in s]) == 1


def test_damaged_wave_no_carry_and_unknown_stop():
    review, sc = sample()
    review['frames']['daily']['lows']['latest'].update(low=101, close_lost=sc['as_of'])
    result = ' '.join(_selected(review, sc, str, comparative=True))
    assert '별개로 재평가' in result and '무효화선 가정' not in result
    review['paths']['s']['current'].pop('alternatives')
    assert '조건부 중기' not in ' '.join(_selected(review, sc, str, comparative=True))


@pytest.mark.parametrize('mid,width,phrase', [(-2, 1, '상단이 하락'),(-1,2,'폭 확대에서'),
        (1,-2,'상단은 하락'),(2,-1,'상단은 상승'),(1,-1,'보합'),(1,2,'함께 상단')])
def test_band_and_provisional_wave_do_not_imply_reversal(mid, width, phrase):
    daily = dict(bands=dict(bb36=dict(mid_delta=mid, half_width_delta=width, upper_delta=mid+width),
                            clusters=[]), env=dict(wave=dict(low=88, low_day='2026-01-12')))
    lines = _observations(daily, str, comparative=True)
    assert phrase in lines[0] and '잠정 저점 88' in lines[1] and '초기 반전 미확인' in lines[1]
    assert '잠정 저점' not in str(_observations(daily, str))


def test_period_bound_gap_warning_legacy_text_kept():
    [row] = paired_groups(segment('P')+segment('C',gap=10))
    table = row['comparison_table']
    original = display_table(table)
    text = display_table(table, period_detail=True)
    assert '당기 부문·조정 합계 불일치' in text and '전기·당기 부문' not in text
    assert '공시 합계−표시' in text and '완전한 이익 기여 분해' in original
