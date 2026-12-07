from copy import deepcopy
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from app.services.preopen_briefing import PREOPEN_COMPACT_V1, preopen_window, render_briefing
from app.services.preopen_delivery import render_preopen_messages
from app.services.preopen_market_summary import market_environment_lines
from app.services.unified_snapshot_contract import digest


AT = datetime.fromisoformat('2026-12-07T08:31:00-05:00')
DAY = date(2026, 12, 4)


def fixture(*, current=True, risk='수익성 훼손 위험의 해소가 확인되지 않았다.'):
    row = dict(ticker='AAA', status='COMPLETE', overall='BUY', economic='WAIT', holder='REVIEW',
               action='기업 근거와 기존 가격 조건 확인 대기', action_class='WAIT', price='$100.00',
               rr='2.00배', preopen=dict(market='us', currency='USD', close=100, close_session=str(DAY),
                   price_basis='adjusted_close', active_material_risk=True,
                   current_scenario=dict(stop=90, stop_ref='saved-stop', stop_timeframe='weekly',
                       target=120, target_basis={'timeframe':'weekly'})),
               price_review=dict(business={'assessment':'CURRENT_MATERIAL', 'reason':risk}))
    text = ('회사(AAA)\n보유자: REVIEW\n고객 집중과 현금흐름 악화의 확인이 필요하다.\n기준가격: $100.00\n\n'
            '핵심 판단\n실적 개선의 지속성과 회수 위험을 함께 확인한다.\n\n'
            + '장문의 세부 재무표와 기술적 설명은 기준본에서 보존한다.\n' * 150)
    detail = dict(message_id='AAA', text=text, content_sha256=digest(text), summary_row=row)
    messages = [dict(message_id='MARKET_US', text='시장 환경 종합 판단 · 위험 회피 · 확신도 높음\n'
                     + '지난 완료장 시장 전체 본문\n' * 150),
                dict(message_id='SUMMARY_US', text='기존 상세 요약'), detail]
    base = SimpleNamespace(status='COMPLETE' if current else 'FAILED', expected_cycle_status='FAILED',
        selected_status='COMPLETE', selected_kind='REGULAR_BACKFILL' if current else 'HISTORICAL_REGULAR',
        session=DAY if current else date(2026, 12, 2), cutoff=None, is_current=current,
        generation_id='test-consumer', source_generation_id='test-source', rows=[row], messages=messages)
    sources = dict(market=[], events={}, coverage=[])
    return base, sources


def render(base, sources, **kwargs):
    return render_briefing('us', preopen_window('us', AT), base, sources, AT,
                           presentation_version=PREOPEN_COMPACT_V1, **kwargs)


def test_compact_preserves_bound_risks_and_prior_decisions_without_republishing_full_body():
    base, sources = fixture()
    before = deepcopy(base.messages)
    market, summary, stock = render(base, sources)
    assert '지난 완료장 시장 전체 본문' not in market['text']
    assert '장문의 세부 재무표' not in stock['text']
    assert '기존 판단 · 종합 BUY / 신규 WAIT / 보유 REVIEW' in stock['text']
    assert '수익성 훼손 위험의 해소가 확인되지 않았다.' in stock['text']
    assert '고객 집중과 현금흐름 악화의 확인이 필요하다.' in stock['text']
    assert '실적 개선의 지속성과 회수 위험을 함께 확인한다.' in stock['text']
    assert '무효화 $90.00 (주봉 완료봉)' in stock['text']
    assert '장전 현재가 미확인 · 기존 가격 조건 충족 여부 미확인' in stock['text']
    assert '장전 신규 검토 미확인' in summary['text']
    assert '정기 회차 · 실패' in market['text'] and '정기 보충 분석 · 완료' in market['text']
    assert '본 분석 해석 참고 (2026-12-04)' in market['text']
    assert base.messages == before
    for output, original in zip((market, summary, stock), before):
        assert output['base_content_sha256'] == digest(original['text'])
        assert output['presentation_version'] == PREOPEN_COMPACT_V1
        assert output['base_reference']['generation_id'] == 'test-consumer'


def test_unbound_prose_is_not_quoted_and_current_roster_limits_historical_universe():
    base, sources = fixture(current=False)
    base.messages[-1]['text'] += ' injected unbound claim'
    messages = render(base, sources, roster=[{'ticker':'AAA'}, {'ticker':'NEW'}])
    assert [m['message_id'] for m in messages] == ['MARKET_US', 'SUMMARY_US', 'AAA', 'NEW']
    assert 'injected' not in messages[2]['text']
    assert '기존 기업 논지' not in messages[2]['text']
    assert '이전 기준 참고' in messages[2]['text']
    assert '분석 자료 확보 후 판단' in messages[3]['text']
    assert '기존 판단 · 종합 BUY' not in messages[3]['text']
    only_new = render(base, sources, roster=[{'ticker':'NEW'}])
    assert [m['message_id'] for m in only_new] == ['MARKET_US', 'SUMMARY_US', 'NEW']


