import pytest

from app.services.dart_common_bps import common_book_basis


CTX = 'CFY2026eTQA_ifrs-full_ConsolidatedAndSeparateFinancialStatementsAxis_ifrs-full_ConsolidatedMember'
AXIS = '_ifrs-full_ComponentsOfEquityAxis_'
ORDINARY = '_ifrs-full_ClassesOfShareCapitalAxis_ifrs-full_OrdinarySharesMember'
SOURCE = dict(corp_code='00123456', receipt_no='20261116000001', report_code='11014',
              filing_date='2026-11-16', xml_sha256='a'*64, xml_name='20261116000001.xml')
HEADER = ('<DOCUMENT><DOCUMENT-NAME ACODE="11013">분기보고서</DOCUMENT-NAME>'
          '<COMPANY-NAME AREGCIK="00123456">예시</COMPANY-NAME><BODY><COVER>'
          '<TU AUNIT="PERIODFROM" AUNITVALUE="20260101"></TU>'
          '<TU AUNIT="PERIODTO" AUNITVALUE="20260930"></TU></COVER>')
API = dict(metric='owners_parent_equity', source_row_ordinal=17, raw_sha256='b'*64,
    source_occurrence=dict(corp_code='00123456', rcept_no=SOURCE['receipt_no'], reprt_code='11014',
        currency='KRW', sj_div='BS', account_id='ifrs-full_EquityAttributableToOwnersOfParent', thstrm_amount='120'),
    filing_context=dict(statement_basis='CFS', period_end='2026-09-30', role='current',
                        publication_date=SOURCE['filing_date'],period_type='INSTANT'))


def cell(key, value, context=None):
    context = f' ACONTEXT="{context}"' if context is not None else ''
    return f'<TE ACODE="{key}"{context}>{value}</TE>'


def balance(*, hybrid=0, unknown=0, total=120, extra=()):
    components = [('ifrs-full_IssuedCapitalMember', 30), ('ifrs-full_RetainedEarningsMember', total-30-hybrid-unknown)]
    if hybrid:
        components.append(('dart_HybridBondsMember', hybrid))
    if unknown:
        components.append(('entity99999999_UnknownCapitalInterestMember', unknown))
    components.extend(extra)
    components[1] = (components[1][0], components[1][1] - sum(value for _, value in extra))
    components += [('ifrs-full_EquityAttributableToOwnersOfParentMember', total),
                   ('ifrs-full_NoncontrollingInterestsMember', 10), ('', total+10)]
    return ('<TABLE-GROUP ACLASS="{XBRL}EF_C"><TABLE BORDER="0"><TR><TD>(단위 : 원)</TD></TR></TABLE>'
            '<TABLE BORDER="1"><TR><TD>2026.09.30 (기말자본)</TD>'+
            ''.join(cell('ifrs-full_Equity', value, CTX+(AXIS+name if name else '')) for name,value in components)
            +'</TR></TABLE></TABLE-GROUP>')


def supply():
    fields = [('<TU AUNIT="BASE_DT" AUNITVALUE="20260930">2026.09.30</TU><TD>(단위 : 주)</TD>'),
              cell('STK_KND_TOT','보통주')+cell('STK_KND_TOT','우선주')]
    for key,n in [('ISU_STK3',50),('TRS_STK',5),('FLT_STK',45)]:
        fields.append(cell(key, n)+cell(key, '-')+cell('SUM_'+key,n))
    return '<TABLE-GROUP ACLASS="TOT_STK"><TABLE>'+''.join('<TR>'+r+'</TR>' for r in fields)+'</TABLE></TABLE-GROUP>'


def note(key, number, label, *, axis=ORDINARY, caption='<TABLE BORDER="0"><TR><TD>당분기말 (단위 : 원)</TD></TR></TABLE>'):
    return ('<TABLE-GROUP ACLASS="{XBRL}NT_C_D861200">'+caption+'<TABLE BORDER="1"><TR><TD>'+
            label+'</TD>'+cell(key,number,CTX+axis)+'</TR></TABLE></TABLE-GROUP>')


def evaluate(capital=None, shares=None, notes='', api=None):
    xml = HEADER+(balance() if capital is None else capital)+(supply() if shares is None else shares)+notes+'</BODY></DOCUMENT>'
    return common_book_basis(xml.encode(), SOURCE, [API if api is None else api])


def test_official_share_table_reconciles_issued_treasury_and_common_book_excluding_nci():
    got = evaluate()
    assert got['qualified'] and got['value']==120/45
    assert got['operands']['common_equity_krw']==120
    assert got['operands']['shares']['outstanding']['value']==45
    assert got['operands']['api_row']==17 and got['occurrence_ids']


