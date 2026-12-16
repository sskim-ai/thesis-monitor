from datetime import timedelta
import httpx
import pytest
from tests.test_preopen_sources import KR_AT, owned, execute, coverage

def run(title, *, periodic=True, seen=False, day='20261128', duplicate=False):
    receipt=day+'000012'
    row=owned('100111',provider='opendart',at=KR_AT-timedelta(days=1),
              previous=[receipt] if seen else [],corp_code='00100111')
    if periodic:
        row['preopen']['event_watermarks']['opendart']['coverage']='PERIODIC_FINANCIAL_FILINGS'
    def respond(request):
        item=dict(corp_code='00100111',rcept_dt=day,rcept_no=receipt,report_nm=title)
        return httpx.Response(200,json=dict(status='000',total_page=1,list=[item]*(2 if duplicate else 1)))
    out=execute('kr',at=KR_AT,rows=[row],handler=respond,opendart_api_key='example')
    assert out['requests']['opendart']==1
    return out['events'].get('100111',[]),coverage(out,ticker='100111',provider='opendart')

@pytest.mark.parametrize('title', ['기타경영사항(배당기준일 안내)','[기재정정]단일판매ㆍ공급계약체결',
    '기업가치 제고계획 이행현황', '주주환원정책','현금ㆍ현물배당 결정','자기주식소각결정'])
def test_uncovered_metadata(title):
    rows,review=run(title,duplicate=True)
    assert len(rows)==1 and rows[0]['incremental']=='UNCONFIRMED'
    assert not rows[0]['document_checked'] and not review['material_change']
    assert review['status']=='PARTIAL' and review['filing_metadata_review']
    if '배당기준일' in title: assert rows[0]['material'] is False
    assert run(title,seen=True)[0]==[] and run(title,periodic=False)[0]==[]

def test_routine_or_old_register():
    assert not run('주주명부폐쇄기간또는기준일설정')[0]
    assert not run('주요주주특정증권등소유상황보고서')[0]
    assert not run('배당기준일 안내',day='20261120')[0]
