"""Method-level coverage and accepted rationale; no investment decision changes."""
from copy import deepcopy

import pytest

from app.services.regular_summary_compact import _coverage_lines
from app.services.regular_summary_presentation import REGULAR_ACTION_SUMMARY_V5
from tests.test_regular_summary_v4 import checked, cohort


@pytest.mark.parametrize('market', ['kr', 'us'])
def test_unavailable_independent_inputs_do_not_hide_accepted_historical_method_reasons(market):
    details, market_message, args = cohort(market=market, count=1, version=REGULAR_ACTION_SUMMARY_V5)
    reason = '이익 회복은 확인했으나 재투자 현금 부담이 남는다. 지속성이 확정되지 않아 가격 범위를 채택하지 않는다.'
    row = details[0]['summary_row']
    row['price_review'] = dict(candidate=None, arithmetic_count=4, selectable_count=4,
        methods=dict(PER=dict(suitability='PRIMARY', reason=reason, evidence_refs=['per-original']),
                     PBR=dict(suitability='INSUFFICIENT', reason='자본 회수 근거가 없어 보조 가격법을 채택하지 않는다.',
                              evidence_refs=['book-original'])))
    row['economic_method']['method_review_audit'][1].update(
        rationale='공시 BPS는 있으나 지속 가능한 자본수익률 가정의 근거가 없다.', evidence_refs=['filing'])
    original = deepcopy(row)
    text = checked(details, market_message, args)['text']
    assert 'FY1 이익법: 적격 FY1 EPS 미확보' in text
    assert 'PER 가격법 · 주 방법 · ' + reason in text
    assert 'PBR 가격법 · 판단 유보 · 자본 회수 근거가 없어 보조 가격법을 채택하지 않는다.' in text
    assert '장부가법 미제안 근거 · 공시 BPS는 있으나 지속 가능한 자본수익률 가정의 근거가 없다.' in text
    assert row == original
    assert '경제적 매력 있음 1종목' in text
    assert '신규 검토 0 · 조건부 0 · 대기 1' in text


def test_unbound_or_unavailable_method_text_is_not_promoted_into_a_reason():
    details, market, args = cohort(count=1, version=REGULAR_ACTION_SUMMARY_V5)
    details[0]['summary_row']['price_review'] = dict(candidate=None, methods={
        'PER': dict(suitability='PRIMARY', reason='근거 없는 의견', evidence_refs=[]),
        'PBR': dict(suitability='UNKNOWN', reason='알 수 없는 판단', evidence_refs=['ref'])})
    text = checked(details, market, args)['text']
    assert '근거 없는 의견' not in text and '알 수 없는 판단' not in text
    assert 'PER 가격법' not in text and 'PBR 가격법' not in text


def test_processing_and_available_price_coverage_are_separate_and_unknown_is_not_denial():
    rows = [dict(preopen=dict(close=10, close_ref='close-ref', close_session='2026-12-09')),
            dict(preopen=dict(close=None, close_reason='COMPLETED_CLOSE_UNAVAILABLE')),
            dict(price='$10.00')]
    assert _coverage_lines(rows) == ['완료가격 확인 1/3 · 가격 사용 제한 1/3 · 가격 범위 미확인 1/3',
                                    '기술지표 범위 미확인 3/3 · 처리 완료와 자료 범위는 별도']
    rows[0]['preopen']['close'] = float('inf')
    assert _coverage_lines(rows)[0] == '완료가격 확인 0/3 · 가격 사용 제한 1/3 · 가격 범위 미확인 2/3'


def test_zero_native_fields_count_as_a_limit_even_if_period_is_available():
    row = dict(source_quality=dict(technical=dict(periods=[
        dict(status='AVAILABLE', indicator_count=0, usable_indicator_count=0)])))
    assert _coverage_lines([row])[1] == '기술지표 일부 또는 전체 제한 1/1 · 처리 완료와 자료 범위는 별도'


def test_legacy_v4_keeps_its_original_method_display():
    details, market, args = cohort(count=1)
    details[0]['summary_row']['price_review'] = dict(candidate=None, methods={
        'PER': dict(suitability='PRIMARY', reason='수락한 역사 방법 사유.', evidence_refs=['ref'])})
    text = checked(details, market, args)['text']
    assert 'FY1 이익법: 주당 기준값 미확보' in text
    assert 'PER 가격법' not in text and '완료가격 확인' not in text