@pytest.mark.parametrize('context,qualified', [('HYA',True),('HA',True),('HYQ',False),('HY',False)])
def test_half_year_instant_context_requires_the_current_end_and_matching_cfs(context,qualified):
    xml = (HEADER+balance()+supply()+'</BODY></DOCUMENT>').replace(
        'ACODE="11013"', 'ACODE="11012"').replace('2026.09.30','2026.06.30').replace(
        '20260930','20260630').replace('CFY2026eTQA','CFY2026e'+context)
    source = dict(SOURCE, report_code='11012')
    api = dict(API, source_occurrence=dict(API['source_occurrence'],reprt_code='11012'),
               filing_context=dict(API['filing_context'],period_end='2026-06-30'))
    projected = common_book_basis(xml.encode(), source, [api])
    assert projected['qualified'] is qualified
    if qualified:
        assert projected['value'] == 120/45


def test_independently_reconciled_explicit_parent_hybrid_is_deducted_once():
    hybrid = note('dart_HybridBonds',20,'신종자본증권',axis='')
    got=evaluate(capital=balance(hybrid=20),notes=hybrid)
    assert got['value']==100/45 and got['operands']['hybrid_deduction_krw']==20


@pytest.mark.parametrize('reason,kwargs', [
    ('INCONSISTENT_REPORTED_END_SHARE_COUNTS', dict(notes=note('ifrs-full_NumberOfSharesOutstanding',46,'기말 유통주식수 (단위 : 주)'))),
    ('MULTIPLE_SHARE_CLASSES_REQUIRE_ALLOCATED_COMMON_EQUITY',dict(notes=note('ifrs-full_NumberOfSharesOutstanding',1,'기말 유통주식수 (단위 : 주)',
            axis=ORDINARY.replace('OrdinarySharesMember','PreferenceSharesMember')))),
    ('OTHER_EQUITY_CLAIM_ALLOCATION_UNRESOLVED',dict(notes=note('dart_HybridBonds',20,'신종자본증권',axis=''))),
    ('PARENT_CLOSING_EQUITY_COMPONENT_UNSUPPORTED',dict(capital=balance(unknown=20))),
    ('END_COMMON_ISSUED_AND_TREASURY_OR_CLASS_CAPITAL_UNRESOLVED',dict(shares=supply().replace('20260930','20260630'))),
    ('COMMON_EQUITY_CFS_ACCOUNT_NOT_RECONCILED',dict(api={**API,'source_occurrence':{**API['source_occurrence'],'currency':'USD'}})),
    ('COMMON_EQUITY_CFS_ACCOUNT_NOT_RECONCILED',dict(api={**API,'filing_context':{**API['filing_context'],'role':'prior'}})),
])
def test_ambiguous_instants_counts_or_capital_do_not_issue_a_multiple(reason,kwargs):
    result=evaluate(**kwargs)
    assert result['reasons']==[reason] and not result['qualified']


def test_standard_held_for_sale_oci_is_an_additive_parent_component():
    member = ('ifrs-full_AmountRecognisedInOtherComprehensiveIncomeAndAccumulatedInEquity'
              'RelatingToNoncurrentAssetsOrDisposalGroupsHeldForSaleMember')
    capital = balance(extra=[(member, -8), ('ifrs-full_AccumulatedOtherComprehensiveIncomeMember', 12)])
    result = evaluate(capital=capital)
    assert result['qualified'] and result['value'] == 120/45
    assert result['operands']['closing_components'][member]['value'] == -8
    preferred = note('dart_IssuedCapitalOfPreferredStock', 2, '우선주', axis='')
    assert evaluate(capital=capital, notes=preferred)['reasons'] == [
        'MULTIPLE_SHARE_CLASSES_REQUIRE_ALLOCATED_COMMON_EQUITY']


@pytest.mark.parametrize('capital, reason', [
    (balance().replace('2026.09.30', '2026.06.30'), 'PARENT_CLOSING_EQUITY_ROW_UNAVAILABLE'),
    (balance().replace('>130<', '>131<'), 'PARENT_CLOSING_EQUITY_COMPONENTS_NOT_RECONCILED'),
    (balance(extra=[('dart_CapitalSurplusMember', 5), ('ifrs-full_SharePremiumMember', 5)]),
     'PARENT_CLOSING_EQUITY_COMPONENTS_OVERLAP'),
    (balance().replace(AXIS, '_ForeignAxis_'), 'PARENT_CLOSING_EQUITY_COMPONENTS_NOT_RECONCILED'),
    (balance().replace('(단위 : 원)', '(단위 : USD)'), 'PARENT_CLOSING_EQUITY_COMPONENTS_NOT_RECONCILED'),
], ids=['no-closing-row', 'bad-sum', 'overlap', 'foreign-axis', 'wrong-unit'])
def test_distinct_dart_closing_row_failures(capital, reason):
    assert evaluate(capital=capital)['reasons'] == [reason]


def test_beginning_and_dividend_counts_are_never_an_end_share_conflict():
    got=evaluate(notes=note('ifrs-full_NumberOfSharesOutstanding',47,'배당받을 주식 (단위 : 주)')+
                       note('ifrs-full_NumberOfSharesIssued',48,'기초 발행주식수 (단위 : 주)'))
    assert got['value']==120/45


