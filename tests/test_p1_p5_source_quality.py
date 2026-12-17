"""Changed boundaries; mocked transport and deliberately synthetic inputs only."""
import asyncio
from copy import deepcopy
from datetime import date, datetime, timezone
from decimal import Decimal
from io import BytesIO
import json
from zipfile import ZipFile

import httpx
import pytest

from scripts.kr8_kis_integration import _kis_observation_day
from scripts import kis_no_estimate_owner as avail
from scripts import newbuyer_fper_prerequisite_scope as scope
from scripts.kis_current_fy1_owner import current_fper
from scripts.kis_eps_wire_calibration import sealed
from scripts.kis_fy1_semantic_owner import SemanticGap
from tests.test_kis_output3_protocol_owner import fixture, protocol, qualify, ev
from tests.test_kis_no_estimate_owner import inputs, payload
from tests import test_sec_ttm_primary_slots as sec
from tests.test_dart_report_acquisition import CURRENT, AMENDED, archive
from tests.test_r9_rev11_response_slots import CONFIG, OWNER, financial, run_slots
from app.services.bounded_financial_acquisition import collect, make_plan, sec_selection, sec_ttm_selection
from app.services.bounded_financial_projection import verify_capture, reported_filing_context
from app.services.filing_per_share import _primary_listed_shares
from app.services.sealed_financial_reader import SealedFinancialReader
from app.services.sealed_financial_slots import financial_slots
from app.services.unified_snapshot_contract import digest


def test_kis_kst_rollover():
    assert _kis_observation_day('2026-12-17T14:59:59+00:00') == date(2026,12,17)
    assert _kis_observation_day('2026-12-17T15:00:00+00:00') == date(2026,12,18)


@pytest.mark.parametrize('mutation,state', [('future','UNAVAILABLE_ESTDATE_OR_RETRIEVAL_TIME'),
                                           ('wire','UNAVAILABLE_WIRE_VALUE')])
def test_verified_kis_field_rejection_is_local_not_source_waiver(mutation, state):
    f = fixture()
    cal = protocol(f)
    c = f['codes'][0]
    r = f['sources'][c].payload()
    r.update(output2=[], msg_cd='MCA00000', msg1='normal response')
    if mutation == 'future':
        r['output1']['estdate'] = '20240703'
    else:
        r['output3'][1]['data4'] = ''
    i = inputs(c)
    body = {k:v for k,v in i['plan'].items() if k!='receipt_sha256'}
    body['as_of']='2024-07-01T15:00:00+00:00'
    i['plan']=sealed(body)
    i['request'].update(plan_sha256=i['plan']['receipt_sha256'], started_at='2024-07-01T15:59:59+00:00')
    i['receipt'].update(request=deepcopy(i['request']), ended_at='2024-07-01T16:00:00+00:00')
    payload(i, lambda p: (p.clear(), p.update(r)))
    from scripts.kis_fy1_semantic_owner import Evidence
    f['sources'][c]=Evidence(i['raw'],i['receipt']['raw_sha256'])
    # Use the actual production protocol and the retrieval day (2024-07-02 KST).
    from scripts.kis_output3_protocol_owner import qualify as owner
    row=owner(c,f['sources'][c],f['identities'][c],f['inventories'][c],'11111111',
        date(2024,7,2),f['docs'],list(f['sources'].values()),cal,i['receipt']['ended_at'],
        date(2024,7,2),stage_a=False)
    eps=row['eps']
    assert eps['state']==state and eps['value'] is None
    assert row['provider_per']['value'] is None
    i['unusable_eps']=eps
    a=avail.assess(**i)
    assert a['field_decision']=='ESTIMATE_FIELD_UNUSABLE_AT_RETRIEVAL' and a['owner_complete']
    assert not a['source_failure'] and a['blocks_metric_value_use']
    s=scope.prerequisite_scope(a,evidence_inputs=i,old_eps=eps,old_fper=current_fper(eps,None,None))
    assert s
    bad=deepcopy(i)
    proof=bad['unusable_eps']['field_rejection']
    bad['unusable_eps']['field_rejection']=sealed({**{k:v for k,v in proof.items() if k!='receipt_sha256'},'row_index':3})
    assert not avail.assess(**bad)['owner_complete']
    bad=deepcopy(i)
    bad['receipt']['http_status']=403
    assert avail.assess(**bad)['source_failure']


