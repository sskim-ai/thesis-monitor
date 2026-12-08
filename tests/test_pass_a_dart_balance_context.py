from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.services.bounded_financial_projection import field_record
from app.services.canonical_monitoring_input import a_input
from app.services.kr_financial_lineage_service import opendart_field_lineage
from app.services.production_model_transport import render_prompt
from app.services.production_monitoring_session import ProductionMonitoringSession, verify_model_input_files
from app.services.unified_snapshot_contract import digest
from test_dart_cash_flow_reconciliation import AVAILABLE_AT, DOC, FILE, PLAN, pass_a_source, result
from test_m12ds_r1_pass_a_axis_refs import schema


def balance_source():
    view, chain, parent_ref = pass_a_source(result())
    stock = view['packet']['stocks'][0]
    parent = stock['fact_catalog'][0]['fields']
    parent['currency'] = 'KRW'
    raw_sha = '2' * 64
    view['projection']['fields'] = [dict(
        metric='revenue', ticker=FILE['ticker'], canonical_security_id='SECURITY', canonical_company_id='COMPANY',
        provider_issuer_id=PLAN['issuer'], source_provider='opendart', statement_basis='consolidated', currency='KRW',
        current_prior_role='current', formal_state='FORMAL', context_eligible=True, quality_errors=[],
        source_document_id=DOC, period_end=parent['period_end'], filing_date=FILE['receipt_date'],
        raw_artifact_sha256=raw_sha)]
    view['selected_financial_owner']['selected_projection_sha256'] = digest(view['projection'])
    occurrence = dict(corp_code=PLAN['issuer'], rcept_no=DOC, reprt_code=FILE['report_code'], bsns_year='2024',
                      fs_div='CFS', sj_div='BS', account_id='ifrs-full_Inventories', account_nm='재고자산',
                      account_detail='-', ord='3', currency='KRW', thstrm_amount='120000')
    lineage = opendart_field_lineage(occurrence, logical_field='inventory', report_code=FILE['report_code'],
                                    source_column='thstrm_amount', selected=True, requested_fs_div='CFS')
    row = field_record({**PLAN, 'ticker': FILE['ticker'], 'provider': 'opendart'}, metric='inventory',
        value=lineage['amount'], lineage=dict(source_document_id=DOC, source_document_type=FILE['report_code'],
            filing_date=FILE['receipt_date'], occurrence_id=lineage['source_row_identity'],
            semantic=occurrence['account_id'], period_start=lineage['amount_period_start'],
            period_end=lineage['amount_period_end'], period_role=lineage['amount_period_type'], period_kind='instant',
            statement_basis='consolidated', currency='KRW', unit='KRW', unit_scale=1,
            exact_source_occurrence=occurrence, original_lineage=lineage, consolidation_explicitly_proven=True),
        quality=[], raw_sha=raw_sha, role='current', allow_instant=True)
    stock['reported_absolute_context_fields'] = [row]
    view['packet_sha256'] = digest(view['packet'])
    return view, chain, parent_ref, row


def run(view, chain, parent, ref, *, excluded=()):
    assessment = dict(facets=[dict(facet='CASH_AND_CAPITAL', reason='재고 및 비교 손익을 함께 본다.',
                                 evidence_refs=[parent, ref])], risk_materiality=[])
    gate = a_input(view, chain['catalog'], chain['source_packet'], chain,
        {'pass_a_visibility_exclusions': excluded}, business_assessment=assessment)
    assert gate['receipt']['status'] == 'PASS'
    return gate['model_context'], gate['receipt'], assessment


