from copy import deepcopy
import pytest
from app.services.investor_report_data import build_report_document, compare_previous_regular, _stock_limitations
from app.services.investor_report_brief import render_telegram_brief
from app.services.investor_report_html import render_report_html


def fixture(market,kind):
    def r(series, value=100, **kw):
        return dict(series=series, label=series, value=value, unit='index', change_pct=-1.0, observed_date='2026-12-11', **kw)
    return dict(version='investor-report-v1',market=market,kind=kind,completed='2026-12-11',opening_session='2026-12-14',generation='g',NO_SEND=True,
        market_data=dict(indices=[r('SPY'),r('QQQ'),r('KOSPI'),r('KOSDAQ')],auxiliary=[r('RSP'),r('SOXX')],
            night_futures=[r('KRX_KOSPI200_NIGHT_FUT',700,scope='OPENING_SELECTED_OBSERVATION',report_observation_state='COMPLETED_NIGHT',session_start_at='2026-12-11T09:00:00+00:00',session_end_at='2026-12-11T21:00:00+00:00',comparison_note='동일 계약 직전 야간 종가 대비'),r('KRX_KOSDAQ150_NIGHT_FUT',800,scope='REGULAR_BASE_OBSERVATION',report_observation_state='COMPLETED_NIGHT')],
            opening_futures=[r('US_TEST',555,market='us',scope='OPENING_SELECTED_OBSERVATION',report_observation_state='CURRENT_FIXED_CONTRACT_TRADE',observation_timestamp='2026-12-14T08:32:00-05:00'),r('UNKNOWN_TEST',777,scope='OPENING_SELECTED_OBSERVATION',report_observation_state='CURRENT_FIXED_CONTRACT_TRADE')],
            fx=[r('USDKRW',1300)],rates=[r('DGS10',4.93),r('KR_GOVT_3Y',3.628),r('BAMLH0A0HYM2',3.65),r('DCOILWTICO',84.21)],
            sectors=[dict(universe='KOSPI',top=[r('KR_TOP')],bottom=[r('KR_BOTTOM')]),dict(universe='US',top=[r('US_TOP')],bottom=[r('US_BOTTOM')])],flows=[]),
        stocks=[],counts={},original_messages=[dict(message_id='MARKET',text='보존 원문 <tag>')])

@pytest.mark.parametrize('market,kind',[('kr','regular'),('kr','preopen'),('us','regular'),('us','preopen')])
def test_four_profiles(market,kind):
    doc=fixture(market,kind);before=deepcopy(doc)
    brief=render_telegram_brief(doc);html=render_report_html(doc); top=html.split('<section id="decision">')[0]
    assert doc==before
    assert ('[국내 야간선물]' in brief)==(market=='kr' and kind=='preopen')
    assert ('[미국 장전 선물]' in brief)==(market=='us' and kind=='preopen')
    assert ('국내 야간선물 <small>선택된' in top)==(market=='kr' and kind=='preopen')
    assert 'UNKNOWN_TEST' not in brief
    assert '보존 원문 &lt;tag&gt;' in html
    assert 'KRX_KOSDAQ150_NIGHT_FUT' in html  # retained reference remains in detail
    if market=='kr' and kind=='preopen':
        assert brief.index('[미국 완료장 ETF]')<brief.index('[국내 야간선물]')<brief.index('[한국 직전 완료장]')
        assert '2026-12-11 18:00–2026-12-12 06:00 KST' in brief
        assert '코스닥150 · 적격 야간선물 자료 미확보' in brief
    if market=='us' and kind=='preopen':
        assert 'US_TEST' in brief and 'KRX_KOSPI200_NIGHT_FUT' not in brief
    if market=='kr' and kind=='regular':
        assert '3.628' in brief and 'DGS10' not in brief
    assert ('[오늘의 투자 대응]' in brief)==(kind=='preopen')
    assert ('[주요 판단 변경]' in brief)==(kind=='regular')


