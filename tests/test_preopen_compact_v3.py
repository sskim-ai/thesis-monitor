"""V3 presentation boundaries: retained decisions and observations stay authoritative."""
from copy import deepcopy

import pytest

from app.services.preopen_briefing import PREOPEN_COMPACT_V2, PREOPEN_COMPACT_V3, preopen_window, render_briefing
from app.services.preopen_compact import _accepted_sections, _collection_lines, _price_conditions
from app.services.preopen_market_summary import market_environment_lines
from app.services.preopen_summary import _omission
from app.services.unified_snapshot_contract import digest
from test_batch4_render_compact import AT, fixture


def render(base, sources, version=PREOPEN_COMPACT_V3):
    return render_briefing('us', preopen_window('us', AT), base, sources, AT,
                           presentation_version=version)


def etf(series, change, **extra):
    return dict(series=series, value=100, change_pct=change, provider='ohlcv_analyst', unit='usd',
        observed_date='2026-12-04', previous_observed_date='2026-12-03',
        source_ref='retained:' + series, observation_origin='OPENING_HTTP', **extra)


def test_relative_returns_are_independent_of_mixed_direction_and_use_original_precision():
    base, sources = fixture()
    sources['market'] = [etf('SPY', -.119), etf('QQQ', .233), etf('SOXX', -1.124),
                         etf('IWM', -.334), etf('RSP', .214)]
    before = deepcopy(sources)
    text = render(base, sources)[0]['text']
    assert '상승과 SPY·IWM·SOXX 하락이 엇갈림' in text
    assert 'SOXX vs QQQ -1.36%p' in text  # original floats, never subtract formatted percentages
    assert 'IWM vs SPY -0.22%p' in text
    assert 'RSP vs SPY +0.33%p' in text
    assert '기존 지지·저항·거래량 조건 재확인' in text
    assert sources == before


@pytest.mark.parametrize('change', [
    {'previous_observed_date': None}, {'previous_observed_date': '2026-12-02'},
    {'unit': 'KRW'}, {'price_basis': 'unadjusted_close'}, {'provider': 'unknown'},
    {'adjustment_basis': 'unadjusted'},
    {'observation_origin': None},
])
def test_ineligible_relative_basis_is_visible_without_creating_a_numeric_spread(change):
    base, sources = fixture()
    left = etf('SOXX', 2.0)
    left.update(change)
    sources['market'] = [etf('QQQ', 1.0, price_basis='adjusted_close'), left]
    text = render(base, sources)[0]['text']
    assert 'SOXX/QQQ 상대 비교 보류' in text
    assert 'SOXX vs QQQ +1.00%p' not in text


def test_same_day_conflicting_comparison_dates_do_not_win_by_arrival_priority():
    base, sources = fixture()
    first = etf('QQQ', 1.0)
    sources['market'] = [first, dict(first, previous_observed_date='2026-12-02', source_ref='other'),
                         etf('SOXX', 2.0)]
    text = render(base, sources)[0]['text']
    assert '가격·비교일 기준 상충으로 수치 선택 보류' in text
    assert 'SOXX vs QQQ' not in text


def barrier_row():
    base, _ = fixture()
    row = deepcopy(base.rows[0])
    zone = dict(zone_id='retained:zone:one', timeframe='daily', anchor_refs=['a', 'b'],
        role_basis='ROLE_TRANSITION_UNCONFIRMED', zone_low=110, zone_high=112)
    row['preopen']['current_scenario'].update(rr=2, possible_barrier_basis=zone)
    row['preopen']['support_scenario'] = dict(overlap=False, reason='INTERMEDIATE_ROLE_UNCONFIRMED',
                                             blocker_basis=deepcopy(zone))
    return row


def test_common_barrier_keeps_baseline_rr_stop_and_distinct_target_without_recalculation():
    row = barrier_row()
    before = deepcopy(row)
    text = ' · '.join(_price_conditions(row, clarify_paths=True, merge_common=True))
    assert text.count('중간 장벽 $110.00–$112.00') == 1
    assert '두 진입 경로 공통 중간 장벽' in text and '역할 미확정' in text
    assert text.count('기준본 당시 RR 2.00배') == 1
    assert '무효화 $90.00' in text and '기준가 시나리오 적격 저항 $120.00' in text
    assert row == before


@pytest.mark.parametrize('field,value', [
    ('zone_id', 'retained:zone:two'), ('timeframe', 'weekly'), ('anchor_refs', ['a', 'c']),
    ('role_basis', 'OBSERVED_RETEST'), ('price_basis', 'unadjusted_close'), ('zone_id', None),
])
def test_same_numbers_do_not_merge_different_or_incomplete_barrier_meanings(field, value):
    row = barrier_row()
    row['preopen']['support_scenario']['blocker_basis'][field] = value
    text = ' · '.join(_price_conditions(row, clarify_paths=True, merge_common=True))
    assert '두 진입 경로 공통' not in text
    assert '기준가 경로 중간 장벽' in text and '지지 접근 가정 중간 장벽' in text