def test_dynamic_sec_slots_reuse_exact_ttm_and_annual_fallback():
    p=sec.policy((),sec_ttm_slot_cap=3)
    d,f=sec.responses()
    selected=sec_selection(d,p)
    assert [r['accessionNumber'] for r in sec_ttm_selection(d,f,p,selected)]==sec.EXTRA
    assert p['maximum_logical_requests']==7
    # A 10-K annual fact is not a fourth quarter. It can only nominate its own primary.
    sec.shares(f)[1]['start']='2025-01-01'
    assert [r['accessionNumber'] for r in sec_ttm_selection(d,f,p,selected)]==[sec.EXTRA[0]]
    f['cik']='wrong'
    assert not sec_ttm_selection(d,f,p,selected)


def test_dynamic_sec_sealed_transport_and_exact_authority(tmp_path,monkeypatch):
    old=sec.policy
    monkeypatch.setattr(sec,'policy',lambda *a,**k:old((),sec_ttm_slot_cap=3))
    sec.test_sealed_ttm_owner_chain_preserves_business_and_split_proof(tmp_path,'complete',7)


def test_rounded_common_share_observation_not_exact():
    security=dict(ticker='FIXTURE',canonical_security_id='security',cik='123',
        issuer_type='domestic_us',security_type='common_stock',exchange='NASDAQ',
        identity_provider='sec_official_identity',identity_quality='verified')
    p=dict(ticker='FIXTURE',issuer='123',security=security,identity_sha256=digest(security),sec_ttm_slot_cap=3)
    f=dict(reportDate='2026-09-30',filingDate='2026-11-06',accessionNumber=sec.ACCS[4])
    equity={'c':dict(TradingSymbol='FIXTURE',Security12bTitle='Common Stock',SecurityExchangeName='NASDAQ')}
    dims=((('http://fasb.org/us-gaap/2025','StatementClassOfStockAxis'),
           ('http://fasb.org/us-gaap/2025','CommonStockMember')),)
    rows=[dict(value=Decimal('24063000000'),is_instant=True,dims=(('axis','member'),),
        cell='i1',decimals='-6',dimension_qnames=dims,book_context=('b',),context_id='c1',ordinal=1)]
    kwargs=dict(filing=f,equity=equity,target=['c'],multi=False,primary_hash='a'*64)
    r=_primary_listed_shares(rows,plan=p,**kwargs)
    assert r and r['rounded_observation_only'] and r['reported_decimals']=='-6'
    assert _primary_listed_shares(rows,plan={k:v for k,v in p.items() if k!='sec_ttm_slot_cap'},**kwargs) is None
    assert _primary_listed_shares(rows,plan=p,**{**kwargs,'multi':True}) is None