def test_all_material_events_and_long_risk_survive_lossless_telegram_split():
    risk = '상대방 채무불이행과 현금 회수 위험을 확인한다. 🧭 ' * 130
    base, sources = fixture(risk=risk)
    sources['events']['AAA'] = [dict(id=f'filing-{index}', official=True, material=True,
        provider='sec_edgar', published_at='2026-12-07T08:30:00-05:00', incremental='CONFIRMED',
        title=f'중요 공시 후보 {index}', document_checked=False) for index in range(5)]
    stock = render_preopen_messages(render(base, sources))[2]
    assert risk in stock['text']
    assert all(f'중요 공시 후보 {index}' in stock['text'] for index in range(5))
    assert '중요 공식 변경 확인' not in stock['text']
    assert '중요 유형 공시 접수 · 본문 확인 필요' in stock['text']
    parts = stock['telegram_parts']
    assert len(parts) > 1
    recovered = ''.join(part['text'].removeprefix(f'[{index}/{len(parts)}]\n')
                        for index, part in enumerate(parts, 1))
    assert recovered == stock['text']
    assert all(len(part['text'].encode('utf-16-le')) // 2 <= 4096 for part in parts)


def obs(series, value, *, origin='SAVED_REGULAR', **extra):
    return dict(series=series, value=value, provider='fred', unit='percent',
                observed_date='2026-12-04', previous_observed_date='2026-12-03',
                source_ref='preserved:' + series, observation_origin=origin, **extra)


@pytest.mark.parametrize('origin', ['SAVED_REGULAR', 'REUSED_ORIGINAL', 'OPENING_HTTP'])
def test_fetched_or_saved_old_observation_is_not_claimed_as_new_publication(origin):
    base, sources = fixture()
    sources['market'] = [obs('DGS10', 4.0, origin=origin, change_bp=5),
                         obs('BAMLH0A0HYM2', 3.0, origin=origin, change_bp=-5)]
    text = render(base, sources)[0]['text']
    assert '새 공표 확인' not in text
    assert '추가 공표 여부 별도 확인' in text
    expected = {'SAVED_REGULAR':'본 분석 보존', 'REUSED_ORIGINAL':'보존 원문 재사용',
                'OPENING_HTTP':'장전 조회'}[origin]
    assert expected in text


def test_conflicting_currency_or_night_contract_is_visible_without_selecting_a_number():
    base, sources = fixture()
    first = dict(obs('SPY', 100, currency='USD'), provider='ohlcv_analyst', unit='USD')
    second = dict(first, value=200, currency='KRW', unit='KRW', source_ref='other')
    sources['market'] = [first, second]
    text = '\n'.join(market_environment_lines('us', preopen_window('us', AT), base, sources))
    assert '가격 기준 상충으로 수치 선택 보류' in text
    assert 'SPY 100' not in text and 'SPY 200' not in text
    night = dict(obs('KRX_KOSPI200_NIGHT_FUT', 826.3), provider='kis', unit='INDEX_POINTS',
                 observation_scope='COMPLETED_KR_NIGHT', contract_code='A01612', night_end_date='2026-12-04')
    sources['market'] = [night, dict(night, contract_code='A01703', value=999, source_ref='second')]
    text = '\n'.join(market_environment_lines('us', preopen_window('us', AT), base, sources))
    assert '가격 기준 상충으로 수치 선택 보류' in text
    assert '826.30' not in text and '999' not in text


def test_equivalent_unit_labels_do_not_create_false_conflict_and_latest_date_wins():
    base, sources = fixture()
    sources['market'] = [obs('DGS10', 4.0, origin='SAVED_REGULAR'),
                         dict(obs('DGS10', 4.1, origin='OPENING_HTTP'), unit='%'),
                         dict(obs('DGS10', 9.9), observed_date='2026-12-03')]
    text = '\n'.join(market_environment_lines('us', preopen_window('us', AT), base, sources))
    assert '가격 기준 상충' not in text
    assert '4.1%' in text and '9.9%' not in text


def test_zero_collection_and_unknown_previous_outcome_are_not_conflated():
    base, sources = fixture()
    sources['collection_report'] = dict(http_count_status='CAPTURED', captured_http_attempts=0,
        network_requested=True, network_client_ready=True, zero_http_reasons=['LOOKUP_ROSTER_EMPTY'],
        market_read_policy='RETAINED_KR_MARKET_ONLY')
    text = render(base, sources)[0]['text']
    assert '신규 금융 HTTP 조회 0회' in text
    assert '공시·뉴스 조회 명단 미확보로 미조회' in text
    assert '시장 자료·한국 야간선물은 보존 원문 사용' in text
    assert '신규 조회 미요청' not in text
    sources['collection_report'].update(http_count_status='PRIOR_COLLECTOR_OUTCOME_UNKNOWN',
        captured_http_attempts=None, prior_collector_outcome='UNCONFIRMED', zero_http_reasons=[])
    text = render(base, sources)[0]['text']
    assert '신규 금융 조회 결과 미확정' in text
    assert '신규 금융 HTTP 조회 0회' not in text


def test_lock_blocked_fallback_is_not_reported_as_user_disabled_collection():
    base, sources = fixture()
    sources['collection_report'] = dict(http_count_status='CAPTURED', captured_http_attempts=0,
                                        network_requested=False)
    sources['execution_report'] = dict(skip_reason='SHARED_LEASE_BUSY')
    text = render(base, sources)[0]['text']
    assert '공유 작업 실행 중으로 신규 조회 보류' in text
    assert '신규 조회 미요청' not in text


def test_new_render_does_not_use_observation_received_after_its_actual_freeze_time():
    base, sources = fixture()
    sources['market'] = [dict(obs('DGS10', 9.99, origin='OPENING_HTTP'),
                              recorded_at='2026-12-07T08:32:00-05:00')]
    text = render(base, sources)[0]['text']
    assert '9.99%' not in text
