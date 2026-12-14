"""SCE hierarchy and omitted-NCI regressions from the DEV36 filing review."""
import pytest

from app.services.dart_common_bps import common_book_basis

CTX = 'CFY2026eTQA_ifrs-full_ConsolidatedAndSeparateFinancialStatementsAxis_ifrs-full_ConsolidatedMember'
AXIS = '_ifrs-full_ComponentsOfEquityAxis_'
CAPITAL = 'ifrs-full_IssuedCapitalMember'
EARNINGS = 'ifrs-full_RetainedEarningsMember'
PARENT = 'ifrs-full_EquityAttributableToOwnersOfParentMember'
NCI = 'ifrs-full_NoncontrollingInterestsMember'
PREMIUM = 'ifrs-full_SharePremiumMember'
RESERVES = 'ifrs-full_MiscellaneousOtherReservesMember'
APIC = 'ifrs-full_AdditionalPaidinCapitalMember'
SOURCE = dict(corp_code='00123456', receipt_no='20261116000001', report_code='11014',
    filing_date='2026-11-16', xml_sha256='a'*64, xml_name='20261116000001.xml')


def _cell(member, value):
    context = CTX + (AXIS + member if member else '')
    return f'<TE ACODE="ifrs-full_Equity" ACONTEXT="{context}">{value}</TE>'


def _evaluate(components, *, head='', note='', total=120, merged_body=False):
    cover = ('<DOCUMENT><DOCUMENT-NAME ACODE="11013">분기보고서</DOCUMENT-NAME>'
        '<COMPANY-NAME AREGCIK="00123456">Example</COMPANY-NAME><BODY><COVER>'
        '<TU AUNIT="PERIODFROM" AUNITVALUE="20260101"></TU>'
        '<TU AUNIT="PERIODTO" AUNITVALUE="20260930"></TU></COVER>')
    capital = ('<TABLE-GROUP ACLASS="{XBRL}EF_C">'
        '<TABLE BORDER="0"><TR><TD>(단위 : 원)</TD></TR></TABLE>'
        '<TABLE BORDER="1">' + head + '<TBODY><TR><TD>2026.09.30 (기말자본)</TD>' +
        ''.join(_cell(m, v) for m, v in components) + '</TR></TBODY></TABLE></TABLE-GROUP>')
    if merged_body:
        capital = capital.replace('<TD>2026.09.30', '<TD COLSPAN="2">2026.09.30')
    shares = ('<TABLE-GROUP ACLASS="TOT_STK"><TABLE>'
        '<TR><TU AUNIT="BASE_DT" AUNITVALUE="20260930">2026.09.30</TU><TD>(단위 : 주)</TD></TR>'
        '<TR><TE ACODE="STK_KND_TOT">보통주</TE><TE ACODE="STK_KND_TOT">우선주</TE></TR>')
    for key, value in [('ISU_STK3', 50), ('TRS_STK', 5), ('FLT_STK', 45)]:
        shares += (f'<TR><TE ACODE="{key}">{value}</TE><TE ACODE="{key}">-</TE>'
                   f'<TE ACODE="SUM_{key}">{value}</TE></TR>')
    shares += '</TABLE></TABLE-GROUP>'
    raw = dict(corp_code=SOURCE['corp_code'], rcept_no=SOURCE['receipt_no'], reprt_code='11014',
        currency='KRW', fs_div='CFS', sj_div='BS', account_id='ifrs-full_EquityAttributableToOwnersOfParent',
        thstrm_amount=str(total))
    row = dict(metric='owners_parent_equity', source_row_ordinal=1, raw_sha256='b'*64,
        source_occurrence=raw, filing_context=dict(statement_basis='CFS', role='current',
        period_type='INSTANT', period_end='2026-09-30', publication_date=SOURCE['filing_date']))
    return common_book_basis((cover + capital + shares + note + '</BODY></DOCUMENT>').encode(), SOURCE, [row])


def _subtotal_case():
    head = ('<THEAD><TR><TH ROWSPAN="2">기간</TH><TH ROWSPAN="2">자본금</TH>'
        '<TH COLSPAN="3" ENG="Additional paid-in capital">기타불입자본</TH>'
        '<TH ROWSPAN="2">이익잉여금</TH><TH ROWSPAN="2">지배기업 소유주지분</TH>'
        '<TH ROWSPAN="2">비지배지분</TH><TH ROWSPAN="2">총자본</TH></TR>'
        '<TR><TH>주식발행초과금</TH><TH>기타자본잉여금</TH>'
        '<TH ENG="Total of Additional paid-in capital">기타불입자본 합계</TH></TR></THEAD>')
    cells = [(CAPITAL, 30), (PREMIUM, 20), (RESERVES, -5), (APIC, 15),
             (EARNINGS, 75), (PARENT, 120), (NCI, 10), ('', 130)]
    return cells, head


