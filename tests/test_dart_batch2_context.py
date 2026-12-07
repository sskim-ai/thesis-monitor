"""Batch 2: comparable note groups, bounded presentation, no new authority."""
from copy import deepcopy
from datetime import date
import pytest
from app.services.dart_batch2_context import (VERSION, comparison_periods, segment_candidates,
    cash_candidates, paired_groups, model_table, display_table, fy1_vintage_note, _CFS, _SEGMENTS)
from app.services.dart_business_report import Cell, parse_dart_business_report
from app.services.business_quality_guidance import filing_coverage_guidance, DART_COMPARATIVE_GUIDANCE
from app.services.unified_snapshot_contract import encoded
from test_dart_economic_p0 import P,F,account

FIRST,LAST,TERM='2026-01-01','2026-09-30','7'

def proof_rows():
    return [account('ifrs-full_Revenue',120_000,100_000,c=360_000,d=300_000),
            account('dart_OperatingIncomeLoss',15_000,10_000,c=45_000,d=30_000),
            account('ifrs-full_ProfitLoss',12_000,8_000,c=36_000,d=24_000)]

def proofs():
    return comparison_periods(P,F,proof_rows(),'a'*64)

def segment(role, *, gap=0, unit='천원', changed_member=False, duration='TQQ', suffix='', name='A사업'):
    year=2026 if role=='C' else 2025
    c=role=='C'; base=f'{role}FY{year}d{duration}'+_CFS
    members=[_SEGMENTS+'entity12345678_AMember',_SEGMENTS+'entity12345678_BMember','']
    if changed_member:members[0]=_SEGMENTS+'entity12345678_CMember'
    def line(label,concept,values,number):
        return [Cell(label,number,'TD','','')]+[Cell(str(v),number,'TE',base+m+suffix,concept) for m,v in zip(members,values)]
    grid=[[Cell(x,1,'TH','','') for x in ['구분',name,'B사업','합계']],
          line('매출액','ifrs-full_Revenue',[80,40,120] if c else [65,35,100],2),
          line('영업이익','dart_OperatingIncomeLoss',[20,-5+gap,15] if c else [3,7,10],3)]
    caption=('당분기' if c else '전분기')+f' (단위: {unit})'
    return segment_candidates(grid,'영업부문',[caption],FIRST,LAST,TERM,proofs())

def test_complete_segments_offsets_and_neutral_compact_view():
    [r]=paired_groups(segment('P')+segment('C'));table=r['comparison_table'];op=table['measures']['operating_income']
    assert op['reconciliation_states']==['COMPONENTS_RECONCILED_TO_CFS']*2
    assert [x[4]-x[3] for x in op['rows']]==[17,-12,5]
    assert table['prior_period']==['2025-07-01','2025-09-30']
    assert table['current_period']==['2026-07-01','2026-09-30']
    assert model_table(table)['measures']['operating_income']['rows'][0]==['A사업','SEGMENT',3,20]
    assert 'prior_line' not in str(model_table(table)) and 'prior_line' in str(table)
    assert len(encoded(model_table(table)))<len(encoded(table))
    assert '미래 이익이나 가치평가 분모가 아닙니다' in display_table(table)
    assert r['selection_version']==VERSION

@pytest.mark.parametrize('kwargs',[{'unit':'천원, USD'},{'unit':'백만원'},{'changed_member':True},{'name':'변경 사업'},{'duration':'TQA'},{'duration':'FQ'},{'suffix':'_OtherAxis'}])
def test_unmatched_units_duration_or_members_do_not_pair(kwargs):
    assert not paired_groups(segment('P')+segment('C',**kwargs))

def test_total_mismatch_is_not_a_complete_bridge():
    [r]=paired_groups(segment('P')+segment('C',gap=10));t=r['comparison_table'];v=t['measures']['operating_income']
    assert v['reconciliation_states']==['COMPONENTS_RECONCILED_TO_CFS','COMPONENTS_DO_NOT_RECONCILE']
    assert '완전한 이익 기여 분해로 사용하지 않습니다' in display_table(t)

def test_duplicate_tables_ambiguous():
    assert not paired_groups(segment('P')+segment('C')+segment('C'))

def cash(role,*,partial=False,gap=0):
    current=role=='C';yr=2026 if current else 2025
    base=f'{role}FY{yr}dTQA'+_CFS
    vals=[('ifrs-full_ProfitLoss',36 if current else 24),
          ('ifrs-full_AdjustmentsForReconcileProfitLoss',40 if current else 30),
          ('dart_AdjustmentsForAssetsLiabilitiesOfOperatingActivities',-10 if current else 3),
          ('ifrs-full_CashFlowsFromUsedInOperations',66+gap if current else 57),
          ('ifrs-full_AdjustmentsForDecreaseIncreaseInInventories',-14 if current else 1)]
    if partial:vals=vals[-2:]
    grid=[[Cell('구분',1,'TH','',''),Cell('누적',1,'TH','','')]]+[[Cell(m,i,'TD','',''),Cell(str(v),i,'TE',base,m)] for i,(m,v) in enumerate(vals,2)]
    return cash_candidates(grid,'현금흐름표 주석',['(단위: 천원)'],FIRST,LAST,TERM,proofs())

def test_cash_generation_bridge_and_signed_note():
    [row]=paired_groups(cash('C')+cash('P'));t=row['comparison_table']
    assert t['reconciliation_states']==['FULL_GENERATION_BRIDGE_RECONCILED']*2
    assert ['inventory_adjustment',1,-14] in model_table(t)['rows']
    assert 'CFO와 별도' in display_table(t)

