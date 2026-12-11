"""V7 changed-boundary checks: full arguments, display provenance and P/I/T/RR."""
from copy import deepcopy
from collections import Counter
import json
import os
from pathlib import Path

import pytest

from app.services.monitoring_summary import summary_message, verify_summary_message, telegram_message_parts
from app.services.regular_summary_compact import _prices_v7, _methods_v7, _pending_v7, _metric_lines_v7
from app.services.regular_summary_presentation import (
    REGULAR_ACTION_SUMMARY_V6, REGULAR_ACTION_SUMMARY_V7,
    bind_v7_detail_quotes, project_regular_summary,
)
from app.services.unified_snapshot_contract import digest
from tests.test_regular_summary_v4 import cohort, checked


def test_v7_retains_long_macro_and_holder_alternatives_without_changing_v6():
    macro = ('국채 금리 하락은 할인율 부담을 덜 수 있다. ' * 5
             + '하이일드 스프레드는 확대되었다. 관측일이 달라 주가 하락 원인으로 단정하지 않는다.')
    holder = ('보유는 회복에 참여할 수 있다. ' * 8
              + '선제 축소는 노출과 기회비용을 줄이지만 상승 참여도 줄인다. 개인 비중은 미확인이다.')
    subjects = ['S00']
    roster = dict(market='us', generation='g', rows=[dict(ticker='S00')])
    roster['sha256'] = digest(roster)
    args = dict(market='us', generation='g', subjects=subjects, roster=roster,
        market_decision=dict(market='US', regime='MIXED', supporting_refs=['price'],
            breadth_state='관측 가격의 약세와 거래소 등락 집계 미확보는 별개다.',
            rates_or_macro_context=macro, macro_context_refs=['rate', 'credit']),
        cores={}, decisions={'S00': dict(holder='HOLDABLE', holder_reason=holder,
            holder_reason_evidence_refs=['business'])},
        b2_rows={'S00': dict(result=dict(output=dict(new_buyer_shadow=dict(
            economic_reason='현재 가격과 이익 지속성을 함께 확인한다.',
            valuation_context=dict(valuation_evidence_refs=['valuation'])))))})
    old = project_regular_summary(**args, presentation_version=REGULAR_ACTION_SUMMARY_V6)
    new = project_regular_summary(**args, presentation_version=REGULAR_ACTION_SUMMARY_V7)
    assert old['market_view']['caution'] is None
    assert 'holder_reason' not in old['stocks']['S00']
    assert new['market_view']['caution']['text'] == macro
    assert new['stocks']['S00']['holder_reason']['text'] == holder


def test_v7_reuses_only_bound_display_and_never_promotes_an_audit_registry():
    details, market, args = cohort(count=1, version=REGULAR_ACTION_SUMMARY_V7)
    detail = details[0]
    detail['text'] = ('Valuation\nPER: 14.26배 · Finnhub TTM snapshot\n'
                      'fPER(FY1): 17.66배 · Finnhub snapshot (FY1 제품 정책 기준) · 지표 기준일 미제공\n')
    detail['content_sha256'] = digest(detail['text'])
    before = deepcopy(details)
    new = checked(details, market, args)
    assert 'fPER(FY1): 17.66배' in new['text']
    assert 'FY1 제품 정책 기준' in new['text'] and '지표 기준일 미제공' in new['text']
    assert details == before
    # An unbound mutated detail cannot supply a new display quote.
    detail['text'] = detail['text'].replace('17.66', '1.00')
    context = bind_v7_detail_quotes(new['summary_binding']['regular_context'], details)
    assert not context['stocks']['S00'].get('valuation_lines')


def test_v7_only_identical_provenance_fields_share_one_scoped_line():
    common = '지표 기준일 미제공 · 조회 2026-12-11 08:28 KST'
    quotes = [dict(text='PER: 14.26배 · Finnhub TTM snapshot · ' + common),
              dict(text='fPER(FY1): 17.66배 · Finnhub snapshot (FY1 제품 정책 기준) · ' + common)]
    text = '\n'.join(_metric_lines_v7(quotes))
    assert text.count(common) == 1
    assert 'PER·fPER(FY1) 공통 자료 기준 · ' + common in text
    assert 'Finnhub TTM snapshot' in text and 'FY1 제품 정책 기준' in text
    restricted = dict(text='PBR: 0.38배 · Finnhub quarterly snapshot · ' + common
        + ' · 참조 전용 · 공시 비양수 자본과 산정 기준이 해소되지 않아 판단에서 제외')
    assert _metric_lines_v7([*quotes, restricted]) == [q['text'] for q in [*quotes, restricted]]


