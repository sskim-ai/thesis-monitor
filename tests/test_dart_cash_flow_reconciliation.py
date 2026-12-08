from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.canonical_monitoring_input import a_input, economic_context
from app.services.dart_cash_flow_reconciliation import reconcile
from app.services.production_model_transport import render_prompt
from app.services.production_monitoring_session import ProductionMonitoringSession, verify_model_input_files
from app.services.unified_snapshot_contract import digest
from scripts.m12cq_two_pass_contract import pass_a_leakage_scan
from test_m12dj_source_authority_preflight import fixture
from test_m12ds_r1_pass_a_axis_refs import schema

OCF = 'ifrs-full_CashFlowsFromUsedInOperatingActivities'
PPE = 'ifrs-full_PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities'
SUFFIX = '_ifrs-full_ConsolidatedAndSeparateFinancialStatementsAxis_ifrs-full_ConsolidatedMember'
DOC = '20241115001234'
FILE = dict(corp_code='00445566', ticker='ZX09', receipt_no=DOC, receipt_date='2024-11-15',
            report_code='11014', business_year=2024, correction=True)
PLAN = dict(issuer='00445566', cutoff='2024-11-29T07:00:00+00:00',
            security=dict(canonical_company_id='COMPANY', canonical_security_id='SECURITY'))
AVAILABLE_AT = '2024-11-29T07:15:00+00:00'
SOURCE_CLOCK = dict(finished_at='2024-11-29T07:05:00+00:00',
                    selected_at='2024-11-29T07:06:00+00:00',
                    cutoff=AVAILABLE_AT, query_cutoff=PLAN['cutoff'])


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
                     xml_source=dict(SOURCE_CLOCK, xml_sha256='1'*64),
                     cfs_source=dict(SOURCE_CLOCK, raw_sha256='2'*64))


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


def pass_a_source(flow):
    projection = {'fields': [], 'comparison_candidates': []}
    parent = dict(fact_id='comparison:licensed-parent', fact_type='earnings_comparison',
        interpretation_eligible=True, fields=dict(source_receipt=DOC, issuer_id=f"DART:{PLAN['issuer']}",
            source_ticker=FILE['ticker'], period_end='2024-09-30', prior_period_end='2023-09-30',
            statement_basis='consolidated'))
    packet = dict(source_time_domains=dict(business_window=dict(source_query_cutoff=PLAN['cutoff'],
        business_availability_cutoff=AVAILABLE_AT)), stocks=[dict(ticker=FILE['ticker'],
        fact_catalog=[parent], reported_cash_flow_context=flow)])
    view = dict(market='kr', ticker=FILE['ticker'], packet=packet,
        valuation_view={'security_id': PLAN['security']['canonical_security_id']}, projection=projection,
        selected_financial_owner=dict(owner_type='direct_opendart', issuer_identity=PLAN['issuer'],
            monitored_security=FILE['ticker'], selected_projection_sha256=digest(projection),
            selected_fact_ids=[parent['fact_id']]))
    parent_ref = 'canonical:' + parent['fact_id']
    chain = fixture(ticker=FILE['ticker'], grant=True, parent_uses=[['CONTEXT', 'PASS_A_ARCHETYPE']],
        rows=[dict(ref_id=parent_ref, category='earnings', label='neutral', statement='Observed operating earnings fell.')])
    return view, chain, parent_ref


def pass_a_request(view, chain, parent_ref):
    cf_ref = view['packet']['stocks'][0]['reported_cash_flow_context']['observations'][0]['observation_sha256']
    assessment = dict(facets=[
        dict(facet='PROFIT_ENGINE', reason='Operating losses remain relevant.', evidence_refs=[parent_ref]),
        dict(facet='CASH_AND_CAPITAL', reason='Cash conversion remains weak.', evidence_refs=[cf_ref]),
        dict(facet='EARNINGS_QUALITY', reason='Cash conversion qualifies the reported losses.',
             evidence_refs=[parent_ref, cf_ref])],
        risk_materiality=[dict(observation_id='fundamental-risk:report', assessment='ORDINARY_BURDEN',
            reason='Cash conversion is relevant context for the operating result.', evidence_refs=[parent_ref, cf_ref])])
    gate = a_input(view, chain['catalog'], chain['source_packet'], chain, {'pass_a_visibility_exclusions': []},
                   business_assessment=assessment)
    assert gate['receipt']['status'] == 'PASS', gate['receipt']
    return gate, assessment