@pytest.mark.parametrize('index_ok',[True,False,"quota"])
def test_capital_list_and_distinct_optional_originals(tmp_path,index_ok):
    p=make_plan(financial('kr')['security'],market='kr',cutoff=datetime(2026,11,28,tzinfo=timezone.utc),
                run_id='fresh-1',maximum_retries_per_request=0,dart_business_report=True,
                dart_capital_disclosures=True)
    slots=financial_slots(p,owner='test-owner',owner_sha256=OWNER,config_sha256=CONFIG)
    dispatcher=run_slots(tmp_path,slots)
    calls=[]
    capital=[('20261125000001','기업가치 제고 계획'),('20261124000001','자기주식 소각 결정'),
             ('20261123000001','기업가치 제고 계획'),('20261122000001','주식취득결정')]
    def row(no,title):
        return dict(corp_code=p['issuer'],stock_code=p['ticker'],corp_name='회사',rcept_no=no,
                    report_nm=title,rcept_dt=no[:8])
    def wire(request):
        calls.append((request.url.path,dict(request.url.params)))
        if request.url.path.endswith('/list.json'):
            if 'pblntf_ty' in request.url.params:
                return httpx.Response(200,json=dict(status='000',list=[row(CURRENT,'분기보고서 (2026.09)')],total_page=1))
            if index_ok == 'quota':
                return httpx.Response(200,json={'status':'020'})
            if not index_ok:
                return httpx.Response(404)
            return httpx.Response(200,json=dict(status='000',page_no=1,total_page=2,list=[row(*x) for x in capital]))
        if request.url.path.endswith('/fnlttSinglAcntAll.json'):
            return httpx.Response(200,json=dict(status='013',list=[]))
        no=request.url.params['rcept_no']
        if no==CURRENT:
            return httpx.Response(404)
        if no==capital[1][0]:
            return httpx.Response(404)
        assert no==capital[0][0]
        b=BytesIO()
        with ZipFile(b,'w') as z:
            z.writestr(no+'.xml',f'<DOCUMENT><DOCUMENT-NAME>수시공시</DOCUMENT-NAME><COMPANY-NAME AREGCIK="{p["issuer"]}">회사</COMPANY-NAME><BODY><P>기업가치 제고 계획에 따라 자본효율 개선을 추진합니다.</P></BODY></DOCUMENT>')
        return httpx.Response(200,content=b.getvalue())
    reader=SealedFinancialReader(p,tmp_path/'owner',dispatcher=dispatcher,
        transport=httpx.MockTransport(wire),api_key='PLAN_CREDENTIAL')
    if index_ok == 'quota':
        from app.services.bounded_financial_acquisition import SystemicStop
        with pytest.raises(SystemicStop):
            asyncio.run(collect(reader))
        assert len(calls)==5
        return
    acq=asyncio.run(collect(reader))
    verify_capture(p,acq,reader.output,reader.receipts)
    result=reported_filing_context(p,acq,reader.output,reader.receipts)
    rows=[r['observation'] for r in result if r['observation'].get('source_document_type')=='CAPITAL_DISCLOSURE']
    assert len(calls)==(7 if index_ok else 5)
    if index_ok:
        assert [r['source_document_id'] for r in rows]==[x[0] for x in capital[:2]]
        assert rows[0]['disclosure_body_verified'] and not rows[1]['disclosure_body_verified']
        assert rows[0]['classification']=='MANAGEMENT_OUTLOOK_OR_ESTIMATE'
        assert rows[1]['classification']=='DISCLOSURE_LIMIT'
        assert all(r['disclosure_scope']=='FIRST_PAGE_ONLY' for r in rows)
        from app.services.canonical_monitoring_input import filing_observations
        from app.services.detailed_stock_message_v2 import _cited_filing_rows
        projection={'fixture':True}
        stock={'ticker':p['ticker'],'reported_filing_context':result}
        view=dict(ticker=p['ticker'], projection=projection, packet={'stocks':[stock]},
            selected_financial_owner=dict(owner_type='direct_opendart',monitored_security=p['ticker'],
                selected_projection_sha256=digest(projection),issuer_identity=p['issuer']),
            valuation_view={'security_id':p['security']['canonical_security_id']})
        core=filing_observations(view)
        assert len([r for r in core if r['observation'].get('disclosure_scope')])==2
        rendered=_cited_filing_rows({'economic_context':{'observations':core}},
            {'valuation_context':{}},{'packet':{'stocks':[stock]}})
        lines=[r.text for r in rendered]
        assert any('수시공시 원문 참고' in x and '기업가치 제고' in x for x in lines)
        assert any('수시공시 제목만 확인' in x and '내용 및 실제 이행 미확인' in x for x in lines)

        bad=deepcopy(acq)
        bad['dart_capital_disclosures']['selected'][0]['report_name']='changed'
        with pytest.raises(ValueError,match='capital_disclosure_selection_replay_mismatch'):
            verify_capture(p,bad,reader.output,reader.receipts)
    else:
        assert rows==[]


