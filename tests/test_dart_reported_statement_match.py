"""Same-filing, standalone income statement reconciliation for reported observations."""
from datetime import date
import json

import pytest

from app.services.dart_business_tables import reported_statement_cells
from app.services.financial_observation_quality_service import build_reported_observation_quality
from tests.test_financial_observation_quality import snapshots


def fixture():
    formal, preliminary = snapshots()
    fields = {}
    for row in json.loads(formal.raw_financial_fields):
        if row['amount_variant'] == 'standalone' and row['logical_field'] in ('revenue', 'operating_income'):
            row['source_labels'] = {'thstrm_nm': '제 40 기 반기', 'frmtrm_q_nm': '제 39 기 반기'}
            fields[row['amount_role'] + '.' + row['logical_field']] = row
    xml = """<DOCUMENT><DOCUMENT-NAME ACODE="11012"/><COMPANY-NAME AREGCIK="12345678">예시</COMPANY-NAME>
<BODY><COVER><TU AUNIT="PERIODFROM" AUNITVALUE="20260101">2026.01.01</TU>
<TU AUNIT="PERIODTO" AUNITVALUE="20260630">2026.06.30</TU></COVER>
<TABLE-GROUP ACLASS="{XBRL}IS_C1"><TITLE>2. 연결 포괄손익계산서</TITLE><TABLE><TBODY>
<TR><TE>제 40 기 반기 2026.01.01 부터 2026.06.30 까지</TE></TR>
<TR><TE>제 39 기 반기 2025.01.01 부터 2025.06.30 까지</TE></TR>
<TR><TE>(단위 : 백만원)</TE></TR></TBODY></TABLE><TABLE><THEAD>
<TR><TH ROWSPAN="2">계정</TH><TH COLSPAN="2">제 40 기 반기</TH><TH COLSPAN="2">제 39 기 반기</TH></TR>
<TR><TH>3개월</TH><TH>누적</TH><TH>3개월</TH><TH>누적</TH></TR></THEAD><TBODY>"""
    for metric, curr, prev in [('revenue', 100, 80), ('operating_income', 76, 30)]:
        account = fields['current.' + metric]['account_id']
        xml += '<TR><TE>계정명</TE>'
        for prefix, period, value in [('CFY2026', 'HQ', curr), ('CFY2026', 'HA', curr),
                                      ('PFY2025', 'HQ', prev), ('PFY2025', 'HA', prev)]:
            ctx = prefix + 'd' + period + '_ifrs-full_ConsolidatedAndSeparateFinancialStatementsAxis_ifrs-full_ConsolidatedMember'
            xml += f'<TE ACODE="{account}" ACONTEXT="{ctx}" ANEGATED="N">{value}</TE>'
        xml += '</TR>'
    xml += '</TBODY></TABLE></TABLE-GROUP></BODY></DOCUMENT>'
    source = dict(corp_code='12345678', report_code='11012', receipt_no=formal.source_filing_id,
                  ticker=formal.ticker, xml_sha256='a'*64, zip_sha256='b'*64)
    return formal, preliminary, fields, xml, source


def quality(formal, preliminary, fields, xml, source):
    cells = reported_statement_cells((xml.encode(), source), fields)
    for key, cell in cells.items():
        cell.update(api_raw_value=str(int(fields[key]['amount'])), api_raw_sha256='c'*64)
    return build_reported_observation_quality(formal=formal, preliminary=preliminary,
        ticker=formal.ticker, cutoff=date(2026, 9, 21), statement_cells=cells)


def test_same_filing_is_reported_only_and_keeps_distinct_preliminary_witness():
    formal, preliminary, fields, xml, source = fixture()
    row = quality(formal, None, fields, xml, source)['fields']['current.operating_income']
    assert row['state'] == 'caution_usable' and row['classification'] == 'SAME_FILING_RECONCILED_EXTREME'
    assert row['corroboration']['status'] == 'UNAVAILABLE' and row['owned_anomaly_codes']
    assert row['statement_reconciliation']['cell']['raw_value'] == '76'
    assert row['valuation_or_recurring_profit_eligible'] is False
    independent = quality(formal, preliminary, fields, xml, source)['fields']['current.operating_income']
    assert independent['classification'] == 'CORROBORATED_EXTREME' and 'statement_reconciliation' not in independent
    preliminary.operating_income = 75_000_000
    conflict = quality(formal, preliminary, fields, xml, source)['fields']['current.operating_income']
    assert conflict['state'] == 'denied' and conflict['corroboration']['status'] == 'FAIL'