def test_explicit_subtotal_is_reconciled_and_counted_once():
    cells, head = _subtotal_case()
    got = _evaluate(cells, head=head)
    assert got['qualified'] and got['value'] == 120/45
    subtotal = got['operands']['closing_components'][APIC]
    assert subtotal['component_role'] == 'RECONCILED_SUBTOTAL'
    assert subtotal['subtotal_reconciliation']['members'] == [PREMIUM, RESERVES]


@pytest.mark.parametrize('mutation', ['no-header', 'wrong-total-label', 'broken-span', 'overlap-header'])
def test_numeric_coincidence_cannot_replace_explicit_header_hierarchy(mutation):
    cells, head = _subtotal_case()
    if mutation == 'no-header':
        head = ''
    elif mutation == 'wrong-total-label':
        head = head.replace('Total of Additional paid-in capital', 'Other total').replace('기타불입자본 합계', '기타 합계')
    elif mutation == 'broken-span':
        head = head.replace('COLSPAN="3"', 'COLSPAN="2"')
    else:
        head = head.replace('ROWSPAN="2">자본금', 'ROWSPAN="3">자본금')
    assert not _evaluate(cells, head=head)['qualified']


def test_subtotal_cannot_hide_nonreconciling_child_values():
    cells, head = _subtotal_case()
    cells = [(m, 16 if m == APIC else v) for m, v in cells]
    assert _evaluate(cells, head=head)['reasons'] == ['PARENT_CLOSING_EQUITY_SUBTOTAL_NOT_RECONCILED']


def test_merged_body_cannot_shift_header_to_a_different_component():
    cells, head = _subtotal_case()
    assert _evaluate(cells, head=head, merged_body=True)['reasons'] == [
        'PARENT_CLOSING_EQUITY_SUBTOTAL_NOT_RECONCILED']


def test_unknown_extension_is_not_authorized_by_a_header_or_matching_total():
    cells, head = _subtotal_case()
    cells = [('entity99999999_UnknownCapitalMember' if m == RESERVES else m, v) for m, v in cells]
    assert _evaluate(cells, head=head)['reasons'] == ['PARENT_CLOSING_EQUITY_COMPONENT_UNSUPPORTED']


def test_parent_equity_does_not_prove_ordinary_allocation():
    cells, head = _subtotal_case()
    pref = (f'<TABLE-GROUP ACLASS="NOTE"><TABLE><TR><TD>우선주</TD>'
            f'<TE ACODE="dart_IssuedCapitalOfPreferredStock" ACONTEXT="{CTX}">20</TE>'
            '</TR></TABLE></TABLE-GROUP>')
    assert _evaluate(cells, head=head, note=pref)['reasons'] == ['MULTIPLE_SHARE_CLASSES_REQUIRE_ALLOCATED_COMMON_EQUITY']


def test_omitted_nci_is_a_derived_residual_with_explicit_parent_and_total():
    got = _evaluate([(CAPITAL, 30), (EARNINGS, 90), (PARENT, 120), ('', 120)])
    assert got['qualified'] and got['value'] == 120/45
    residual = got['operands']['closing_components'][NCI]
    assert residual['reported_value'] is None
    assert residual['derivation'] == 'ZERO_RESIDUAL_WITHOUT_SEPARATE_NCI_COLUMN'


@pytest.mark.parametrize('total,parent,profit', [(121,120,90), (120,119,90), (120,120,89)])
def test_omitted_nci_never_waives_any_of_the_three_reconciliations(total, parent, profit):
    assert not _evaluate([(CAPITAL,30), (EARNINGS,profit), (PARENT,parent), ('',total)])['qualified']


@pytest.mark.parametrize('concept,context', [
    ('ifrs-full_NoncontrollingInterests', CTX),
    ('ifrs-full_Equity', CTX+AXIS+NCI),
])
def test_positive_current_nci_elsewhere_contradicts_an_omitted_nci_residual(concept, context):
    note = (f'<TABLE-GROUP ACLASS="NOTE"><TABLE><TR><TD>비지배지분</TD>'
            f'<TE ACODE="{concept}" ACONTEXT="{context}">1</TE>'
            '</TR></TABLE></TABLE-GROUP>')
    assert not _evaluate([(CAPITAL,30), (EARNINGS,90), (PARENT,120), ('',120)], note=note)['qualified']


def test_prior_nci_does_not_contaminate_the_current_instant():
    note = (f'<TABLE-GROUP ACLASS="NOTE"><TABLE><TR><TD>비지배지분</TD>'
        f'<TE ACODE="ifrs-full_NoncontrollingInterests" ACONTEXT="{CTX.replace("CFY2026", "PFY2025")}">1</TE>'
        '</TR></TABLE></TABLE-GROUP>')
    assert _evaluate([(CAPITAL,30), (EARNINGS,90), (PARENT,120), ('',120)], note=note)['qualified']