@pytest.mark.parametrize('capital_status',[404,429])
def test_capital_index_physical_budget_and_stop(tmp_path,monkeypatch,capital_status):
    from app.services.selected_source_plan import compile_selected_plan
    from app.services.campaign_runtime_cap import RuntimeCap
    from app.services.selected_source_dispatch import SelectedSourceDispatcher
    from app.services.bounded_financial_acquisition import SystemicStop
    from tests import test_regular_plan_http_budget as reg
    original=reg.compile_market
    def compile_market(*a,**kw):
        _,args,kis=original(*a,**kw)
        args=dict(args,dart_capital_disclosures=True)
        return compile_selected_plan(compiler_args=args,kis_plan=kis),args,kis
    monkeypatch.setattr(reg,'compile_market',compile_market)
    ledger,plan,kis,budget=reg.regular_campaign(tmp_path,'kr',dart_report=True)
    ledger.bind_source_plan('kr',plan,kis_plan=kis)
    binding=ledger.worker_binding()
    run=object.__new__(SelectedSourceDispatcher)
    run.plan,run.run_ledger=plan,ledger
    run.admission={'SYNTHETIC_ONLY':True}
    run._require_current=lambda:None
    run._initialize(root=tmp_path/'dispatch',secrets=('PLAN_CREDENTIAL',))
    cap=next(d for d in plan.descriptors if d.endpoint_operation=='dart_capital_discovery')
    desc=next(d for d in plan.descriptors if d.response_binding and d.response_binding.kind=='DART_CAPITAL_REPORT')
    policy=json.loads(desc.response_binding.policy_json)
    assert len([d for d in plan.descriptors if ':capital' in d.logical_request_id])==3
    calls=[]
    async def send(req):
        calls.append(req.url.path)
        if req.url.path.endswith('list.json'):
            if 'pblntf_ty' not in req.url.params:
                return httpx.Response(capital_status)
            return httpx.Response(200,json={'status':'000','total_page':1,'list':[
                {'corp_code':policy['issuer'],'stock_code':cap.subject,'report_nm':'반기보고서 (2026.06)',
                 'rcept_no':'20260814000001','rcept_dt':'20260814'}]})
        if req.url.path.endswith('fnlttSinglAcntAll.json'):
            return httpx.Response(200,json={'status':'013'})
        return httpx.Response(404)
    reader=SealedFinancialReader(policy,tmp_path/'native',dispatcher=run,
        transport=httpx.MockTransport(send),api_key='PLAN_CREDENTIAL')
    if capital_status==404:
        acq=asyncio.run(collect(reader))
        verify_capture(policy,acq,reader.output,reader.receipts)
        assert len(acq['documents'])==2 and acq['dart_capital_disclosures']['index_scope']=='INDEX_UNAVAILABLE'
        assert not RuntimeCap(binding).state()['first_external_failure']
        assert ledger.state()['state']!='STOPPED_NO_SEND'
    else:
        with pytest.raises((SystemicStop,ValueError)):
            asyncio.run(collect(reader))
        assert RuntimeCap(binding).state()['first_external_failure'] or ledger.state()['state']=='STOPPED_NO_SEND'
    assert len(calls)==5 and RuntimeCap(binding).state()['total']==5


