"""Changed Summary boundaries: typed reasons, accepted risk and legacy readback."""
from copy import deepcopy

import pytest

from app.services.monitoring_summary import telegram_message_parts
from app.services.regular_summary_compact import _historical_method_lines, _independent_method_lines
from app.services.regular_summary_presentation import (
    REGULAR_ACTION_SUMMARY_V5, REGULAR_ACTION_SUMMARY_V6, _stock_context,
)
from tests.test_regular_summary_v4 import checked, cohort


def historical(*, denominator='QUALIFIED', history='INSUFFICIENT', comparable=True,
               current_reasons=None, past=None, model=None):
    today = dict(status=denominator, quote_comparable=comparable,
                 diagnostics_sha256='observed-diagnostic',
                 source_path='economic_price_diagnostics.official.PER')
    if current_reasons is not None:
        today['current_reasons'] = current_reasons
    return dict(price_review=dict(
        current_denominator_diagnostics={'PER': today},
        archive_method_status={'PER': dict(denominator=denominator,
            history=history, quote_comparable=comparable, candidates=0, method_review=None)},
        archive_history={'PER': dict(valid_weeks=3, target_weeks=261,
                                     exclusion_counts=past or {})},
        methods={'PER': model} if model else {}, arithmetic_count=0,
        selectable_count=0, selection_limits=[]))


def test_current_input_history_price_and_model_review_are_nonexclusive():
    row = historical(comparable=False, model=dict(suitability='INSUFFICIENT',
        reason='현재 이익은 확보했지만 순환기의 대표 배수 근거가 약하다. 현금 회복은 반대 근거다.',
        evidence_refs=['accepted-ref']), past={'MISSING_FILED_VERSION_ORIGINAL': 210})
    original = deepcopy(row)
    text = '\n'.join(_historical_method_lines(row))
    assert '현재 공시 EPS 가용' in text
    assert '현재 가격·주식 기준 비교 제한' in text
    assert '역사 유효 3/261주 · 역사 표본 부족' in text
    assert '과거 이력: 해당 버전 원문 미확보' in text
    assert '역사 PER 모델 검토 · 판단 유보' in text
    assert '근거 발췌: 현재 이익은 확보했지만 순환기의 대표 배수 근거가 약하다.' in text
    assert '방법 부적합' not in text
    assert row == original


def test_current_reason_is_not_guessed_from_different_past_exclusion():
    past = {'COMMON_EQUITY_CFS_ACCOUNT_NOT_RECONCILED': 18,
            'MISSING_FILED_VERSION_ORIGINAL': 210}
    row = historical(denominator='BASIS_UNRESOLVED', comparable=None, past=past,
        current_reasons=['DART_VERIFIED_PRIOR_ANNUAL_OR_SAME_FILING_OPERANDS_MISSING'])
    text = '\n'.join(_historical_method_lines(row))
    assert '현재 공시 EPS 기준 미확정' in text
    assert 'TTM 연결에 필요한 연간·동기 공시 피연산자 미확보' in text
    assert '과거 공시 분모 검증 미충족' in text
    assert '공통 기준의 연결 자본 계정 대조 미완료' not in text
    del row['price_review']['current_denominator_diagnostics']['PER']['current_reasons']
    text = '\n'.join(_historical_method_lines(row))
    assert '현재 공시 EPS 기준 미확정' in text
    assert 'TTM 연결' not in text and '방법 부적합' not in text


def test_current_qualified_price_restricted_is_not_denominator_denial():
    text = '\n'.join(_historical_method_lines(historical(history='QUALIFIED', comparable=False)))
    assert '현재 공시 EPS 가용' in text and '역사 표본 가용' in text
    assert '현재 가격·주식 기준 비교 제한' in text
    assert '현재 공시 EPS 기준 미확정' not in text
    assert '역사 표본 부족' not in text


