"""Offline P0 controls: generic layouts and strictly comparable signed operands."""
from copy import deepcopy
from types import SimpleNamespace
import pytest
from app.services.dart_operating_quality import VERSION, IS_CONCEPTS, income_pairs, revenue_periods, margin_bridge, cash_bridge, table_relationships
from app.services.dart_economic_tables import additional_tables
from app.services.dart_economic_presentation import presentation_rows
from app.services.dart_cash_flow_reconciliation import reconcile
from app.services.business_quality_guidance import filing_coverage_guidance, FILING_RECONCILIATION_GUIDANCE
from app.services.unified_snapshot_contract import digest

P=dict(issuer='12345678',ticker='TEST',cutoff='2026-11-30',security=dict(canonical_company_id='company',canonical_security_id='security'))
F=dict(corp_code=P['issuer'],ticker=P['ticker'],receipt_no='20261115001234',receipt_date='2026-11-15',report_name='분기보고서 (2026.09)',business_year=2026,report_code='11014',role='current')

def account(tag, a, b, *, c=None,d=None, statement='IS'):
    return dict(account_id=tag,account_nm=tag,ord='1',account_detail='-',rcept_no=F['receipt_no'],
        corp_code=F['corp_code'],bsns_year='2026',reprt_code='11014',sj_div=statement,currency='KRW',
        fs_div='CFS',thstrm_amount=str(a),frmtrm_q_amount=str(b),frmtrm_amount=str(b),
        thstrm_add_amount=str(c),frmtrm_add_amount=str(d))

def grid(values):
    return [[SimpleNamespace(text=str(v),line=i+10,tag='TD') for v in row] for i,row in enumerate(values)]

def rev_proof():
    return revenue_periods(P,F,[account('ifrs-full_Revenue',100000,50000,c=250000,d=150000)])

def sales(values=None, **kw):
    rows=values or [['제조','제품','장비 A','합계','150','0','0'],['기타','서비스','서비스 B','합계','100','0','0'],['합계','합계','합계','합계','250','0','0']]
    return additional_tables(grid(rows),['사업부문','매출유형','품목','품목','제7기(당분기)','제6기(전기)','제5기(전전기)'],
        '매출 및 수주상황','business_section',['품목별 매출 유형','(단위: 천원, 천USD)'],[],
        '2026-01-01','2026-09-30','7',revenue_periods=kw.get('periods',rev_proof()),caption_lines={})

def customer(caption='연결실체의 수익(당분기: 250천원, 전분기: 150천원)의 주요 고객', vals=None):
    rows=vals or [['가 고객','80','60'],['나 고객','40','20'],['합계','120','80']]
    return additional_tables(grid(rows),['구분','당분기','전분기'],'부문정보','consolidated',
        [caption,'(단위: 천원)'],[],'2026-01-01','2026-09-30','7',revenue_periods=rev_proof(),caption_lines={caption:5})

def backlog(note='당분기말 기준 거래가 종료되지 아니한 주요제품에 대한 수주현황입니다.'):
    return additional_tables(grid([['장비 A','2026','2027','200','60','140'],['장비 B','2026','2027','100','60','40'],['합계','','','300','120','180']]),
        ['품목','수주일자','납기','수주총액','기납품액','수주잔고'],'매출 및 수주상황','business_section',
        ['(단위: 천원)'],[note],'2026-01-01','2026-09-30','7',revenue_periods=rev_proof(),caption_lines={})


def test_mixed_sales_totals_and_period_reconciliation():
    records=[r[2] for r in sales()]
    assert [r['value'] for r in records]==[150,100]
    assert all(r['period_reconciliation']['value']==250000 for r in records)
    assert all(r['period_start']=='2026-01-01' for r in records)
    assert not sales(periods=[])
    assert not sales([['제조','제품','장비 A','합계','150 ($1)','0','0'],['합계','합계','합계','합계','250','0','0']])


def test_backlog_requires_report_end_and_preserves_point_in_time():
    assert [r[2]['value'] for r in backlog()]==[140,40]
    assert all(r[2]['period_start']==r[2]['period_end']=='2026-09-30' for r in backlog())
    assert not backlog('예상 수주 현황입니다.')
    assert not backlog('당분기말 기준 예상 수주 현황입니다.')


