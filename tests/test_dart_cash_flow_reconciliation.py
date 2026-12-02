from copy import deepcopy

import pytest

from app.services.canonical_monitoring_input import economic_context
from app.services.dart_cash_flow_reconciliation import reconcile
from app.services.unified_snapshot_contract import digest

OCF = 'ifrs-full_CashFlowsFromUsedInOperatingActivities'
PPE = 'ifrs-full_PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities'
SUFFIX = '_ifrs-full_ConsolidatedAndSeparateFinancialStatementsAxis_ifrs-full_ConsolidatedMember'
DOC = '20241115001234'
FILE = dict(corp_code='00445566', ticker='ZX09', receipt_no=DOC, receipt_date='2024-11-15',
            report_code='11014', business_year=2024, correction=True)
PLAN = dict(issuer='00445566', cutoff='2024-11-29T07:00:00+00:00',
            security=dict(canonical_company_id='COMPANY', canonical_security_id='SECURITY'))


def make_xml():
    return f'''<DOCUMENT><DOCUMENT-NAME ACODE="11013">분기보고서</DOCUMENT-NAME>
<COMPANY-NAME AREGCIK="00445566">Synthetic issuer</COMPANY-NAME><BODY>
<COVER>제 35 기<TU AUNIT="PERIODFROM" AUNITVALUE="20240101"></TU>
<TU AUNIT="PERIODTO" AUNITVALUE="20240930"></TU></COVER>
<TABLE-GROUP ACLASS="{{XBRL}}CF_C"><TITLE>2-4. 연결 현금흐름표</TITLE>
<TABLE><TR><TE>연결 현금흐름표</TE></TR>
<TR><TE>제 35 기 3분기 2024.01.01 부터 2024.09.30 까지</TE></TR>
<TR><TE>제 34 기 3분기 2023.01.01 부터 2023.09.30 까지</TE></TR>
<TR><TE>(단위 : 천원)</TE></TR>
</TABLE><TABLE><TR><TH></TH><TH>제 35 기 3분기</TH><TH>제 34 기 3분기</TH></TR>
<TR><TE>영업활동현금흐름</TE>
<TE ACODE="{OCF}" ACONTEXT="CFY2024dTQA{SUFFIX}">(120)</TE>
<TE ACODE="{OCF}" ACONTEXT="PFY2023dTQA{SUFFIX}">0</TE></TR>
<TR><TE>유형자산의 취득</TE>
<TE ACODE="{PPE}" ACONTEXT="CFY2024dTQA{SUFFIX}">(40)</TE>
<TE ACODE="{PPE}" ACONTEXT="PFY2023dTQA{SUFFIX}">10</TE></TR></TABLE>
</TABLE-GROUP></BODY></DOCUMENT>'''.encode()


def result(xml=None, rows=None):
    rows = rows if rows is not None else [
        dict(sj_div='CF', account_id=OCF, currency='KRW', thstrm_amount='-120000', frmtrm_amount='0'),
        dict(sj_div='CF', account_id=PPE, currency='KRW', thstrm_amount='40000', frmtrm_amount='10000')]
    return reconcile(xml or make_xml(), rows, filing=FILE, plan=PLAN,
                     xml_source=dict(xml_sha256='1'*64), cfs_source=dict(raw_sha256='2'*64))


def economic_for(flow):
    projection = {'fields': [], 'comparison_candidates': []}
    view = dict(ticker='ZX09', valuation_view={'security_id': 'SECURITY'}, projection=projection,
        packet={'stocks': [dict(ticker='ZX09', reported_cash_flow_context=flow)]},
        selected_financial_owner=dict(selected_projection_sha256=digest(projection),
                                      monitored_security='ZX09'))
    return economic_context(view, dict(source_use_projection=dict(source_permissions=[]), decision_evidence=[]),
                            classification={'archetype': 'INSURANCE'})


