"""Rendering-only regressions from the retained 2026-12-08 KR opening."""
from copy import deepcopy

import pytest

from app.services.preopen_compact import _coverage_state, _price_conditions
from app.services.preopen_summary import _conditions
from test_batch4_render_compact import fixture, render


def barrier_row():
    base, _ = fixture()
    row = deepcopy(base.rows[0])
    row['preopen']['current_scenario'].update(rr=2, possible_barrier_basis={
        'zone_low': 110, 'zone_high': 112, 'role_basis': 'ROLE_TRANSITION_UNCONFIRMED',
    })
    return row


def test_unconfirmed_filing_is_kept_under_a_neutral_summary_heading():
    base, sources = fixture()
    sources['events']['AAA'] = [dict(id='20261207800533', official=True, material=True,
        provider='opendart', published_at=None, published_date='2026-12-07',
        incremental='UNCONFIRMED', timestamp_uncertain=True, document_checked=False,
        evidence_scope='FILING_METADATA', title='조회공시요구(풍문또는보도)에대한답변(미확정)',
        url='https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261207800533')]
    original = deepcopy((base.messages, base.rows, sources))
    _, summary, stock = render(base, sources)
    assert '[공시·뉴스 확인 사항]' in summary['text']
    assert '[중요 신규 변경]' not in summary['text']
    assert '신규 여부 확인 필요' in summary['text']
    assert '20261207800533' in stock['text']
    assert '공식 원문 https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261207800533' in stock['text']
    assert '중요 공식 변경 확인' not in stock['text']
    assert (base.messages, base.rows, sources) == original


def test_baseline_rr_is_labeled_once_without_changing_its_value_or_barrier():
    row = barrier_row()
    original = deepcopy(row)
    summary = ' · '.join(_conditions(row))
    detail = ' · '.join(_price_conditions(row))
    assert '기준본 당시 RR 2.00배' in summary
    assert detail.count('RR 2.00배') == 1
    assert '현재 RR' not in summary + detail
    assert '중간 장벽 $110.00–$112.00 역할 미확정' in summary
    assert '기준가 시나리오 적격 저항 $120.00' in detail
    assert row == original


def test_baseline_rr_without_an_intermediate_barrier_stays_on_the_target_line():
    base, _ = fixture()
    text = ' · '.join(_price_conditions(base.rows[0]))
    assert '기준가 시나리오 적격 저항 $120.00 · 기준본 당시 RR 2.00배' in text


@pytest.mark.parametrize(('missing_topic', 'provider', 'shown'), [
    ('news', 'naver_news', '뉴스 · 일부 확인 · 네이버 뉴스'),
    ('filings', 'opendart', '공시 · 일부 확인 · DART'),
])
def test_partial_scope_does_not_hide_the_other_checked_scope(missing_topic, provider, shown):
    base, sources = fixture()
    sources['coverage'] = [dict(ticker='AAA', topic='filings', provider='opendart',
        status='NO_SIGNIFICANT_CHANGE'), dict(ticker='AAA', topic='news', provider='naver_news',
        status='NO_SIGNIFICANT_CHANGE')]
    for record in sources['coverage']:
        if record['topic'] == missing_topic:
            record['status'] = 'PARTIAL'
    original = deepcopy(sources)
    text = render(base, sources)[2]['text']
    state = next(line for line in text.splitlines() if line.startswith('장전 확인 · '))
    checked = '공시' if missing_topic == 'news' else '뉴스'
    assert shown in state
    assert checked + ' · 확인 범위 내 중요 변경 미발견' in state
    assert '공시·뉴스 변경 범위 미확인' not in state
    assert '장전 가격 미확보' in state
    assert '오늘 · 기존 신규매수 회피·위험 조건 유지' in text
    assert sources == original


def test_missing_scope_and_confirmed_event_are_not_promoted_by_display_detail():
    state = '공시·뉴스 변경 범위 미확인 · 장전 가격 미확보'
    rendered = _coverage_state(state, [dict(topic='filings', provider='opendart',
                                           status='NO_SIGNIFICANT_CHANGE')])
    assert '공시 · 확인 범위 내 중요 변경 미발견 · DART' in rendered
    assert '뉴스 · 조회·확인 범위 미확인' in rendered
    official = '중요 공식 변경 확인 · 장전 가격 미확보'
    assert _coverage_state(official, []) == official
    reference = '이전 기준일 참고'
    assert _coverage_state(reference, []) == reference
