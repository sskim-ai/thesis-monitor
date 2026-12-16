from copy import deepcopy
import pytest
from app.services.investor_report_data import project_valuation_rows, _separate_provider_lines, _stock_limitations
from app.services.investor_report_html import _valuation
from app.services.investor_report_brief import render_telegram_brief, _market_evidence
from app.services.technical_review_display import _observations,_route_notes,_selected
from tests.test_batch3_conditional_routes import sample
from tests.test_investor_report_bundle import document

def test_new_failure_history_keeps_old_projection():
    env=dict(wave=dict(low=80,low_day='2026-11-13'),last_failure=dict(low=86,low_day='2026-11-05',
             early='2026-11-07',reclaim=dict(day='2026-11-10'),day='2026-11-12',undercut=True,close_lost=False))
    daily=dict(bands=dict(clusters=[]),env=env)
    before=deepcopy(daily)
    assert '이전 파동' not in str(_observations(daily,str,comparative=True))
    lines=' '.join(_observations(daily,str,comparative=True,wave_history=True))
    assert lines.index('86') < lines.index('11-10') < lines.index('장중 하회') < lines.index('잠정 저점 80')
    assert daily==before

def test_wave_below_stop_does_not_rewrite_stop_or_rr():
    review, sc=sample()
    review['frames']['daily']['env']=dict(wave=dict(low=sc['invalidation']-1,low_day='2026-01-14'))
    sc.update(current_rr=None,current_rr_reason='ACTIVE_RESISTANCE_OVERLAP')
    before=deepcopy((review,sc))
    out=str(_selected(review,sc,str,comparative=True,wave_history=True))
    assert '공식 참고선 아래' in out and '저항 구간과 겹쳐' in out
    assert before==(review,sc)

def test_nested_resistances_not_counted_as_separate_obstacles():
    levels=[dict(low=x,high=y,kind='resistance') for x,y in [(102,108),(103,105),(109,111),(115,115)]]
    notes=' '.join(_route_notes(levels,dict(via=[0,1,2],goal=3),dict(first=102,entry=100),
                               lambda z:str(z['low']),str,wave_history=True))
    assert '108' in notes and '109' in notes and '103' not in notes
    levels[1]["high"]=109
    notes=' '.join(_route_notes(levels,dict(via=[0,1,2],goal=3),dict(first=102,entry=100),
                               lambda z:str(z['low']),str,wave_history=True))
    assert '첫 저항 구간 상단 108' in notes and '겹치는 후속 저항 상단 111' in notes

def test_official_and_snapshot_are_separate_even_on_reuse():
    row=dict(valuation_metrics=[dict(metric='PBR',source_kind='OFFICIAL_CURRENT_MULTIPLE',
        provider='sec_edgar',value=3.421,evidence_ref='official')])
    reasons={'valuation_lines':[dict(text='PBR: 7.71배 · Finnhub quarterly snapshot')]}
    r=project_valuation_rows(row,reasons)[1]
    assert r['source_ref']=='official' and r['display']=='3.42배'
    assert '7.71' in r['provider_comparison_display']
    assert _separate_provider_lines([r])==[r]
    html=_valuation({'valuation':[r]})
    assert '공시 기준' in html and '별도 공급자 표시값' in html and '7.71' in html

def test_different_economic_axes_and_same_session_only():
    d=document()
    d['stocks'][0]['axes']['new_buyer']='WAIT'
    d['counts']['new_buyer']={'WAIT':1}
    out=render_telegram_brief(d)
    assert '현재 가격 경제성 지지 · 표본기업' in out and '신규 경제적 매력 · 없음' in out
    data=dict(regime_label='DATA_INSUFFICIENT',indices=[dict(series='SPY',available=True,
        change_pct=-1,observed_date='2026-12-14')])
    assert '하락 1개' in _market_evidence(data,'us','2026-12-14')
    assert _market_evidence(data,'us','2026-12-15') is None

def test_stale_session_does_not_invent_the_cause():
    p=dict(chart_available=False,barriers=[],native_coverage=[
        dict(timeframe='daily',reasons=['daily_last_completed_session_mismatch'],as_of='2026-12-04')])
    out=' '.join(_stock_limitations({},p))
    assert '2026-12-04' in out and 'OHLC' not in out