def test_reconciled_cash_flow_reaches_pass_a_context_and_transmitted_prompt(tmp_path):
    flow = result()
    view, chain, parent_ref = pass_a_source(flow)
    original = deepcopy(view)
    gate, assessment = pass_a_request(view, chain, parent_ref)
    context = gate['model_context']
    assert context['business_assessment'] == assessment
    assert gate['receipt']['final_model_view_sha256'] == digest(context)
    cash_rows = {row['ref_id']: row['observation'] for row in context['filing_context_only']}
    assert set(cash_rows) == {row['observation_sha256'] for row in flow['observations']}
    cf_ref = flow['observations'][0]['observation_sha256']
    assert cash_rows[cf_ref]['value'] == -120_000
    assert cash_rows[cf_ref]['period_start'] == '2024-01-01'
    assert cash_rows[cf_ref]['period_end'] == '2024-09-30'
    assert cash_rows[cf_ref]['unit'] == 'KRW'
    assert cash_rows[cf_ref]['valuation_or_recurring_profit_eligible'] is False
    assert {row['ref_id'] for row in context['eligible_non_price_evidence']} == {parent_ref}
    assert {row['ref_id'] for row in context['source_use_projection']['source_permissions']} == {parent_ref}

    ticker = view['ticker']
    meta = dict(catalog=chain['catalog'], chain=chain, source_metadata=chain['source_packet']['decision_evidence'],
                source_generation_id=chain['source_generation_id'], execution_generation_id=chain['execution_generation_id'])
    internal = schema(context, meta)
    branches = internal['properties']['classifications']['properties'][ticker]['anyOf']
    fields = branches[0]['properties']
    assert len(branches) == 1 and fields['valuation_regime_tier']['const'] == 'UNRESOLVED'
    assert cf_ref in fields['archetype_context_refs']['items']['enum']
    assert cf_ref not in fields['archetype_supporting_claim_refs']['items']['enum']
    assert fields['tier_supporting_claim_refs']['maxItems'] == 0

    spec = dict(market='kr', batch=1, subjects=[ticker])
    session = SimpleNamespace(market='kr', gen=chain['execution_generation_id'],
        source_gen=chain['source_generation_id'], requests=tmp_path, batch_topology=lambda: [spec],
        decision_batch_topology=lambda: [spec], compact_model_input=True,
        _manual_source_owner=None, _verify_native_source=lambda: None)
    full = {ticker: context}
    request = ProductionMonitoringSession.capture(session, 'pass-a', spec, full, internal, 'Classify')
    folder = Path(request['directory'])
    assert verify_model_input_files(folder, request, internal) == full
    wire_context = request['payload']['input'][ticker]
    assert wire_context['business_assessment'] == assessment
    assert wire_context['filing_context_only'] == context['filing_context_only']
    assert pass_a_leakage_scan([wire_context])['status'] == 'PASS'
    wire_receipt = json.loads((folder / 'wire-projection.json').read_bytes())
    assert set(wire_receipt['retained_refs']) >= set(cash_rows)
    prompt = render_prompt(request['payload'], 'A')
    assert cf_ref.encode() in prompt and '-120000' in prompt.decode()
    assert view == original


@pytest.mark.parametrize('fault', ['missing_parent', 'different_filing', 'different_issuer',
                                   'different_security', 'late', 'tampered'])
def test_pass_a_withholds_cash_flow_without_the_bound_parent_and_source(fault):
    view, chain, parent_ref = pass_a_source(result())
    stock = view['packet']['stocks'][0]
    observation = stock['reported_cash_flow_context']['observations'][0]
    if fault == 'missing_parent':
        stock['fact_catalog'] = []
    elif fault == 'different_filing':
        stock['fact_catalog'][0]['fields']['source_receipt'] = '20241115009999'
    elif fault == 'different_issuer':
        view['selected_financial_owner']['issuer_identity'] = '99999999'
    elif fault == 'different_security':
        view['valuation_view']['security_id'] = 'DIFFERENT_SHARE_CLASS'
    elif fault == 'late':
        observation['xml_source']['finished_at'] = '2024-11-29T07:16:00+00:00'
        observation['observation_sha256'] = digest({k: v for k, v in observation.items() if k != 'observation_sha256'})
    else:
        observation['value'] = -12
    gate, assessment = pass_a_request(view, chain, parent_ref)
    context = gate['model_context']
    assert observation['observation_sha256'] not in {row['ref_id'] for row in context.get('filing_context_only', ())}
    assert context['business_assessment'] == dict(facets=assessment['facets'][:1], risk_materiality=[])