@pytest.mark.parametrize('mismatch', ['period_start', 'period_end', 'reversed_dates', 'cumulative', 'year_role', 'unit', 'basis',
                                      'issuer', 'receipt', 'account', 'wrong_amount', 'revenue', 'separate_tables'])
def test_same_value_in_another_scope_or_wrong_table_amount_does_not_restore(mismatch):
    formal, _, fields, xml, source = fixture()
    if mismatch == 'period_start':
        fields['current.operating_income']['amount_period_start'] = '2026-03-01'
    elif mismatch == 'period_end':
        xml = xml.replace('2026.06.30 까지', '2026.05.31 까지')
    elif mismatch == 'reversed_dates':
        xml = xml.replace('2026.01.01 부터 2026.06.30', '2026.06.30 부터 2026.01.01')
    elif mismatch == 'cumulative':
        xml = xml.replace('<TH>3개월</TH><TH>누적</TH>', '<TH>누적</TH><TH>3개월</TH>')
    elif mismatch == 'year_role':
        xml = xml.replace('CFY2026dHQ', 'PFY2025dHQ')
    elif mismatch == 'unit':
        xml = xml.replace('백만원', '천원')
    elif mismatch == 'basis':
        xml = xml.replace('{XBRL}IS_C1', '{XBRL}IS_S1').replace('ConsolidatedMember', 'SeparateMember')
    elif mismatch == 'issuer':
        source['corp_code'] = '12345679'
    elif mismatch == 'receipt':
        source['receipt_no'] = '20260814000002'
    elif mismatch == 'account':
        xml = xml.replace('dart_OperatingIncomeLoss', 'ifrs-full_ProfitLoss')
    elif mismatch == 'wrong_amount':
        xml = xml.replace('>76</TE>', '>77</TE>')
    elif mismatch == 'separate_tables':
        begin, tail = xml.index('<TABLE-GROUP'), xml.index('</TABLE-GROUP>') + len('</TABLE-GROUP>')
        group = xml[begin:tail]
        # The class, layout, dates, units and column are identical in the two tables.
        only_revenue = group.replace(fields['current.operating_income']['account_id'], 'other_income')
        only_profit = group.replace(fields['current.revenue']['account_id'], 'other_revenue')
        xml = xml[:begin] + only_revenue + only_profit + xml[tail:]
    elif mismatch == 'revenue':
        xml = xml.replace('>100</TE>', '>99</TE>')
    row = quality(formal, None, fields, xml, source)['fields']['current.operating_income']
    assert row['state'] == 'denied' and 'statement_reconciliation' not in row


def test_prior_year_uses_its_own_quarter_column_and_warning():
    from app.services.reported_comparison_facts import comparative_facts
    formal, _, fields, xml, source = fixture()
    fields['comparison.operating_income']['amount'] = 65_000_000
    original = json.loads(formal.raw_financial_fields)
    for row in original:
        if row['source_row_identity'] == fields['comparison.operating_income']['source_row_identity']:
            row['amount'] = 65_000_000
    formal.raw_financial_fields = json.dumps(original)
    xml = xml.replace('>30</TE>', '>65</TE>')
    assessment = quality(formal, None, fields, xml, source)
    comparison = assessment['fields']['comparison.operating_income']
    assert comparison['state'] == 'caution_usable'
    cell = comparison['statement_reconciliation']['cell']
    assert (cell['column'], cell['period_start'], cell['period_end']) == (3, '2025-04-01', '2025-06-30')
    facts = comparative_facts(assessment, ticker='FICTIVE',issuer_id='DART:' + source['corp_code'])
    profit = next(f['fields'] for f in facts if f['fields']['metric']=='operating_income')
    assert set(profit['reported_value_basis']) == {'current','comparison'}
    assert profit['anomaly_cautions'] and not profit['recurrence_verified']