@pytest.mark.parametrize('opts,state',[({'partial':True},'PARTIAL_REPORTED_CASH_ADJUSTMENTS'),({'gap':20},'COMPONENTS_DO_NOT_RECONCILE')])
def test_cash_partial_or_inconsistent_not_complete(opts,state):
    [row]=paired_groups(cash('P')+cash('C',**opts));t=row['comparison_table']
    assert state in t['reconciliation_states']
    assert '완전한 현금창출 브리지로 사용하지 않습니다' in display_table(t)

def test_source_proofs_reject_wrong_issuer_scope_and_currency():
    for bad in [{'corp_code':'99999999'},{'fs_div':'OFS'},{'currency':'USD'},{'rcept_no':'20251115001234'}]:
        assert not comparison_periods(P,F,[dict(r,**bad) for r in proof_rows()],'a'*64)

def test_no_marker_keeps_legacy_prompt():
    assert filing_coverage_guidance({})==''
    assert filing_coverage_guidance({'observations':[{'observation':{'selection_version':VERSION}}]})==DART_COMPARATIVE_GUIDANCE


def vintage():
    return dict(ticker='TEST',security_id='TEST-S',economic_context={'observations':[{'observation':{'selection_version':VERSION}}]},
        qualified_usable_valuation_facts={'fy':dict(ticker='TEST',security_id='TEST-S',metric='CURRENT_FY1_FPER',metadata=dict(fact_ref='fy',estimate_date='2026-10-29',period='2026.12E',overall_direction_use=False,input_receipt_sha256='a'*64))},
        economic_price_diagnostics={'official':{'PER':{'filing_observations':[dict(role='current',subject_class='ORDINARY',statement_basis='CFS',profit_scope='TOTAL',currency='KRW',unit='KRW/shares',metric='basic_eps',period_type='INTERIM_CUMULATIVE',xml_sha256='b'*64,occurrence_id='valuation-occurrence:'+'c'*64,accession='20261116000001',period_start=FIRST,period_end=LAST,publication_date='2026-11-16')]}}})

def test_vintage_is_chronology_only_and_legacy_unchanged():
    c=vintage();n=fy1_vintage_note(c)
    assert '2026-10-29' in n['text'] and '2026-11-16' in n['text']
    assert '반영됐는지는 확인되지 않았습니다' in n['text']
    assert n['fact_refs'][0]=='fy' and n['hashes']==['a'*64,'b'*64]
    c['economic_context']['observations']=[]
    assert fy1_vintage_note(c) is None

@pytest.mark.parametrize('key,value',[('role','prior'),('subject_class','PREFERRED'),('currency','USD'),('publication_date','2026-10-28'),('period_start','2025-01-01'),('xml_sha256','bad')])
def test_vintage_requires_same_period_share_and_valid_proof(key,value):
    c=vintage();c['economic_price_diagnostics']['official']['PER']['filing_observations'][0][key]=value
    assert fy1_vintage_note(c) is None


def document_xml():
    def table(role):
        c=role=='C'; year=2026 if c else 2025
        base=f'{role}FY{year}dTQQ'+_CFS
        def fact_line(label,concept,values):
            members=[_SEGMENTS+'entity12345678_AMember',_SEGMENTS+'entity12345678_BMember','']
            cells=''.join(f'<TE ACONTEXT="{base+m}" ACODE="{concept}">{v}</TE>' for m,v in zip(members,values))
            return f'<TR><TD>{label}</TD>{cells}</TR>'
        return f'<P>{"당분기" if c else "전분기"} (단위: 천원)</P><TABLE><TR><TH>구분</TH><TH>A사업</TH><TH>B사업</TH><TH>합계</TH></TR>'+fact_line('매출액','ifrs-full_Revenue',[80,40,120] if c else [65,35,100])+fact_line('영업이익','dart_OperatingIncomeLoss',[20,-5,15] if c else [3,7,10])+'</TABLE>'
    return f'''<DOCUMENT><DOCUMENT-NAME ACODE="11013">분기보고서</DOCUMENT-NAME><COMPANY-NAME AREGCIK="12345678">시험기업</COMPANY-NAME><BODY><COVER><P>제 7 기</P><TU AUNIT="PERIODFROM" AUNITVALUE="20260101"></TU><TU AUNIT="PERIODTO" AUNITVALUE="20260930"></TU></COVER><SECTION-1><TITLE>III. 재무에 관한 사항</TITLE><SECTION-2><TITLE>3. 연결재무제표 주석</TITLE><TABLE-GROUP><TITLE>영업부문</TITLE>{table('C')}{table('P')}</TABLE-GROUP></SECTION-2></SECTION-1></BODY></DOCUMENT>'''.encode()


def test_tagged_document_extracts_only_new_builds_and_keeps_old_rows():
    kw=dict(corp_code='12345678',report_code='11014')
    prior=parse_dart_business_report(document_xml(),**kw)
    new=parse_dart_business_report(document_xml(),comparison_proofs=proofs(),**kw)
    extra=[r for r in new['texts'] if r.get('selection_version')==VERSION]
    assert len(extra)==1
    assert new['numbers']==prior['numbers']
    assert [r for r in new['texts'] if r.get('selection_version')!=VERSION]==prior['texts']