def test_missing_and_synthetic_futures_not_promoted():
    d=fixture('kr','preopen');d['market_data']['night_futures'][0]['evidence_class']='SYNTHETIC'
    assert 'KRX_KOSPI200_NIGHT_FUT' not in render_telegram_brief(d)
    d=fixture('us','preopen');d['market_data']['opening_futures'][0]['evidence_class']='SYNTHETIC'
    assert '적격 미국 장전 선물 미확보' in render_telegram_brief(d)


def test_predecessor_only_verified_identity_and_exact_date():
    d=fixture('kr','regular');p=deepcopy(d);p.update(completed='2026-12-10',generation='old')
    stock=dict(ticker='005930',security_id='same',status='COMPLETE',name='삼성전자',axes=dict(overall='BUY',valuation='SUPPORTIVE',new_buyer='WAIT',entry='WAIT',holder='HOLD'))
    d['stocks']=[stock];p['stocks']=[deepcopy(stock)];p['stocks'][0]['axes']['new_buyer']='ATTRACTIVE'
    v=compare_previous_regular(d,p,'2026-12-10');assert v['status']=='COMPARED' and v['compared']==1 and 'ATTRACTIVE → WAIT' in v['lines'][0]
    assert compare_previous_regular(d,p,'2026-12-09')['status']=='UNAVAILABLE'
    p['stocks'][0]['security_id']='different';assert compare_previous_regular(d,p,'2026-12-10')['status']=='UNAVAILABLE'


def test_obstacle_render_is_text_only_and_metric_basis_distinct():
    limits=_stock_limitations(dict(status='COMPLETE',current_obstacle=dict(text='저항 중첩',source_hashes=['abc'])),dict(chart_available=True,native_coverage=[],barriers=[]))
    assert limits==['저항 중첩']
    d=fixture('kr','regular');d['stocks']=[dict(ticker='1',name='표본',axes={},status='COMPLETE',prices={},valuation=[dict(label='PER',value=9.33,unit='배',price_basis='OFFICIAL_CURRENT_MULTIPLE',display='PER: 9.28배 · Kiwoom snapshot')])]
    html=render_report_html(d);assert '공시 기준 PER' in html and '별도 공급자 표시값 · PER: 9.28배' in html


def test_opening_legacy_events_are_quoted_not_new_facts():
    messages=[{'message_id':'SUMMARY_KR','text':'[공시·뉴스 확인 사항]\n공시 접수 · 신규 여부 확인 필요\n\n[오늘 할 일]\n장전 실제 가격 미확보','NO_SEND':True}]
    d=build_report_document(messages,report_context={'market':'kr','kind':'preopen'})
    assert 'opening_changes' not in d and not d['opening_capture_present']
    assert d['retained_opening_changes']==['공시 접수 · 신규 여부 확인 필요']
    assert '보존 장전 원문 인용' in render_telegram_brief(d)
    assert '신규 여부 확인 필요' in render_report_html(d)


def test_opening_owner_capture_preferred_to_legacy_text():
    messages=[{'message_id':'SUMMARY_KR','text':'[공시·뉴스 확인 사항]\n이전 문구','report_opening_summary':{'changes':['새 수락 문구']},'NO_SEND':True}]
    d=build_report_document(messages,report_context={'market':'kr','kind':'preopen'})
    assert d['opening_changes']==['새 수락 문구'] and 'retained_opening_changes' not in d
    assert '새 수락 문구' in render_telegram_brief(d)


def test_missing_old_valuation_not_counted_as_changed():
    d=fixture('kr','regular'); p=deepcopy(d);p.update(completed='2026-12-10',generation='old')
    s=dict(ticker='005930',security_id='same',status='COMPLETE',name='삼성전자',axes=dict(overall='BUY',valuation='SUPPORTIVE',new_buyer='WAIT',entry='WAIT',holder='HOLD'))
    d['stocks']=[s];p['stocks']=[deepcopy(s)];p['stocks'][0]['axes']['valuation']='UNRESOLVED';p['stocks'][0]['axis_available']={'valuation':False}
    result=compare_previous_regular(d,p,'2026-12-10');assert result['compared']==1 and result['lines']==[] and result['skipped_axes']=={'valuation':1}