def _price_row():
    basis = dict(zone_id='zone-A', timeframe='daily', source='price_structure_wave_fibonacci_v3',
                 role_basis='ROLE_TRANSITION_UNCONFIRMED', zone_low=12.2, zone_high=12.7,
                 anchor_refs=['pivot-a', 'pivot-b'])
    return dict(technical='추세 혼재', entry_quality='SUPPORTED', support='$10.90–$10.96',
        rr='0.66배', rr2='교집합 없음', preopen=dict(currency='USD', price_basis='adjusted_close',
            current_scenario=dict(stop=9.44, stop_ref='owned-stop', stop_timeframe='weekly',
                target=12.28, target_basis=dict(timeframe='daily', role_basis='ORIGINAL_RESISTANCE'),
                possible_barrier_basis=deepcopy(basis)),
            support_scenario=dict(overlap=False, blocker_basis=deepcopy(basis))))


def test_v7_prices_keep_existing_target_stop_rr_and_same_barrier_once():
    row = _price_row()
    before = deepcopy(row)
    text = '\n'.join(_prices_v7(row))
    assert '기준 시나리오 저항 $12.28 (일봉)' in text
    assert '무효화 $9.44 (주봉 완료봉)' in text and '기준가격 RR 0.66배' in text
    assert '지지 진입 가정 RR≥2 구간 교집합 없음' in text
    assert text.count('$12.20–$12.70') == 1 and '두 진입 경로 공통' in text
    assert row == before


@pytest.mark.parametrize('difference', ['timeframe', 'anchor_refs', 'zone_id', 'role_basis', 'overlap', 'price_basis', 'currency'])
def test_v7_equal_price_numbers_do_not_merge_different_barrier_roles(difference):
    row = _price_row()
    scenario = row['preopen']['support_scenario']
    if difference == 'overlap':
        scenario['overlap'] = True
    else:
        scenario['blocker_basis'][difference] = ['different'] if difference == 'anchor_refs' else 'different'
    text = '\n'.join(_prices_v7(row))
    assert '두 진입 경로 공통' not in text
    assert text.count('$12.20–$12.70') == 2


def test_v7_unavailable_rr_keeps_actual_distinct_reasons():
    row = _price_row()
    row['rr'] = row['rr2'] = '미산출'
    row['preopen']['current_scenario']['reason'] = 'ACTIVE_RESISTANCE_OVERLAP'
    row['preopen']['support_scenario']['reason'] = 'SUPPORT_RESISTANCE_OVERLAP'
    text = '\n'.join(_prices_v7(row))
    assert '기준가격 RR 미산출 (기준가격이 활성 저항과 중첩)' in text
    assert 'RR≥2 구간 미산출 (가정 지지와 저항이 중첩)' in text


def test_v7_method_unavailable_nonproposal_and_exclusion_are_not_the_same():
    row = dict(economic_method=dict(method_review_audit=[
        dict(method_id='FY1_EPS_MULTIPLE', state='SOURCE_UNAVAILABLE'),
        dict(method_id='BOOK_VALUE_MULTIPLE', state='PROPOSAL_EXCLUDED',
             reasons=['ACTUAL_EXCLUSION_CODE'])]))
    text = '\n'.join(_methods_v7(row))
    assert 'FY1 이익법 적격 EPS 미확보' in text
    assert '장부가법 제안 후 검증 미통과 (ACTUAL_EXCLUSION_CODE)' in text
    row['economic_method']['method_review_audit'][1]['state'] = 'INSUFFICIENT_EVIDENCE'
    text = '\n'.join(_methods_v7(row))
    assert '장부가법 가정 근거 부족' in text and '검증 미통과' not in text


def test_v7_composite_stage_and_mixed_cohort_keep_actual_state():
    assert _pending_v7(dict(status='INVESTMENT_DECISION_UNISSUED_TIMEOUT'), {}) == 'INVESTMENT_DECISION · 시간 초과'
    assert _pending_v7(dict(status='BUSINESS_CORE_NOT_ATTEMPTED_DEADLINE'), {}) == 'BUSINESS_CORE · 마감으로 미시도'
    details, market, args = cohort(count=3, limited=(1,), omitted=(2,), version=REGULAR_ACTION_SUMMARY_V7)
    new = checked(details, market, args)
    assert '일반 분석 완료 1 · 제한 분석 1 · 미발행 1 / 전체 3' in new['text']
    assert 'S01 — 판단 자료 부족' in new['text'] and 'S02 — B2 · 시간 초과' in new['text']


def test_v7_completed_processing_does_not_hide_a_financial_data_limitation():
    details, market, args = cohort(count=1, version=REGULAR_ACTION_SUMMARY_V7)
    details[0]['summary_row']['financial_limitation'] = dict(selected_period='2025-12-31',
        filing_date='2026-03-20', market_date='2026-12-10', age_days=344, cadence_days=240)
    text = checked(details, market, args)['text']
    assert '일반 분석 완료 1' in text
    assert '재무자료 최신성 제한 · 보고기간 말 2025-12-31 · 공시일 2026-03-20' in text
    assert '344일 경과 · 최신성 기준 240일' in text


