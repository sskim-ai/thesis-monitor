"""Presentation regressions from the retained KR opening; shared US/KR paths."""

from copy import deepcopy

import pytest

from app.services.preopen_briefing import PREOPEN_COMPACT_V2, _news_coverage_line, preopen_window, render_briefing
from app.services.preopen_compact import _price_conditions
from app.services.preopen_summary import _conditions, _coverage_line
from test_batch4_render_compact import AT, fixture, render as legacy_render


def render(base, sources):
    return render_briefing('us', preopen_window('us', AT), base, sources, AT,
                           presentation_version=PREOPEN_COMPACT_V2)


@pytest.mark.parametrize(('currency', 'current_span', 'support_span'), [
    ('KRW', '188,000원–190,000원', '178,000원–180,000원'),
    ('USD', '$188,000.00–$190,000.00', '$178,000.00–$180,000.00'),
])
def test_current_and_hypothetical_support_barriers_keep_their_own_price_path(currency, current_span, support_span):
    base, _ = fixture()
    row = deepcopy(base.rows[0])
    row['preopen'].update(currency=currency, close=182000,
        support_scenario=dict(reason='INTERMEDIATE_ROLE_UNCONFIRMED', blocker_basis={
            'zone_low': 178000, 'zone_high': 180000, 'role_basis': 'ORIGINAL_SUPPORT'}))
    row['preopen']['current_scenario'].update(rr=2, possible_barrier_basis={
        'zone_low': 188000, 'zone_high': 190000, 'role_basis': 'ROLE_TRANSITION_UNCONFIRMED'})
    original = deepcopy(row)
    for lines in (_conditions(row, clarify_paths=True), _price_conditions(row, clarify_paths=True)):
        text = ' · '.join(lines)
        assert '기준가 경로 중간 장벽 ' + current_span + ' 역할 미확정' in text
        assert '지지 접근 가정 중간 장벽 ' + support_span + ' 역할 미확정' in text
        assert '기준가 경로 중간 장벽 ' + support_span not in text
        assert text.count('기준본 당시 RR 2.00배') == 1
    assert row == original


def test_support_overlap_does_not_make_the_current_path_an_overlap():
    base, _ = fixture()
    row = deepcopy(base.rows[0])
    row['preopen']['support_scenario'] = dict(overlap=True, blocker_basis={
        'zone_low': 95, 'zone_high': 99, 'timeframe': 'daily'})
    row['preopen']['current_scenario'].update(possible_barrier_basis={
        'zone_low': 110, 'zone_high': 112, 'role_basis': 'ROLE_TRANSITION_UNCONFIRMED'})
    text = ' · '.join(_conditions(row, clarify_paths=True))
    assert '기준가 경로 중간 장벽 $110.00–$112.00 역할 미확정' in text
    assert '지지 접근 가정 일봉 저항 $95.00–$99.00 · 지지와 중첩' in text


def test_blocked_structure_does_not_gain_barrier_entry_conditions():
    base, _ = fixture()
    row = deepcopy(base.rows[0])
    row['entry_quality'] = 'BLOCKED'
    row['preopen']['current_scenario']['possible_barrier_basis'] = {'zone_low': 110, 'zone_high': 112}
    row['preopen']['support_scenario'] = {'blocker_basis': {'zone_low': 95, 'zone_high': 99}}
    text = ' · '.join(_conditions(row, clarify_paths=True))
    assert '지지 구조 재검토' in text
    assert '중간 장벽' not in text


def captured_news(ticker, status, http_status=200):
    return dict(ticker=ticker, topic='news', provider='naver_news', status=status,
                http_capture={'attempts': [{'http_status': http_status, 'read_outcome': 'PARSED'}]})


def test_captured_news_and_complete_scope_are_counted_separately_without_double_counting_stocks():
    coverage = [captured_news(str(index), 'PARTIAL') for index in range(8)]
    coverage[0]['status'] = 'NO_SIGNIFICANT_CHANGE'
    coverage.append(deepcopy(coverage[0]))
    original = deepcopy(coverage)
    for text in (_coverage_line(coverage, 'news', 8, clarify_scope=True),
                 _news_coverage_line(coverage, clarify_scope=True)):
        assert '뉴스 조회 응답 8/8종목' in text
        assert '뉴스 범위 확인 1/8종목' in text
        assert '9/8' not in text
    assert coverage == original