def test_unknown_input_unreviewed_model_and_backend_exclusion_stay_distinct():
    row = dict(price_review=dict(methods={}, arithmetic_count=0, selection_limits=['ACTIVE_RISK']),
        economic_method=dict(method_review_audit=[
            dict(method_id='FY1_EPS_MULTIPLE', state='SOURCE_UNAVAILABLE'),
            dict(method_id='BOOK_VALUE_MULTIPLE', state='PROPOSAL_EXCLUDED',
                 reasons=['ASSUMPTION_EVIDENCE_MISSING'])]))
    text = '\n'.join(_historical_method_lines(row) + _independent_method_lines(row))
    assert '역사 PER · 입력 진단 미관측' in text
    assert '독립 FY1 이익법 · 적격 FY1 EPS 미확보' in text
    assert '독립 장부가법 · 제안 후 검증 미통과' in text
    assert '후단 제외 기록 · ASSUMPTION_EVIDENCE_MISSING' in text
    assert '역사 후보 선택 제한' not in text  # No candidate was ever produced.
    row['price_review']['arithmetic_count'] = 2
    assert '역사 후보 선택 제한 · 현재 중대 위험' in '\n'.join(_historical_method_lines(row))


def risk_context(reason, *, complete_risk):
    return _stock_context('S00', dict(business_assessment=dict(facets=[], risk_materiality=[
        dict(assessment='UNRESOLVED', reason='먼저 저장된 불확실한 위험.', evidence_refs=['first']),
        dict(assessment='CURRENT_MATERIAL', reason=reason, evidence_refs=['material']),
        dict(assessment='CURRENT_MATERIAL', reason=reason, evidence_refs=['same-text']),
    ])), dict(holder='REVIEW'), {}, 230, quality=True, complete_risk=complete_risk)


@pytest.mark.parametrize('size', [155, 156, 230])
def test_contract_bounded_risk_has_no_display_length_admission_gate(size):
    suffix = ' 현금은 완충이다. 지속 여부는 미확인이다.'
    reason = '위' * (size - len(suffix)) + suffix
    context = risk_context(reason, complete_risk=True)
    assert context['holder_risk']['text'] == reason
    assert [r['text'] for r in context['material_risks']] == [reason]
    if size > 155:
        assert risk_context(reason, complete_risk=False)['holder_risk'] is None