def test_issued_minus_treasury_uses_share_units_and_does_not_add_depositary_receipts():
    share_notes=(note('ifrs-full_NumberOfSharesIssued',50,'발행주식수 (단위:주)')+
                note('ifrs-full_SharesInEntityHeldByEntityOrByItsSubsidiariesOrAssociates',5,'기말 자기주식수 (단위:주)')+
                note('entity_SharesUnderlyingADRs',10,'주식예탁증서의 보통주 수량 (단위:주)'))
    cap=note('ifrs-full_IssuedCapital',30,'보통주자본금')
    assert evaluate(shares='',notes=cap+share_notes)['value']==120/45
    no_share_number=share_notes.replace('기말 자기주식수 (단위:주)','기말 자기주식 장부금액')
    assert not evaluate(shares='',notes=cap+no_share_number)['qualified']
    prior_table='<TABLE BORDER="1"><TR><TD>기타 금액 (단위 : 원)</TD>'+cell('ifrs-full_IssuedCapital',30,'PFY')+'</TR></TABLE>'
    unrelated_header=note('ifrs-full_IssuedCapital',30,'보통주자본금',caption=prior_table)
    assert not evaluate(shares='',notes=unrelated_header+share_notes)['qualified']


def test_zero_and_negative_equity_remain_observable():
    for amount in (0,-10):
        raw={**API,'source_occurrence':{**API['source_occurrence'],'thstrm_amount':str(amount)}}
        assert evaluate(capital=balance(total=amount),api=raw)['value']==amount/45


def test_voting_statement_needs_the_full_reconciliation_and_excludes_only_identified_treasury():
    def voting(issued, treasury, permitted, note='자기주식'):
        fields=['<TU AUNIT="BASE_DT" AUNITVALUE="20260930">2026.09.30</TU><TD>(단위 : 주)</TD>']
        for index,(key,count) in enumerate([('ISU',issued),('ISN',treasury),('ISQ',0),
                                            ('ISJ',0),('ISB',0),('ISH',permitted)]):
            title='VOT_NOTE'+(str(index) if index else '')
            fields.append(cell(key+'_STK_KND','보통주')+cell(key+'_STK',count)+cell(title,note if key=='ISN' else '-'))
        return '<TABLE-GROUP ACLASS="VOT_STK"><TABLE>'+''.join('<TR>'+f+'</TR>' for f in fields)+'</TABLE></TABLE-GROUP>'

    assert evaluate(shares=voting(50,5,45))['value']==120/45
    assert evaluate(shares=voting(50,0,50,note='-'))['value']==120/50
    assert not evaluate(shares=voting(50,5,45,note='기타'))['qualified']
    assert not evaluate(shares=voting(50,5,46))['qualified']
    assert not evaluate(shares=voting(50,0,50,note='-').replace('ACODE="ISJ_STK"',''))['qualified']


def test_nci_hybrid_is_not_deducted_from_parent_equity():
    def nci_rows(a,b,total):
        caption='<TABLE BORDER="0"><TR><TD>당분기말 (단위 : 원)</TD></TR></TABLE>'
        rows=''
        for member,v in [('NonControllingInterestsBond1',a),('NonControllingInterestsBond2',b),('',total)]:
            context=CTX+(AXIS+member if member else '')
            rows+='<TR><TD>비지배 신종자본</TD>'+cell('dart_HybridBonds',v,context)+'</TR>'
        return '<TABLE-GROUP ACLASS="{XBRL}NT_C_123">'+caption+'<TABLE BORDER="1">'+rows+'</TABLE></TABLE-GROUP>'
    assert evaluate(notes=nci_rows(7,3,10))['value']==120/45
    assert not evaluate(notes=nci_rows(8,3,10))['qualified']
    assert not evaluate(notes=nci_rows(-1,11,10))['qualified']


def test_end_outstanding_supports_no_issued_minus_treasury_when_cfs_class_capital_reconciles():
    cap=note('ifrs-full_IssuedCapital',30,'보통주자본금')
    outstanding=note('ifrs-full_NumberOfSharesOutstanding',45,'기말 보통주 유통주식수 (단위: 주)')
    assert evaluate(shares='',notes=cap+outstanding)['value'] == 120/45
    assert not evaluate(shares='',notes=cap+outstanding.replace('기말 보통주 유통주식수','가중평균 유통주식수'))['qualified']


def test_class_equity_reconciles_before_using_class_outstanding_shares():
    ordinary=note('ifrs-full_EquityAttributableToOwnersOfParent',100,'보통주 귀속자본')
    preferred=cell('ifrs-full_EquityAttributableToOwnersOfParent',20,CTX+ORDINARY.replace('Ordinary','Preference'))
    ordinary=ordinary.replace('</TR></TABLE></TABLE-GROUP>',preferred+'</TR></TABLE></TABLE-GROUP>')
    shares=supply()
    for key, common, pref in [('ISU_STK3',50,20),('TRS_STK',5,2),('FLT_STK',45,18)]:
        shares=shares.replace(cell(key,'-')+cell('SUM_'+key,common),cell(key,pref)+cell('SUM_'+key,common+pref))
    assert evaluate(shares=shares,notes=ordinary)['value'] == 100/45
    assert not evaluate(shares=shares,notes=ordinary.replace('>20<','>19<'))['qualified']