def test_failed_http_and_legacy_status_are_not_counted_as_captured_success():
    coverage = [captured_news('A', 'PARTIAL', http_status=429)]
    assert '뉴스 조회 응답 0/1종목' in _news_coverage_line(coverage, clarify_scope=True)
    legacy = [dict(ticker='A', topic='news', status='NO_SIGNIFICANT_CHANGE')]
    assert '조회 응답' not in _coverage_line(legacy, 'news', 1, clarify_scope=True)


def test_missing_stock_detail_has_no_nonexistent_full_analysis_reference():
    base, sources = fixture()
    base.rows = [dict(ticker='AAA', status='B2_UNISSUED_TIMEOUT')]
    base.messages = base.messages[:2]
    original = deepcopy((base.rows, base.messages, sources))
    stock = render(base, sources)[2]['text']
    assert 'B2 · 본 분석 시간 초과 · 상세 미완료' in stock
    assert '완료된 기업·가격 상세 문안 미확보' in stock
    assert '전체 기업·가격 분석은 위 기준본 원문 참조' not in stock
    assert (base.rows, base.messages, sources) == original


@pytest.mark.parametrize(('status', 'reference'), [
    ('UNKNOWN_LIMIT', '자료 제한을 명시한 기존 상세 원문 참조 · 완전한 기업·가격 판단은 미완료'),
    ('LEGACY', '기존 상세 원문 참조 · 과거 형식의 구조화 판단은 미확보'),
])
def test_existing_limited_or_legacy_detail_is_distinguished_from_a_missing_document(status, reference):
    base, sources = fixture()
    base.rows[0]['status'] = status
    original = deepcopy((base.rows, base.messages, sources))
    stock = render(base, sources)[2]['text']
    assert reference in stock
    assert '완료된 기업·가격 상세 문안 미확보' not in stock
    assert '전체 기업·가격 분석은 위 기준본 원문 참조' not in stock
    assert (base.rows, base.messages, sources) == original


def test_v2_news_status_categories_count_each_stock_once_across_multiple_providers():
    coverage = [captured_news('A', 'PARTIAL'), captured_news('A', 'PARTIAL'),
                captured_news('B', 'NO_SIGNIFICANT_CHANGE'), captured_news('B', 'HEADLINE_REVIEW'),
                dict(captured_news('C', 'PARTIAL', 429), reason='HTTP_429'),
                captured_news('C', 'PARTIAL')]
    original = deepcopy(coverage)
    text = _news_coverage_line(coverage, clarify_scope=True)
    assert '뉴스 조회 응답 3/3종목 · 뉴스 범위 확인 1/3종목' in text
    assert '부분 확인 1 · HTTP 429 1' in text
    assert '기타 미확인' not in text
    assert '부분 확인 3' not in text and '부분 확인 4' not in text
    # Historical V1 keeps its prior record-count output for saved readback.
    assert _news_coverage_line(coverage) == '뉴스 확인 2/6종목 · 부분 확인 3 · HTTP 429 1'
    assert coverage == original


def test_partial_news_explains_the_actual_scope_gap_without_upgrading_the_event():
    base, sources = fixture()
    source = captured_news('AAA', 'PARTIAL')
    source['coverage_gaps'] = ['NEWS_RESULTS_CAPPED', 'PRIOR_WATERMARK_UNAVAILABLE', 'EVENT_NEWNESS_UNCONFIRMED']
    sources['coverage'] = [source]
    sources['events'] = {'AAA': [dict(id='headline-1', provider='naver_news', official=False,
        material=False, document_checked=False, evidence_scope='HEADLINE', incremental='UNCONFIRMED',
        published_at='2026-12-07T08:30:00-05:00', title='보존된 기사 제목')]}
    original = deepcopy(sources)
    market, summary, stock = render(base, sources)
    assert '뉴스 조회 응답 1/1종목 · 뉴스 범위 확인 0/1종목' in market['text']
    assert '검색 결과 상한 도달 · 이전 조회 기준 미확보 · 신규 여부 미확정' in stock['text']
    assert '중요 공식 변경 확인' not in stock['text']
    assert sources == original