def test_risk_counterevidence_survives_final_transport_parts_and_utf16():
    details, market, args = cohort(count=14, version=REGULAR_ACTION_SUMMARY_V6)
    # 230 Python characters, 400+ UTF16 units: still within the accepted CORE
    # contract. Transport length is not the same as semantic acceptance length.
    suffix = ' 현금은 완충이다. 지속 여부는 미확인이다.'
    reason = '📉' * (230 - len(suffix)) + suffix
    for detail in details:
        row = detail['summary_row']
        row['holder'] = 'REVIEW'
        args['regular_context']['stocks'][row['ticker']].update(risk_context(reason, complete_risk=True))
    result = checked(details, market, args)
    parts = telegram_message_parts(result)
    assert len(parts) > 2  # No one/two-part quota may delete material evidence.
    assert all(len(p.encode('utf-16-le')) // 2 <= 4096 for p in parts)
    assert sum(p.count('보유 위험 근거 · ' + reason) for p in parts) == 14
    assert sum(p.count('지속 여부는 미확인이다.') for p in parts) == 14


def test_action_first_grouping_preserves_judgment_and_full_condition_without_new_recommendation():
    details, market, args = cohort(count=3, version=REGULAR_ACTION_SUMMARY_V6)
    details[0]['summary_row']['economic'] = 'AVOID'
    details[1]['summary_row']['economic'] = 'WAIT'
    details[2]['summary_row'].update(action='가격 조정 대기 · 확인된 구조 조건 · 반대 근거 확인', holder='HOLD')
    details[2]['summary_row']['entry_observations'] = dict(lines=['재회복 2026-12-10 관측 · 현재 저항 중첩'])
    result = checked(details, market, args)
    text = result['text']
    assert text.index('S02 · 기준가격') < text.index('S01 · 기준가격') < text.index('S00 · 기준가격')
    assert 'Overall HOLD · 경제 매력 있음 · 보유 HOLD' in text
    assert '신규 · 가격 조정 대기 · 확인된 구조 조건 · 반대 근거 확인' in text
    assert '재회복 2026-12-10 관측 · 현재 저항 중첩' in text
    assert '경제 가격 미산출 (공시 분모 기준 미확보)' not in text
    assert '사업 근거 발췌' in text
    assert text.index('경제 판단 ·') < text.index('가격 조건 ·')


def test_legacy_v5_does_not_gain_v6_facts_or_redefined_quote_policy():
    details, market, args = cohort(count=1, version=REGULAR_ACTION_SUMMARY_V5)
    details[0]['summary_row'].update(historical())
    details[0]['summary_row']['holder'] = 'REVIEW'
    reason = '가' * 155 + '.'
    args['regular_context']['stocks']['S00'].update(risk_context(reason, complete_risk=False))
    text = checked(details, market, args)['text']
    assert '역사 PER · 현재 공시 EPS' not in text
    assert reason not in text
    assert '보유 근거 · 수락한 위험 근거는 종목 상세 참조' in text
    assert '기업 HOLD' in text and 'Overall HOLD' not in text


def test_registered_metrics_keep_their_own_basis_and_fy1_is_not_duplicated():
    details, market, args = cohort(count=1, version=REGULAR_ACTION_SUMMARY_V6)
    row = details[0]['summary_row']
    bound = dict(evidence_ref='metric-ref', registry_sha256='registry', source_fact_sha256='source')
    row['valuation_metrics'] = [dict(bound, metric='PER', display='28.60배', period=None),
        dict(bound, metric='PBR', display='2.93배'),
        dict(bound, metric='CURRENT_FY1_FPER', display='4.39배', period='2026.12E',
             estimate_date='2026-11-18', price_date='2026-12-10'),
        dict(metric='PER', display='999.00배')]
    row['fper_basis'] = 'fPER(FY1) 4.39배 · 별도 비조정 종가 ÷ FY1 EPS (2026.12E, 2026-11-18 추정)'
    text = checked(details, market, args)['text']
    assert '제공 지표 · PER 28.60배 · PBR 2.93배 · PER 이익기간 미제공' in text
    assert text.count('4.39배') == 1 and '999.00배' not in text
    assert '2026.12E, 2026-11-18 추정' in text


def test_current_share_allocation_ttm_and_source_scope_causes_remain_separate():
    row = historical(denominator='BASIS_UNRESOLVED', current_reasons=[
        'MULTIPLE_SHARE_CLASSES_REQUIRE_ALLOCATED_COMMON_EQUITY',
        'FOUR_REPORTED_STANDALONE_QUARTERS_INCOMPLETE', 'SOURCE_USE_RESTRICTED'])
    text = '\n'.join(_historical_method_lines(row))
    assert '복수 주식 종류의 보통주 귀속 자본 배분 미확정' in text
    assert 'TTM을 구성할 개별 분기 EPS 네 개 미확보' in text
    assert '현재 분모 근거의 사용 범위 제한' in text
    assert '과거 공시 분모 검증 미충족' not in text


def test_method_excerpt_keeps_limitation_and_complete_conclusion_without_repairing_tail():
    reason = ('입력 이익과 현금은 개선됐다. 다만 이익의 대표성과 반복성을 확인하기 어렵다. '
              '회계 원문에 관한 별도 설명이다. 연결된 가정 근거가 부족해 제안을 보류한다. '
              '추가 조건을 설명할 근거가 약해')
    row = dict(economic_method=dict(method_review_audit=[dict(method_id='FY1_EPS_MULTIPLE',
        state='INSUFFICIENT_EVIDENCE', rationale=reason, evidence_refs=['accepted'])]))
    original = deepcopy(row)
    text = '\n'.join(_independent_method_lines(row))
    assert '입력 이익과 현금은 개선됐다. 다만 이익의 대표성과 반복성을 확인하기 어렵다.' in text
    assert '연결된 가정 근거가 부족해 제안을 보류한다.' in text
    assert '회계 원문에 관한 별도 설명이다.' not in text
    assert '추가 조건을 설명할 근거가 약해' not in text
    assert '근거 발췌:' in text and row == original


def test_current_obstacle_appears_only_with_its_numeric_and_source_binding():
    details, market, args = cohort(count=1, version=REGULAR_ACTION_SUMMARY_V6)
    row = details[0]['summary_row']
    row['current_obstacle'] = dict(text='현재가와 겹친 적격 저항: 일봉 $9–$11.',
        numeric_registry_keys=['band:zone_low', 'band:zone_high'], source_hashes=['bound-source'])
    text = checked(details, market, args)['text']
    assert row['current_obstacle']['text'] in text
    row['current_obstacle']['source_hashes'] = []
    assert row['current_obstacle']['text'] not in checked(details, market, args)['text']


def test_provider_and_official_current_multiples_keep_separate_origin_and_period():
    details, market, args = cohort(count=1, version=REGULAR_ACTION_SUMMARY_V6)
    row = details[0]['summary_row']
    bound = dict(evidence_ref='metric-ref', registry_sha256='registry', source_fact_sha256='source')
    row['valuation_metrics'] = [
        dict(bound, metric='PBR', display='1.6배', value=1.6, provider='kiwoom', source_kind='ATOMIC_PROVIDER_SNAPSHOT'),
        dict(bound, metric='PER', display='9.56배', value=9.56, provider='kiwoom', source_kind='ATOMIC_PROVIDER_SNAPSHOT'),
        dict(bound, metric='PBR', display='1.5배', value=1.504063457668843,
             source_kind='OFFICIAL_CURRENT_MULTIPLE', denominator_period_start='2026-09-30',
             denominator_period_end='2026-09-30', price_date='2026-12-10', price_basis='adjusted_close'),
        dict(bound, metric='PER', display='9.61배', value=9.614204147247154,
             source_kind='OFFICIAL_CURRENT_MULTIPLE', denominator_period_start='2025-10-01',
             denominator_period_end='2026-09-30', price_date='2026-12-10', price_basis='adjusted_close')]
    original = deepcopy(row)
    text = checked(details, market, args)['text']
    provider = next(line for line in text.splitlines() if line.startswith('공급자 관측'))
    official = next(line for line in text.splitlines() if line.startswith('공시 기준 현재 배수'))
    assert 'PBR 1.6배' in provider and 'PER 9.56배' in provider and 'PER 이익기간 미제공' in provider
    assert 'PER 9.61배' not in provider and 'PBR 1.5배' not in provider
    assert 'PBR 1.5배 (분모 기간 2026-09-30)' in official
    assert 'PER 9.61배 (분모 기간 2025-10-01~2026-09-30)' in official
    assert '가격일 2026-12-10' in official and '조정종가' in official and '9.56배' not in official
    assert row == original  # All numbers, authority and judgments are unchanged.


def test_same_observation_text_is_retained_for_each_independent_issuer():
    details, market, args = cohort(count=2, version=REGULAR_ACTION_SUMMARY_V6)
    observation = '현재가에 적격 저항이 중첩되어 있습니다.'
    for detail in details:
        detail['summary_row']['entry_observations'] = dict(lines=[observation, observation])
    text = checked(details, market, args)['text']
    assert text.count(observation) == 2
    assert observation in text.split('S00 · 기준가격')[1].split('S01 · 기준가격')[0]
    assert observation in text.split('S01 · 기준가격')[1]
