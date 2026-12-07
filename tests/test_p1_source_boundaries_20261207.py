"""Offline focus tests. Owner integration is a separate Mac test, not simulated here."""
from datetime import datetime, timedelta, timezone
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import ast
import json

import httpx
import pytest

from app.providers.news import (NaverNewsProvider, GoogleNewsRSSProvider,
    exact_publication_time, publication_instant, search_coverage)
from app.providers.filings import _dart_keywords
from app.services import source_quality_presentation as quality

NOW = datetime(2026,12,7,7,0,9,tzinfo=timezone.utc)
LOWER = NOW - timedelta(days=3)
URL = 'https://example.com/article'


def test_naver_new_request_uses_primary_name_and_full_first_page():
    assert NaverNewsProvider().request_params('066570', search_aliases=['LG전자','LG전자(주)']) == {
        'query':'LG전자','display':100,'start':1,'sort':'date'}


def test_naver_explicit_limit_is_preserved():
    assert NaverNewsProvider(display=10).request_params('066570')['display'] == 10


@pytest.mark.parametrize('items,capped,older,expected', [
    ([],False,True,'NEWS_EMPTY_SEARCH_UNVERIFIED'),
    ([('a',URL,LOWER-timedelta(days=90))],False,True,'NEWS_NO_IN_WINDOW_RESULT_UNVERIFIED'),
    ([('a',URL,NOW-timedelta(minutes=1))],True,True,'NEWS_RESULTS_CAPPED'),
    ([('a',URL,NOW+timedelta(minutes=1))],False,True,'NEWS_AFTER_QUERY_CUTOFF'),
    ([('a',None,NOW)],False,True,'NEWS_TIMESTAMP_OR_LINK_MISSING'),
    ([('a',URL,None)],False,True,'NEWS_TIMESTAMP_OR_LINK_MISSING'),
    ([('a',URL,NOW),('b',URL,LOWER-timedelta(days=1))],True,False,'NEWS_RESULTS_CAPPED'),
])
def test_limited_search(items,capped,older,expected):
    result=search_coverage(items,cutoff=NOW,lower=LOWER,capped=capped,allow_older_boundary=older)
    assert result['status']=='LIMITED' and expected in result['gaps']


def test_naver_observed_boundary_is_bounded_not_universal():
    result=search_coverage([('a',URL,NOW),('b',URL,LOWER)],cutoff=NOW,lower=LOWER,capped=True,allow_older_boundary=True)
    assert result['status']=='BOUNDED_SEARCH_OBSERVED' and not result['gaps']


def test_precise_publication_future_and_same_instant_offsets():
    records=[dict(title='x',url=URL,published='Mon, 07 Dec 2026 16:02:00 +0900')]
    assert exact_publication_time(records,'x',URL)>NOW
    records.append(dict(title='x',url=URL,published='Mon, 07 Dec 2026 07:02:00 +0000'))
    assert exact_publication_time(records,'x',URL)>NOW
    records.append(dict(title='x',url=URL,published='Mon, 07 Dec 2026 07:00:00 +0000'))
    assert exact_publication_time(records,'x',URL) is None


@pytest.mark.parametrize('stamp',[None,'invalid','Mon, 07 Dec 2026 16:00:00'])
def test_bad_or_naive_publication(stamp):
    assert publication_instant(stamp) is None


def test_naver_missing_link_is_not_promoted_from_provider_fallback():
    adapter=NaverNewsProvider(as_of=NOW.date())
    response=httpx.Response(200,json={'total':1,'items':[{'title':'x','pubDate':'Mon, 07 Dec 2026 16:00:00 +0900'}]})
    rows=adapter.parse_response(response,ticker='066570')
    assert rows and exact_publication_time(adapter.last_publications,rows[0].title,rows[0].url) is None


def test_google_retains_capped_signal():
    adapter=GoogleNewsRSSProvider(max_items=1,as_of=NOW.date())
    response=httpx.Response(200,request=httpx.Request('GET','https://news.google.com/rss/search'),text='''<rss><channel><item><title>a</title><link>https://example.com/a</link><pubDate>Mon, 07 Dec 2026 07:00:00 +0000</pubDate></item><item><title>b</title><link>https://example.com/b</link><pubDate>Tue, 01 Dec 2026 07:00:00 +0000</pubDate></item></channel></rss>''')
    assert len(adapter.parse_response(response,ticker='AAPL'))==1
    assert adapter.last_results_capped is True and len(adapter.last_publications)==2


@pytest.mark.parametrize('title,tag',[
    ('타법인주식및출자증권취득결정','capital_allocation'),
    ('타법인 주식 및 출자증권 처분결정','capital_allocation'),
    ('영업양도결정','business_restructuring'),
    ('회사분할결정','business_restructuring'),
    ('생산중단','production_change'),
    ('신규시설투자결정','facility_investment'),
    ('자기주식소각결정','treasury_stock'),
])
def test_dart_candidate_category(title,tag):
    assert tag in _dart_keywords(title)


def test_dart_ordinary_periodic_title_not_promoted():
    assert 'capital_allocation' not in _dart_keywords('분기보고서 (2026.09)')