def test_reported_dart_balance_reaches_the_actual_a_wire_as_context_only(tmp_path):
    view, chain, parent, row = balance_source()
    original = deepcopy(view)
    ref = row['normalized_hash']
    context, receipt, accepted = run(view, chain, parent, ref)
    assert view == original
    assert receipt['final_model_view_sha256'] == digest(context)
    assert context['business_assessment'] == accepted
    assert receipt['business_context_coverage']['facets'] == dict(expected=1, transferred=1, excluded=0,
        rows=[dict(key='CASH_AND_CAPITAL', source_refs=[parent, ref], status='TRANSFERRED')])
    balances = [item['observation'] for item in context['filing_context_only'] if item['ref_id'] == ref]
    [observation] = balances
    assert (observation['metric'], observation['value'], observation['period_kind'],
            observation['business_availability_cutoff']) == ('inventory', 120_000, 'instant', AVAILABLE_AT)
    assert observation['valuation_or_recurring_profit_eligible'] is False
    assert {item['ref_id'] for item in context['eligible_non_price_evidence']} == {parent}
    assert {item['ref_id'] for item in context['source_use_projection']['source_permissions']} == {parent}
    meta = dict(catalog=chain['catalog'], chain=chain, source_metadata=chain['source_packet']['decision_evidence'],
                source_generation_id=chain['source_generation_id'], execution_generation_id=chain['execution_generation_id'])
    internal = schema(context, meta)
    ticker = view['ticker']
    [branch] = internal['properties']['classifications']['properties'][ticker]['anyOf']
    fields = branch['properties']
    assert ref in fields['archetype_context_refs']['items']['enum']
    assert ref not in fields['archetype_supporting_claim_refs']['items']['enum']
    assert fields['tier_supporting_claim_refs']['maxItems'] == 0
    spec = dict(market='kr', batch=1, subjects=[ticker])
    session = SimpleNamespace(market='kr', gen=chain['execution_generation_id'],
        source_gen=chain['source_generation_id'], requests=tmp_path, batch_topology=lambda: [spec],
        decision_batch_topology=lambda: [spec], compact_model_input=True,
        _manual_source_owner=None, _verify_native_source=lambda: None)
    request = ProductionMonitoringSession.capture(session, 'pass-a', spec, {ticker: context}, internal, 'Classify')
    assert verify_model_input_files(tmp_path/'pass-a'/'kr'/'batch-01', request, internal) == {ticker: context}
    assert request['payload']['input'][ticker]['business_assessment'] == accepted
    assert ref.encode() in render_prompt(request['payload'], 'A')


@pytest.mark.parametrize(('changes', 'reason'), [
    ({'canonical_security_id': 'wrong-security'}, 'DART_CONTEXT_ISSUER_OR_SECURITY_MISMATCH'),
    ({'currency': 'USD', 'unit': 'USD'}, 'DART_CONTEXT_CURRENCY_OR_UNIT_MISMATCH'),
    ({'period_start': '2024-06-30', 'period_end': '2024-06-30'}, 'DART_CONTEXT_PARENT_OR_RAW_SOURCE_UNBOUND'),
    ({'received_at': '2024-11-29T07:15:01+00:00'}, 'DART_CONTEXT_CUTOFF_OR_PERIOD_UNVERIFIED'),
    ({'raw_artifact_sha256': '0' * 64}, 'DART_CONTEXT_PARENT_OR_RAW_SOURCE_UNBOUND'),
    ({'value': 999}, 'DART_CONTEXT_ORIGINAL_LINEAGE_MISMATCH'),
])
def test_dart_ineligible_context_includes_exact_exclusion_reason(changes, reason):
    view, chain, parent, row = balance_source()
    row.update(changes)
    row.pop('normalized_hash')
    ref = row['normalized_hash'] = digest(row)
    view['packet_sha256'] = digest(view['packet'])
    context, receipt, _ = run(view, chain, parent, ref)
    assert not context['business_assessment']['facets']
    assert ref not in {item['ref_id'] for item in context['filing_context_only']}
    assert receipt['business_context_exclusions'][ref] == reason
    assert receipt['business_context_coverage']['facets'] == dict(expected=1, transferred=0, excluded=1,
        rows=[dict(key='CASH_AND_CAPITAL', source_refs=[parent, ref], status='EXCLUDED', exclusion={ref: reason})])


def test_dart_hash_tamper_and_explicit_source_exclusion_are_distinct():
    view, chain, parent, row = balance_source()
    ref = row['normalized_hash']
    context, receipt, _ = run(view, chain, parent, ref, excluded=[ref])
    assert not context['business_assessment']['facets']
    assert receipt['business_context_exclusions'][ref] == 'A_EXPLICIT_SOURCE_EXCLUSION'
    row['value'] = 999
    view['packet_sha256'] = digest(view['packet'])
    context, receipt, _ = run(view, chain, parent, ref)
    assert not context['business_assessment']['facets']
    assert receipt['business_context_exclusions'][ref] == 'DART_CONTEXT_OBSERVATION_HASH_MISMATCH'