def test_customer_caption_resolves_cumulative_not_quarter():
    records=[r[2] for r in customer()]
    assert len(records)==6
    assert {r['period_start'] for r in records}=={'2026-01-01','2025-01-01'}
    assert not customer('연결실체의 수익(당분기: 251천원, 전분기: 150천원)의 주요 고객')
    assert not customer(vals=[['가 고객','80','60'],['나 고객','40','20'],['합계','121','80']])


def test_income_pair_exact_period_and_scope():
    rows=[account('ifrs-full_GrossProfit',200,150),account('dart_TotalSellingGeneralAdministrativeExpenses',100,80)]
    assert len(income_pairs(P,F,rows,IS_CONCEPTS))==4
    assert len(income_pairs(P,F,[dict(rows[0],fs_div='OFS'),rows[1]],IS_CONCEPTS))==2
    assert not income_pairs(P,dict(F,report_name='분기보고서 (2026.08)'),rows,IS_CONCEPTS)
    assert len(income_pairs(P,F,[*rows,dict(rows[0],thstrm_amount='999')],IS_CONCEPTS))==2


def comparison_observations():
    common=dict(period_start='2026-07-01',period_end='2026-09-30',prior_period_start='2025-07-01',prior_period_end='2025-09-30',
        period_type='single_quarter',currency='KRW',statement_basis='consolidated',issuer_id=P['issuer'],source_ticker=P['ticker'],source_receipt=F['receipt_no'])
    result=[]
    for metric,a,b in [('revenue',1000,500),('operating_income',120,50)]:
        v=dict(common,metric=metric,current_value=a,prior_comparable_value=b)
        result.append(dict(kind='REPORTED_COMPARISON',ref_id=digest(v),observation=v))
    for metric,a,b in [('gross_profit',230,150),('selling_general_admin_expense',100,100)]:
        for role,value,y in [('current',a,'2026'),('prior',b,'2025')]:
            v=dict(metric=metric,value=value,current_prior_role=role,selection_version=VERSION,
                source_document_id=F['receipt_no'],period_start=y+'-07-01',period_end=y+'-09-30',currency='KRW',statement_basis='consolidated')
            result.append(dict(kind='REPORTED_OPERATING_CONTEXT_ONLY',ref_id=digest(v),observation=v))
    return result


def test_margin_bridge_residual_and_operand_removal():
    rows=comparison_observations(); r=margin_bridge(rows)
    assert r['current']['gross_margin_pct']==23
    assert r['current']['sga_ratio_pct']==10
    assert r['current']['operating_margin_pct']==12
    assert r['current']['other_operating_net_residual']==-10
    assert len(r['source_refs'])==6
    assert not margin_bridge(rows[:-1])
    changed=deepcopy(rows); changed[-1]['observation']['period_start']='2025-01-01'
    assert not margin_bridge(changed)
    ctx=dict(observations=rows,relationships=[r]); assert len(presentation_rows(ctx))==1
    ctx['relationships'][0]['current']['operating_income']=999
    assert not presentation_rows(ctx)