def _context():
    return dict(ticker='066570',source_generation='fixture',native_technical_context={'periods':{'monthly':{
        'status':'AVAILABLE','as_of':'2026-11-30','source_hash':'fixture','completed_row_count':299,
        'calculation_row_count':300,'indicators':{'RSI14':57.,'BB_300_3.33_MID':None},
        'evidence_refs':{'RSI14':'x'},'indicator_quality':{'RSI14':'PROVIDER_NATIVE','BB_300_3.33_MID':'UNAVAILABLE_PROVIDER_NULL_OR_MISSING'}}}})


def test_quality_v1_preserved_v2_partial_report_and_hash():
    context=_context(); old=quality.project(context)
    assert quality.limitation_periods(old)==[] and quality.presentation_lines(old)==[]
    context['source_quality_context']=old
    assert quality.verify(context)==old
    quality.attach(context); new=quality.verify(context)
    assert new['contract']==quality.CONTRACT_V3 and len(quality.limitation_periods(new))==1
    assert 'BB_300_3.33_MID' in '\n'.join(quality.presentation_lines(new))
    assert '완료봉 299개' in '\n'.join(quality.presentation_lines(new))
    quality.verify_projection(new,ticker='066570')
    context['native_technical_context']['periods']['monthly']['indicators']['RSI14']=99
    with pytest.raises(ValueError,match='source_quality_context_changed'):
        quality.verify(context)


def test_quality_invalid_period_retains_old_protection():
    context=_context(); row=context['native_technical_context']['periods']['monthly'];row.update(status='INVALID',evidence_refs={},reasons=['NATIVE_INDICATOR_SOURCE_ROWS_INVALID'])
    quality.attach(context)
    text='\n'.join(quality.presentation_lines(quality.verify(context)))
    assert '원본 가격 자료의 오류' in text


def _isolated_plan_profile():
    # Isolate exact function and constant assignments, not the unavailable owner.
    source=Path(__file__).resolve().parents[1]/'app/services/selected_source_plan.py'
    tree=ast.parse(source.read_text())
    nodes=[n for n in tree.body if (isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id in {'COUNTS','CURRENT_COUNTS'} for t in n.targets)) or (isinstance(n,ast.FunctionDef) and n.name=='selected_count_profile')]
    namespace={};exec(compile(ast.Module(body=nodes,type_ignores=[]),str(source),'exec'),namespace)
    return namespace


def test_count_profiles_are_uniform_and_old_seal_shape_supported():
    n=_isolated_plan_profile();f=n['selected_count_profile'];old=n['COUNTS'];new=n['CURRENT_COUNTS']
    assert new['adjusted_monthly']==306 and old['adjusted_monthly']==300
    def rows(profile):return [SimpleNamespace(role=k,count=v) for k,v in profile.items()]
    assert f(rows(old)) and f(rows(new))
    assert not f(rows(old)+rows(new))
    assert not f(rows({**new,'adjusted_monthly':305}))


def _isolated_eps_projection():
    path=Path(__file__).resolve().parents[1]/'app/services/new_buyer_input_owner.py'
    tree=ast.parse(path.read_text()); node=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='_filing_eps_observations')
    ns={'deepcopy':deepcopy};exec(compile(ast.Module(body=[node],type_ignores=[]),str(path),'exec'),ns)
    return ns[node.name]


def _eps_proof():
    obs=[]
    for role,year,values in [('current',2026,[3698,11953]),('prior',2025,[2138,9931])]:
        for month,kind,value in [(7,'QUARTER',values[0]),(1,'INTERIM_CUMULATIVE',values[1])]:
            obs.append(dict(metric='basic_eps',subject_class='ORDINARY',statement_basis='CFS',profit_scope='TOTAL',role=role,period_type=kind,period_start=f'{year}-{month:02d}-01',period_end=f'{year}-09-30',value=value,publication_date='2026-11-16',accession='fixture',occurrence_id=f'{year}:{month}',xml_sha256='fixture',xml_unit_confirmed=True,currency='KRW',unit='KRW/shares',unit_scale=1))
    return dict(observations=obs,annual_references=[],qualified=False,value=None)


def test_dart_eps_both_same_period_pairs_without_denominator_promotion():
    p=_eps_proof();before=deepcopy(p);result=_isolated_eps_projection()(p)
    assert [(r['period_type'],r['role'],r['value']) for r in result]==[
        ('QUARTER','current',3698),('QUARTER','prior',2138),('INTERIM_CUMULATIVE','current',11953),('INTERIM_CUMULATIVE','prior',9931)]
    assert p==before and p['qualified'] is False and p['value'] is None


def test_eps_disagreed_same_period_not_accepted_and_wrong_scope_excluded():
    p=_eps_proof();p['observations'].extend([{**p['observations'][0],'value':9999,'occurrence_id':'conflict'},
        {**p['observations'][1],'subject_class':'PREFERRED','value':5555,'occurrence_id':'preferred'}])
    result=_isolated_eps_projection()(p)
    assert [r['value'] for r in result]==[11953,9931]


def test_eps_no_cross_method_or_different_accession_prior():
    p=_eps_proof();p['observations'][2]['metric']='diluted_eps';p['observations'][3]['accession']='old'
    assert [r['value'] for r in _isolated_eps_projection()(p)]==[3698,11953]