def test_support_overlap_is_a_separate_path_even_with_identical_zone_identity():
    row = barrier_row()
    row['preopen']['support_scenario']['overlap'] = True
    text = ' · '.join(_price_conditions(row, clarify_paths=True, merge_common=True))
    assert '두 진입 경로 공통' not in text
    assert '지지 접근 가정 일봉 저항' in text and '지지와 중첩' in text


def test_old_history_limit_is_separate_from_the_full_bound_economic_wait_reason():
    base, sources = fixture()
    row = base.rows[0]
    row['preopen']['active_material_risk'] = False
    row['price_review'] = dict(archive_outcome='HISTORICAL_DISTRIBUTION_INSUFFICIENT')
    reason = '현재 가격은 이익 회복을 반영했으나 현금전환 부담이 남는다. 회수가 개선되면 재평가한다.'
    base.messages[1]['summary_binding'] = dict(rows=[row], regular_context=dict(stocks={
        'AAA': dict(economic_reason=dict(text=reason, path='B2/AAA/economic_reason', refs=['retained:one']))}))
    before = deepcopy((base.messages, sources))
    text = render(base, sources)[1]['text']
    wait = next(line for line in text.splitlines() if line.startswith('매수 대기 ·'))
    assert reason in wait and '역사배수' not in wait
    assert '독립 방법 제한 · AAA · 구 기준본의 적격 역사배수 표본 부족' in text
    assert (base.messages, sources) == before


def test_current_only_marker_and_missing_reason_never_promote_history_to_wait_cause():
    base, sources = fixture()
    row = base.rows[0]
    row['preopen']['active_material_risk'] = False
    row.update(valuation_history_policy='CURRENT_MULTIPLES_ONLY_V1',
               price_review=dict(archive_outcome='HISTORICAL_DISTRIBUTION_INSUFFICIENT'))
    text = render(base, sources)[1]['text']
    assert '경제 판단 근거 미확인 · 기준본 상세 참조' in text
    assert '기존 행동 조건' in text
    assert '역사배수' not in text


def test_integrated_holder_reason_is_literal_and_lossless_in_v3_only():
    base, sources = fixture()
    row = base.rows[0]
    row['holder'] = 'HOLD'
    reason = ('조건부 보유는 성장 성과를 유지한다. 노출이 크면 선제적 일부 축소의 기회비용을 비교한다. '
              '논지 훼손 시 방어적 축소를 재검토한다. ' * 5)
    text = '\n기업 기준 보유 판단: HOLD\n' + reason + '\n판단 균형: BUY 6 : SELL 4\n'
    base.messages[-1].update(text=text, content_sha256=digest(text))
    before = deepcopy(base.messages)
    v2, v3 = render(base, sources, PREOPEN_COMPACT_V2), render(base, sources)
    assert reason.strip() not in v2[1]['text'] and reason.strip() not in v2[2]['text']
    assert reason.strip() in v3[1]['text'] and reason.strip() in v3[2]['text']
    assert base.messages == before
    base.messages[-1]['text'] += 'unbound'
    assert _accepted_sections(row, base.messages[-1], modern=True) == {}


@pytest.mark.parametrize('stage', ['BUSINESS_CORE', 'INVESTMENT_DECISION'])
def test_integrated_omission_stage_is_not_split_and_timeout_is_not_nonattempt(stage):
    assert _omission(stage + '_UNISSUED_TIMEOUT', modern=True).startswith(stage + ' · 본 분석 시간 초과')
    not_attempted = _omission(stage + '_NOT_ATTEMPTED_DEADLINE', modern=True)
    assert not_attempted.startswith(stage + ' · 미시도') and '시간 초과' not in not_attempted
    semantic = _omission(stage + '_SEMANTIC_REJECTED', modern=True)
    assert semantic.startswith(stage + ' ') and '의미 검증 거절' in semantic
    assert '제한 근거' in _omission('UNKNOWN_LIMIT', modern=True)


def test_night_coverage_preserves_zero_dispatch_and_distinguishes_master_contract_and_http():
    sources = dict(coverage=[], night_futures=dict(physical_http=0, attempts=[], coverage={
        'master': 'KIS_MASTER_STALE_OR_POST_CUTOFF',
        'auth': 'KIS_NIGHT_CREDENTIALS_OR_CONTRACTS_UNAVAILABLE',
        'KOSPI200:D': 'KIS_NIGHT_CONTRACT_UNAVAILABLE'}))
    before = deepcopy(sources)
    text = '\n'.join(_collection_lines(sources, modern=True))
    assert '야간선물 신규 HTTP 조회 0회' in text
    assert '마스터 유효기간 또는 조회 마감 조건 미충족' in text
    assert '적격 계약 미확보 · 신규 요청 미전송' in text
    assert '인증 실패' not in text and sources == before
    sources['night_futures'] = dict(physical_http=1,
        attempts=[dict(slot='master', http_status=503)], coverage={'master': 'HTTP_FAILURE'})
    text = '\n'.join(_collection_lines(sources, modern=True))
    assert '신규 HTTP 조회 1회' in text and 'HTTP 응답 실패 · HTTP 503' in text
    assert '신규 요청 미전송' not in text
    assert '0회' not in '\n'.join(_collection_lines(dict(coverage=[]), modern=True))
