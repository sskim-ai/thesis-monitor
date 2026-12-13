"""Display-only layout tests; all rows here are synthetic test inputs."""
from copy import deepcopy
import pytest
from app.services.investor_report_brief import render_telegram_brief, sector_presentation
from app.services.investor_report_html import render_report_html, _display


def doc(market, kind):
    return dict(version='investor-report-v1',market=market,kind=kind,
        completed='2026-12-10',opening_session='2026-12-11', stocks=[],counts={},NO_SEND=True,
        market_data={'base_completed':'2026-12-10','indices':[{'series':'SPY','unit':'usd','value':703.3,'change_pct':-2.96}],
                     'rates':[{'series':'DCOILWTICO','unit':'usd_per_barrel','value':84.21,'change_pct':.75}],
                     'sectors':[]}, original_messages=[{'message_id':'RAW','text':'보존 값 usd / usd_per_barrel'}])


@pytest.mark.parametrize('market,kind',[('kr','regular'),('kr','preopen'),('us','regular'),('us','preopen')])
def test_four_profiles_line_breaks_and_structured_first(market,kind):
    d=doc(market,kind);u='KOSPI' if market=='kr' else 'US';m=d['market_data']
    m['sectors']=[{'universe':u,'top':[{'label':'전기/전자','change_pct':-.48},{'label':'IT 서비스','change_pct':-.58}],
                   'bottom':[{'label':'의료/정밀','change_pct':-6.64}]}]
    m['retained_sector_lines']=[u+' 상대 강세 TOP3 · 오래된 자료: +100.00%']
    before=deepcopy(d);b=render_telegram_brief(d);h=render_report_html(d)
    assert f'{u} TOP3\n전기/전자 -0.48%\nIT 서비스 -0.58%\n\n{u} BOTTOM3\n의료/정밀 -6.64%' in b
    assert '오래된 자료' not in b and '오래된 자료' not in h
    assert h.count('class="v2-barline"')==3
    assert d==before


@pytest.mark.parametrize('market,universe', [('kr','KOSPI'),('us','US')])
def test_retained_preopen_ranks_visualized_without_reordering(market,universe):
    d=doc(market,'preopen');m=d['market_data'];suffix=' (업종 ETF)' if market=='us' else ''
    m['retained_sector_lines']=[f'{universe} 상대 강세 TOP3{suffix} · 전기/전자: -1.55% / IT 서비스: -1.82% / 필수소비재: -1.85%',
      f'{universe} 상대 약세 BOTTOM3{suffix} · 정보기술: -4.38% / 소재: -4.15% / 산업재: -3.38%']
    before=deepcopy(d);h=render_report_html(d);b=render_telegram_brief(d)
    assert h.count('class="v2-barline"')==6
    assert '기준 정규 원문 인용 · 구조화 순위 미포함' in h and '관측 2026-12-10' in h
    assert f'{universe} TOP3\n전기/전자 -1.55%\nIT 서비스 -1.82%\n필수소비재 -1.85%' in b
    assert f'{universe} BOTTOM3\n정보기술 -4.38%\n소재 -4.15%\n산업재 -3.38%' in b
    assert '보존 값 usd / usd_per_barrel' in h
    assert '703.30 USD' in h and '84.21 USD/배럴' in h
    assert d==before


def test_legacy_unrecognized_and_conflicting_ranks_stay_quoted():
    d=doc('kr','preopen');m=d['market_data'];m['retained_sector_lines']=[
      'KOSPI 상대 강세 TOP3 · 종목: +2.00%', 'KOSPI 상대 강세 TOP3 · 다른 종목: +3.00%',
      'KOSDAQ 상대 약세 BOTTOM3 · 자료 미확보']
    groups,unmatched,quote=sector_presentation(m,'kr')
    assert not groups and len(unmatched)==3 and quote
    h=render_report_html(d)
    assert '시각화 미지원 · 보존 업종 원문' in h and 'class="v2-barline"' not in h


def test_retained_flow_table_has_same_date_and_raw_values():
    d=doc('kr','preopen');m=d['market_data'];line='KOSPI 순매수 (KRX·NXT 통합, 2026-12-10) · 외국인 -2,688.00억원 / 기관 +3,026.00억원 / 개인 -9,828.00억원'
    m['retained_flow_lines']=[line];before=deepcopy(d);h=render_report_html(d)
    assert 'class="v2-flow"' in h and '<td class="fall">-2,688.00</td>' in h and '<td class="rise">+3,026.00</td>' in h
    assert '기준 정규 원문 인용 · KRX·NXT 통합 · 2026-12-10' in h and line in h
    assert d==before
    m['retained_flow_lines']=[line.replace('2026-12-10','2026-12-09')]
    assert 'class="v2-flow"' not in render_report_html(d)


@pytest.mark.parametrize('unit,label',[('usd','USD'),('USD','USD'),('usd_per_barrel','USD/배럴'),('USD_per_barrel','USD/배럴'),('usd/share','USD/주')])
def test_currency_display_alias_only(unit,label):
    row={'value':1.25,'unit':unit};before=deepcopy(row)
    assert _display(row)=='1.25 '+label and row==before