OCF='ifrs-full_CashFlowsFromUsedInOperatingActivities'
PPE='ifrs-full_PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities'
INT='dart_PurchaseOfIntangibleAssetsOtherThanGoodwill'
INV='ifrs-full_AdjustmentsForDecreaseIncreaseInInventories'
SUFFIX='_ifrs-full_ConsolidatedAndSeparateFinancialStatementsAxis_ifrs-full_ConsolidatedMember'
def cf_xml(accounts):
    rows=''.join(f'<TR><TE>{tag}</TE><TE ACODE="{tag}" ACONTEXT="CFY2026dTQA{SUFFIX}">{a}</TE><TE ACODE="{tag}" ACONTEXT="PFY2025dTQA{SUFFIX}">{b}</TE></TR>' for tag,a,b in accounts)
    return f'''<DOCUMENT><DOCUMENT-NAME ACODE="11013">분기보고서</DOCUMENT-NAME><COMPANY-NAME AREGCIK="12345678">Example</COMPANY-NAME><BODY><COVER>제 7 기<TU AUNIT="PERIODFROM" AUNITVALUE="20260101"></TU><TU AUNIT="PERIODTO" AUNITVALUE="20260930"></TU></COVER><TABLE-GROUP ACLASS="{{XBRL}}CF_C"><TITLE>연결 현금흐름표</TITLE><TABLE><TR><TE>제 7 기 3분기 2026.01.01 부터 2026.09.30 까지</TE></TR><TR><TE>제 6 기 3분기 2025.01.01 부터 2025.09.30 까지</TE></TR><TR><TE>(단위 : 천원)</TE></TR></TABLE><TABLE><TR><TH></TH><TH>제 7 기 3분기</TH><TH>제 6 기 3분기</TH></TR>{rows}</TABLE></TABLE-GROUP></BODY></DOCUMENT>'''.encode()

def cf_rows(omit_int=False,wrong_sign=False):
    vals=[(OCF,300,400),(PPE,-80,-40),(INV,-50,20)]
    if not omit_int:vals.append((INT,10,-5))
    rows=[account(tag,abs(a)*1000 if tag in (PPE,INT) else a*1000,abs(b)*1000 if tag in (PPE,INT) else b*1000,statement='CF') for tag,a,b in vals]
    if wrong_sign:rows[2]['thstrm_amount']='50000'
    out=reconcile(cf_xml(vals),rows,filing=F,plan=P,xml_source={'xml_sha256':'a'*64},cfs_source={'raw_sha256':'b'*64})
    projected=[]
    for r in out['observations']:
        v={k:r[k] for k in ('metric','value','period_start','period_end','period_role','current_prior_role','currency','unit','statement_basis','provider_issuer_id')}
        v.update(source_document_id=F['receipt_no'],reported_value_basis='DOCUMENT_XML_CFS_RECONCILED',valuation_or_recurring_profit_eligible=False)
        if 'selection_version' in r:v['selection_version']=VERSION
        projected.append(dict(kind='REPORTED_ABSOLUTE_CONTEXT_ONLY',ref_id=r['observation_sha256'],observation=v))
    return out,projected


@pytest.mark.parametrize('omit_int',[False,True])
def test_cash_payment_and_signed_adjustments(omit_int):
    raw,rows=cf_rows(omit_int); assert not raw['denied']
    assert all(r['authority']['valuation_denominator'] is False for r in raw['observations'])
    result=cash_bridge(rows)
    assert result['accounts']['inventory_cash_adjustment']['current']==-50000
    assert result['after_selected_acquisitions']['current']==(220000 if omit_int else 210000)
    assert ('intangible_cash_acquisition' in result['selected_cash_acquisitions']) is not omit_int
    lines=presentation_rows(dict(observations=rows,relationships=[result]))[0]['text']
    assert '전체 투자·재무활동을 포함한 현금 증감과 구분' in lines
    assert '0으로 가정하지 않습니다' in lines


def test_cash_disagreement_withholds_pair_and_scope_mismatch():
    raw,rows=cf_rows(wrong_sign=True)
    assert any(r['reason']=='DART_CF_EXTRA_XML_JSON_AMOUNT_MISMATCH' for r in raw['denied'])
    assert 'inventory_cash_adjustment' not in cash_bridge(rows)['accounts']
    for r in rows:
        if r['observation']['metric']=='intangible_cash_acquisition':r['observation']['source_document_id']='different'
    assert 'intangible_cash_acquisition' not in cash_bridge(rows)['selected_cash_acquisitions']


def test_legacy_prompt_and_presentation_unchanged():
    assert filing_coverage_guidance({'observations':[]})==''
    assert filing_coverage_guidance({'selection_version':'FILING_EVIDENCE_COVERAGE_V2'})==FILING_RECONCILIATION_GUIDANCE
    assert 'Never define free cash' in filing_coverage_guidance({'selection_version':VERSION})
    assert presentation_rows({'observations':[],'relationships':[]})==[]