@pytest.mark.parametrize(('topic', 'provider', 'gap', 'label'), [
    ('filings', 'sec_edgar', 'FILING_PAGE_OR_METADATA_INCOMPLETE', '공시 목록·메타정보 일부 미확인'),
    ('news', 'google_news_rss', 'NEWS_NO_IN_WINDOW_RESULT_UNVERIFIED', '조회 기간 내 기사 확인 범위 미확정'),
])
def test_us_coverage_gap_is_explained_without_turning_partial_scope_into_no_change(topic, provider, gap, label):
    base, sources = fixture()
    source = captured_news('AAA', 'PARTIAL')
    source.update(topic=topic, provider=provider, coverage_gaps=[gap])
    sources['coverage'] = [source]
    before = deepcopy(sources)
    v1, v2 = legacy_render(base, sources), render(base, sources)
    assert label in v2[2]['text']
    assert label not in v1[2]['text']
    assert '일부 확인' in v2[2]['text']
    assert '확인 범위 내 중요 변경 미발견' not in v2[2]['text']
    assert '오늘 · 기존 신규매수 회피·위험 조건 유지' in v1[2]['text']
    assert '오늘 · 기존 신규매수 회피·위험 조건 유지' in v2[2]['text']
    assert sources == before


def test_saved_financial_limitation_keeps_its_original_date_age_and_policy_in_summary_and_detail():
    base, sources = fixture()
    base.rows[0].update(status='UNKNOWN_LIMIT', financial_limitation={
        'reason': 'EXISTING_FINANCIAL_FRESHNESS_STALE',
        'selected_period': '2026-06-30', 'filing_date': '2026-09-14', 'market_date': '2026-12-04',
        'age_days': 157, 'cadence_days': 150, 'receipt_sha256': 'saved-original-receipt'})
    before = deepcopy((base.rows, base.messages, sources))
    v1, v2 = legacy_render(base, sources), render(base, sources)
    for index in (1, 2):
        text = v2[index]['text']
        assert '기준본 당시 자료 제한 · 재무자료 최신성 제한' in text
        assert '보고기간 말 2026-06-30 · 공시일 2026-09-14' in text
        assert '2026-12-04 현지 기준 보고기간 말로부터 157일 경과 · 최신성 기준 150일' in text
        assert '2026-12-07 현지 기준 보고기간 말로부터' not in text
        assert '기준본 당시 자료 제한' not in v1[index]['text']
    assert (base.rows, base.messages, sources) == before


@pytest.mark.parametrize('view', [None,
    {'reason': 'EXISTING_FINANCIAL_FRESHNESS_STALE', 'selected_period': '2026-06-30',
     'filing_date': '2026-09-14', 'age_days': 157, 'cadence_days': 150},
    {'reason': 'SOME_OTHER_LIMIT', 'selected_period': '2026-06-30', 'filing_date': '2026-09-14',
     'market_date': '2026-12-04', 'age_days': 157, 'cadence_days': 150},
])
def test_missing_or_different_limitation_cause_is_not_invented_from_an_unknown_status(view):
    base, sources = fixture()
    base.rows[0].update(status='UNKNOWN_LIMIT', financial_limitation=view)
    for message in render(base, sources):
        assert '기준본 당시 자료 제한' not in message['text']
        assert '재무자료 최신성 제한' not in message['text']


def test_v1_retains_its_original_presentation_for_saved_readback():
    base, sources = fixture()
    row = base.rows[0]
    row['preopen']['current_scenario'].update(rr=2, possible_barrier_basis={
        'zone_low': 110, 'zone_high': 112, 'role_basis': 'ROLE_TRANSITION_UNCONFIRMED'})
    row['preopen']['support_scenario'] = dict(reason='INTERMEDIATE_ROLE_UNCONFIRMED', blocker_basis={
        'zone_low': 95, 'zone_high': 97, 'role_basis': 'ORIGINAL_SUPPORT'})
    sources['coverage'] = [captured_news('AAA', 'PARTIAL')]
    before = deepcopy((base.rows, base.messages, sources))
    legacy = legacy_render(base, sources)
    current = render(base, sources)
    assert '중간 장벽 $95.00–$97.00 역할 미확정' in legacy[2]['text']
    assert '기준가 경로 중간 장벽' not in legacy[2]['text']
    assert '뉴스 확인 0/1종목 · 부분 확인 1' in legacy[0]['text']
    assert '조회 응답' not in legacy[0]['text']
    assert current[0]['presentation_version'] == PREOPEN_COMPACT_V2
    assert '기준가 경로 중간 장벽 $110.00–$112.00 역할 미확정' in current[2]['text']
    assert legacy_render(base, sources) == legacy
    assert (base.rows, base.messages, sources) == before