def test_reconciled_cash_flow_remains_context_only_inside_economic_projection():
    flow = result()
    assert not flow['denied'] and len(flow['observations']) == 4
    ocf, prev, ppe, _ = flow['observations']
    assert (ocf['value'], prev['value'], ppe['value']) == (-120_000, 0, 40_000)
    assert ocf['period_start'] == '2024-01-01' and ocf['period_end'] == '2024-09-30'
    assert ocf['period_role'] == 'year_to_date_cumulative'
    assert ppe['xml_reported_krw_decimal'] == '-40000' and ppe['xml_unit_scale'] == 1000
    assert ocf['selected_filing']['correction'] is True
    assert all(not row['authority']['valuation_denominator'] for row in flow['observations'])
    ctx = economic_for(flow)
    assert {item['kind'] for item in ctx['observations']} == {'REPORTED_ABSOLUTE_CONTEXT_ONLY'}
    assert all(not item['observation']['valuation_or_recurring_profit_eligible'] for item in ctx['observations'])
    comparisons = [relation for relation in ctx['relationships']
                   if relation['kind'] == 'REPORTED_CASH_FLOW_SAME_FISCAL_PERIOD']
    cash_variation = comparisons[0]
    assert cash_variation['change'] == -120_000
    assert (cash_variation['prior_state'], cash_variation['current_state']) == ('ZERO', 'NEGATIVE')
    assert 'growth_pct' not in cash_variation
    delta = [relation for relation in ctx['relationships']
             if relation['kind'] == 'OPERATING_CASH_FLOW_MINUS_PPE_CASH_ACQUISITION'][0]
    assert delta['value'] == -160_000 and delta['label'] == '영업현금흐름−유형자산 현금취득액'
    assert {ref for rel in ctx['relationships'] for ref in rel['source_refs']} == {
        item['ref_id'] for item in ctx['observations']}
    tampered = deepcopy(flow)
    tampered['observations'][0]['value'] = -12
    invalid = economic_for(tampered)
    assert len(invalid['observations']) == 3
    assert all(ocf['observation_sha256'] not in row['source_refs'] for row in invalid['relationships'])


@pytest.mark.parametrize(('old', 'new', 'expected'), [
    ('2024.01.01', '2024.07.01', 'DART_CF_CURRENT_PERIOD_UNVERIFIED'),
    ('(120)', '(121)', 'DART_CF_XML_JSON_AMOUNT_MISMATCH'),
    ('CF_C', 'CF_S', 'DART_CF_PRIMARY_TABLE_NOT_UNIQUE'),
    ('단위 : 천원', '단위 : 백만원', 'DART_CF_XML_JSON_AMOUNT_MISMATCH'),
    ('CFY2024dTQA', 'CFY2023dTQA', 'DART_CF_CONSOLIDATED_TOTAL_CONTEXT_UNVERIFIED'),
])
def test_wrong_period_amount_scope_or_scale_does_not_create_an_observation(old, new, expected):
    replay = result(make_xml().replace(old.encode(), new.encode()))
    assert expected in {d['reason'] for d in replay['denied']}
    assert not any(row['metric'] == 'operating_cash_flow' and row['current_prior_role'] == 'current'
                   for row in replay['observations'])
    assert not any(r['kind'] == 'OPERATING_CASH_FLOW_MINUS_PPE_CASH_ACQUISITION' and r['role'] == 'current'
                   for r in replay['relationships'])


def test_scope_requires_primary_concepts_and_does_not_add_components():
    rows = [
        dict(sj_div='CF', account_id='ifrs-full_CashFlowsFromUsedInOperations', currency='KRW',
             thstrm_amount='-120000', frmtrm_amount='0'),
        dict(sj_div='CF', account_id='ifrs-full_CashFlowsFromUsedInInvestingActivities', currency='KRW',
             thstrm_amount='40000', frmtrm_amount='10000'),
    ]
    flow = result(rows=rows)
    assert not flow['observations'] and not flow['relationships']
    assert {r['reason'] for r in flow['denied']} == {'DART_CF_JSON_TOTAL_NOT_UNIQUE'}