def test_rejected_eps_does_not_block_other_valuation_owners(tmp_path):
    from dataclasses import replace
    from tests.test_newbuyer_b2_v2_coverage import source, compose
    owner=source(tmp_path,ticker='005930',empty=True)
    i=owner.availability_inputs
    end=i['receipt']['ended_at']
    day=_kis_observation_day(end)
    rows=[{f'data{n}':str(n) for n in range(1,6)} for _ in range(8)]
    rows[1]['data4']=''
    periods=[f'{day.year-3+n}.12'+('E' if n>=3 else '') for n in range(5)]
    def change(p):
        p.update(output1=dict(sht_cd='A005930',estdate=day.strftime('%Y%m%d')),output3=rows,
                 output4=[{'dt':v} for v in periods])
    payload(i,change)
    proof=sealed(dict(metric='EPS',estimate_sha256=i['receipt']['raw_sha256'],query_time=end,
        security_code='005930',row_index=1,column=4,period=periods[3],
        estdate_raw=day.strftime('%Y%m%d'),raw='',observation_day=day.isoformat(),protocol_sha256='a'*64))
    eps=dict(state='UNAVAILABLE_WIRE_VALUE',value=None,field_rejection=proof)
    row=dict(owner.kis_row,eps=eps,provider_per=dict(state='UNAVAILABLE_EPS_PREREQUISITE',value=None),
             current_fper=current_fper(eps,None,None))
    outcome=compose(replace(owner,kis_row=row,kis_corpus_sha256=digest(row)))
    assert outcome['coverage']['coverage_complete']
    states={r['metric']:r['state'] for r in outcome['resolutions']['005930']['metrics']}
    assert states['PER']=='USABLE' and states['CURRENT_FY1_FPER']=='UNUSABLE_TYPED_DENIAL'


def test_dynamic_sec_primary_404_is_budgeted_and_not_global_stop(tmp_path,monkeypatch):
    from app.services.selected_source_plan import compile_selected_plan, build_stock_plan
    from app.services.unified_stock_event_input import make_read
    from app.services.campaign_runtime_cap import RuntimeCap
    from app.services.selected_source_dispatch import SelectedSourceDispatcher
    from tests import test_regular_plan_http_budget as reg
    from tests.test_c22ab_selected_source import COUNTS
    original=reg.compile_market
    ledger_class=reg.SelectedRunLedger
    def compile_market(market,ticker):
        _,args,kis=original(market,ticker)
        security=dict(args['identities'][ticker],security_type='common_stock',cik='123')
        st=args['stock']
        stock=build_stock_plan(market=market,identities={ticker:security},at=st.frozen_at,
            generation=st.run_id,code_sha=st.implementation_sha,counts=COUNTS)
        args=dict(args,stock=stock,identities={ticker:security},sec_ttm_auto=True,
            news_reads=[make_read(security=security,market=market,run_id=stock.run_id,
                lookback_days=3,security_records=[security])])
        return compile_selected_plan(compiler_args=args,kis_plan=kis),args,kis
    def ledger(**kw):
        kw['runtime_cap']['endpoints']['sec_edgar']=[
            dict(methods=['GET'],host='data.sec.gov',prefix='/submissions/',endpoint='SEC_SUBMISSIONS'),
            dict(methods=['GET'],host='data.sec.gov',prefix='/api/xbrl/companyfacts/',endpoint='SEC_FACTS'),
            dict(methods=['GET'],host='www.sec.gov',prefix='/Archives/edgar/data/',endpoint='SEC_ARCHIVE')]
        return ledger_class(**kw)
    monkeypatch.setattr(reg,'compile_market',compile_market)
    monkeypatch.setattr(reg,'SelectedRunLedger',ledger)
    l,plan,kis,budget=reg.regular_campaign(tmp_path,'us')
    l.bind_source_plan('us',plan,kis_plan=kis)
    binding=l.worker_binding()
    run=object.__new__(SelectedSourceDispatcher)
    run.plan,run.run_ledger=plan,l
    run.admission={'SYNTHETIC_ONLY':True}
    run._require_current=lambda:None
    run._initialize(root=tmp_path/'dispatch',secrets=('PLAN_CREDENTIAL',))
    extras=[d for d in plan.descriptors if d.response_binding and d.response_binding.kind=='SEC_TTM_PRIMARY']
    assert len(extras)==3 and all(not d.mandatory for d in extras)
    policy=json.loads(extras[0].response_binding.policy_json)
    d,f=sec.responses()
    calls=[]
    async def send(req):
        calls.append(req.url.path)
        if '/submissions/' in req.url.path:
            return httpx.Response(200,json=d)
        if '/companyfacts/' in req.url.path:
            return httpx.Response(200,json=f)
        acc=req.url.path.rsplit('/',1)[1].removesuffix('.htm')
        if acc==sec.EXTRA[0]:
            return httpx.Response(404)
        start,end,_,_=sec.PERIODS[sec.ACCS.index(acc)]
        return httpx.Response(200,content=sec.ixbrl(start,end))
    reader=SealedFinancialReader(policy,tmp_path/'native',dispatcher=run,
        transport=httpx.MockTransport(send),user_agent='PLAN_CREDENTIAL')
    acq=asyncio.run(collect(reader))
    verify_capture(policy,acq,reader.output,reader.receipts)
    assert len(acq['documents'])==2 and len(acq['ttm_documents'])==2
    state=RuntimeCap(binding).state()
    assert state['total']==7 and not state['first_external_failure'] and not state['stopped_providers']
    assert l.state()['state']!='STOPPED_NO_SEND'