def test_v7_missing_valuation_context_is_unknown_and_not_inferred_from_action():
    details, market, args = cohort(count=1, version=REGULAR_ACTION_SUMMARY_V7)
    details[0]['summary_row']['economic'] = 'WAIT'
    text = checked(details, market, args)['text']
    assert '현재 가격 경제성 · 지지 0 · 중립 0 · 부담 0 · 미확정 0 · 근거 미확인 1' in text
    assert '현재 가격 경제성 근거 미확인 · 경제적 신규 매력 WAIT' in text
    assert '경제 WAIT' not in text


@pytest.mark.skipif(not os.environ.get('TM_P0_RUN_DIRECTORY'), reason='optional retained P0 raw fixture')
def test_retained_p0_v6_unchanged_and_v7_restores_actual_information():
    run = Path(os.environ['TM_P0_RUN_DIRECTORY'])
    rendered = json.loads((run / 'render/response.json').read_text())['output']['messages']
    old = next(m for m in rendered if m['message_id'] == 'SUMMARY_US')
    binding = old['summary_binding']
    args = dict(market='us', generation=binding['generation'], subjects=binding['subjects'],
        messages=rendered[2:], omitted={}, completed=binding['completed'], cutoff=binding['cutoff'],
        market_message=rendered[0])
    rebuilt = summary_message(**args, presentation_version=REGULAR_ACTION_SUMMARY_V6,
                              regular_context=binding['regular_context'])
    assert rebuilt['text'] == old['text'] and rebuilt['plan_sha256'] == old['plan_sha256']
    from app.services.preopen_roster import roster_projection
    snapshot_path, = (run / 'snapshots').glob('*.json')
    snapshot = json.loads(snapshot_path.read_text())
    roster = roster_projection(snapshot, digest(snapshot))
    business = json.loads((run / 'business_core/response.json').read_text())['output']
    decision = json.loads((run / 'investment_decision/response.json').read_text())['output']
    market = json.loads((run / 'market/response.json').read_text())['output']['rows'][0]['output']
    context = project_regular_summary(market='us', generation=binding['generation'], subjects=binding['subjects'],
        roster=roster, market_decision=market,
        cores={ticker: value['core'] for ticker, value in business['derived_views'].items()},
        decisions=decision['derived_company_decisions'], b2_rows=decision['rows'],
        presentation_version=REGULAR_ACTION_SUMMARY_V7)
    before = digest(rendered)
    new = summary_message(**args, presentation_version=REGULAR_ACTION_SUMMARY_V7, regular_context=context)
    verify_summary_message(messages=[rendered[0], new, *rendered[2:]], market='us', subjects=binding['subjects'],
        omitted={}, expected_presentation=REGULAR_ACTION_SUMMARY_V7)
    assert digest(rendered) == before
    for ticker in decision['rows']:
        accepted = decision['rows'][ticker]['result']['output']['new_buyer_shadow']['economic_reason']
        assert accepted in new['text']
        assert decision['derived_company_decisions'][ticker]['holder_reason'] in new['text']
    assert market['rates_or_macro_context'] in new['text']
    for metric in ('36.48배', '17.66배', '19.63배', '4.95배', '4.87배', '196.34배'):
        assert 'fPER(FY1): ' + metric in new['text']
    assert '기준 시나리오 저항 $290.62 (일봉)' in new['text']
    assert '기준 시나리오 저항 $730.50 (주봉)' in new['text']
    # A qualified filing denominator and a missing valuation price anchor are
    # separate observations. Do not turn the latter into a missing EPS/BPS.
    assert 'EPS 가용 · 비조정종가·공시기간 가격 근거 미확보 · 현재 가격·주식 기준 비교 제한' in new['text']
    assert 'BPS 가용 · 비조정종가·공시기간 가격 근거 미확보 · 현재 가격·주식 기준 비교 제한' in new['text']
    projected = new['summary_binding']['regular_context']['stocks']
    states = {ticker: stock['valuation_state']['state'] for ticker, stock in projected.items()}
    assert Counter(states.values()) == dict(SUPPORTIVE=3, NEUTRAL=1, BURDENSOME=5, UNRESOLVED=4)
    assert '현재 가격 경제성 · 지지 3 · 중립 1 · 부담 5 · 미확정 4' in new['text']
    assert '경제적 신규 매력 · ATTRACTIVE 0 · WAIT 10 · AVOID 3' in new['text']
    assert '경제 매력 0' not in new['text'] and '경제 WAIT' not in new['text']
    by_ticker = {row['ticker']: row for row in binding['rows']}
    assert all(by_ticker[ticker]['economic'] == 'WAIT' for ticker, state in states.items() if state == 'SUPPORTIVE')
    assert new['text'].count('현재 가격 경제성 지지 · 경제적 신규 매력 WAIT') == 3
    assert new['summary_binding']['rows'] == binding['rows']
    assert all(len(p.encode('utf-16-le')) // 2 <= 4096 for p in telegram_message_parts(new))