def test_annual_and_rounded_book_observations_reach_model_without_method_authority():
    from app.services.canonical_monitoring_input import reported_per_share_observations
    from app.services.new_buyer_input_owner import official_price_diagnostics
    from app.services.new_buyer_request_owner import economic_price_diagnostics
    def eps(start,end,role,ref,acc='current'):
        return dict(metric='diluted_eps',value=2,period_start=start,period_end=end,role=role,
            publication_date='2026-11-06',accession=acc,occurrence_id=ref,context_id='c',
            primary_sha256='a'*64,unit='USD/shares',currency='USD')
    rows=[eps('2026-07-01','2026-09-30','QUARTER','cq'),
          eps('2025-07-01','2025-09-30','QUARTER','pq'),
          eps('2026-01-01','2026-09-30','INTERIM_CUMULATIVE','cy'),
          eps('2025-01-01','2025-09-30','INTERIM_CUMULATIVE','py'),
          eps('2025-01-01','2025-12-31','ANNUAL','fy','annual')]
    proof=dict(qualified=False,value=None,observations=rows,additional_primary_context=True)
    book=dict(metric='common_shares_outstanding',value=24063000000,unit='shares',
        period_end='2026-09-30',publication_date='2026-11-06',accession='current',
        occurrence_id='rounded-shares',primary_sha256='b'*64,context_id='c',
        rounded_observation_only=True,reported_decimals='-6')
    valuation=dict(official_per_share={'PER':proof,'PBR':dict(qualified=False,value=None,
        reasons=['ROUNDED_CLASS_SHARE_COUNT_OBSERVATION_ONLY'],observations=[book])},
        denominator_candidate_inventory=[book])
    view=dict(market='us',ticker='FIXTURE',selected_financial_owner=dict(owner_type='direct_sec',
        monitored_security='FIXTURE'),valuation_view=valuation)
    core=reported_per_share_observations(view)
    assert {r['ref_id'] for r in core}=={'cq','pq','cy','py','fy'}
    assert all(r['kind']=='REPORTED_EPS_CONTEXT_ONLY' for r in core)
    b2=official_price_diagnostics(view,{},current_diagnostic_details=True)
    assert b2['PBR']['book_observations']==[book]
    assert b2['PBR']['denominator_status']=='BASIS_UNRESOLVED'
    assert 'reported_per_share' not in b2['PBR'] and 'reported_per_share' not in b2['PER']
