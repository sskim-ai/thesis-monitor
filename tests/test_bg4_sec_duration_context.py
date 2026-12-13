"""SEC reported duration components remain context and retain existing refs."""
from copy import deepcopy
from datetime import timedelta
import json
from types import SimpleNamespace

import pytest

from app.services.bounded_financial_projection import _sec_context_fields
from app.services.canonical_monitoring_input import economic_context, pass_a_filing_context
from app.services.reported_earnings_context import (
    SEC_DURATION_CONCEPTS, verified_sec_duration_comparatives, with_earnings_reference_index,
)
from app.services.unified_snapshot_contract import digest


PLAN = dict(provider='sec_edgar', market='us', ticker='EXAMPLE', issuer='123',
            cutoff='2026-11-28T05:00:00+00:00',
            security=dict(canonical_company_id='CIK:123', canonical_security_id='NYSE:EXAMPLE'))
FILING = dict(accessionNumber='0000000123-26-000001', filingDate='2026-11-03',
              reportDate='2026-09-30', form='10-Q')


def source(*, mutate=None):
    current = dict(accn=FILING['accessionNumber'], filed=FILING['filingDate'], form='10-Q',
                   fp='Q3', fy=2026, start='2026-07-01', end='2026-09-30')
    prior = dict(current, start='2025-07-01', end='2025-09-30')
    values = {'GrossProfit': (130, 100), 'ProfitLoss': (30, 20), 'NetIncomeLoss': (26, 18),
              'SellingGeneralAndAdministrativeExpense': (55, 60),
              'NetCashProvidedByUsedInOperatingActivities': (-70, -30),
              'PaymentsToAcquirePropertyPlantAndEquipment': (90, 80)}
    facts = {concept: {'units': {'USD': [dict(current, val=a), dict(prior, val=b)]}}
             for concept, (a, b) in values.items()}
    for concept in ('NetCashProvidedByUsedInOperatingActivities', 'PaymentsToAcquirePropertyPlantAndEquipment'):
        for row in facts[concept]['units']['USD']:
            row['start'] = row['start'][:4] + '-01-01'
    if mutate:
        mutate(facts)
    payload = dict(cik=123, facts={'us-gaap': facts})
    projection = dict(fields=[], comparison_candidates=[], plan_sha256=digest(PLAN))
    raw = json.dumps(payload).encode()
    fields, denied = _sec_context_fields(PLAN, FILING, raw, True, business_analysis_fields=True,
        original_projection_sha256=digest(projection), projection_fields=[])
    # A real current reported period parent, independent of the extra metrics.
    parent = dict(fact_id='earnings:example', fact_type='earnings_comparison', fields=dict(
        issuer_id='CIK:123', source_ticker='EXAMPLE', source_receipt=FILING['accessionNumber'],
        period_start='2026-07-01', period_end=FILING['reportDate'], prior_period_start='2025-07-01',
        prior_period_end='2025-09-30', currency='USD', statement_basis='sec_companyfacts_entity_wide'))
    stock = dict(ticker='EXAMPLE', fact_catalog=[parent], reported_absolute_context_fields=fields)
    view = dict(market='us', ticker='EXAMPLE', projection=projection,
        packet=dict(stocks=[stock], source_time_domains=dict(business_window=dict(
            source_query_cutoff=PLAN['cutoff'], business_availability_cutoff=PLAN['cutoff']))),
        valuation_view={'security_id': 'NYSE:EXAMPLE'}, selected_financial_owner=dict(owner_type='direct_sec',
            issuer_identity='123', monitored_security='EXAMPLE', selected_projection_sha256=digest(projection)))
    final = dict(eligible_non_price_evidence=[{'ref_id': 'canonical:earnings:example'}],
                 source_use_projection={'source_permissions': [dict(ref_id='canonical:earnings:example',
                    allowed_uses=['PASS_A_ARCHETYPE'], prohibited_uses=[])]})
    return view, fields, denied, raw, final


def context(view):
    return with_earnings_reference_index(economic_context(view,
        dict(decision_evidence=[], source_use_projection={'source_permissions': []}), {}))


def test_new_components_and_own_duration_pairs_reach_economic_and_pass_a():
    view, fields, denied, raw, final = source()
    e = context(view)
    numeric = {row['ref_id']: row for row in e['observations']}
    refs = set(numeric)
    a = pass_a_filing_context(view, final)
    assert {row['ref_id'] for row in a} == refs
    assert len(verified_sec_duration_comparatives(view, view['packet']['stocks'][0])) == 6
    assert len(e['relationships']) == 6
    for pair in e['relationships']:
        assert set(pair['source_refs']) <= refs
        assert pair['normalized_growth_eligible'] is False
        assert pair['scope'] == 'SAME_FILING_CONTEXT_NOT_INDEPENDENT_DIRECTION_OR_VALUATION'
        assert 'growth_pct' not in pair and 'operating_income' != pair['metric']
    cf = next(pair for pair in e['relationships'] if pair['metric'] == 'operating_cashflow')
    assert cf['current']['period_start'] == '2026-01-01'
    assert cf['prior']['period_start'] == '2025-01-01'
    assert (cf['current_value'], cf['prior_value']) == (-70, -30)
    assert {'GROSS_PROFIT', 'TOTAL_NET_INCOME', 'ATTRIBUTABLE_NET_INCOME',
            'OPERATING_EXPENSE_COMPONENTS'} <= e['earnings_reference_index']['component_refs'].keys()
    old, _ = _sec_context_fields(PLAN, FILING, raw, True, business_analysis_fields=False)
    by_ref = {r['normalized_hash']: r for r in fields}
    assert all(by_ref[r['normalized_hash']] == r for r in old)
    assert not view['projection']['comparison_candidates']
    assert view['valuation_view'] == {'security_id': 'NYSE:EXAMPLE'}


@pytest.mark.parametrize('fault', ['prior_accession', 'prior_unit', 'prior_duration', 'prior_duplicate', 'prior_fiscal'])
def test_bad_comparative_stays_field_local_and_current_remains(fault):
    def mutate(facts):
        rows = facts['GrossProfit']['units']['USD']
        if fault == 'prior_accession': rows[1]['accn'] = '0000000123-25-000001'
        elif fault == 'prior_unit': facts['GrossProfit']['units']['EUR'] = [rows.pop()]
        elif fault == 'prior_duration': rows[1]['start'] = '2025-01-01'
        elif fault == 'prior_duplicate': rows.append(dict(rows[1], val=105))
        else: rows[1]['fy'] = 2025
    view, _, denied, _, _ = source(mutate=mutate)
    rows = [r['observation'] for r in context(view)['observations'] if r['observation'].get('metric') == 'gross_profit']
    assert len(rows) == 1 and rows[0]['current_prior_role'] == 'current'
    assert any(r['metric'] == 'gross_profit' for r in denied)
    assert len(context(view)['relationships']) == 5


def test_canonical_period_is_not_replaced_even_when_other_period_is_added():
    _, _, _, raw, _ = source()
    # An existing current period, whether selected or denied, is owned already.
    existing = dict(metric='net_income', source_document_id=FILING['accessionNumber'],
                    period_start='2026-07-01', period_end=FILING['reportDate'],
                    normalized_hash='existing-current-reference')
    fields, _ = _sec_context_fields(PLAN, FILING, raw, True, business_analysis_fields=True,
                                   original_projection_sha256='0' * 64, projection_fields=[existing])
    assert all(row['metric'] != 'net_income' for row in fields)
    assert existing['normalized_hash'] == 'existing-current-reference'


def test_foreign_issuer_is_rejected_before_optional_fields():
    _, _, _, raw, _ = source()
    payload = json.loads(raw)
    payload['cik'] = 456
    with pytest.raises(ValueError, match='issuer_mismatch'):
        _sec_context_fields(PLAN, FILING, json.dumps(payload).encode(), True, business_analysis_fields=True)


def test_raw_source_to_real_preflight_and_business_core_wire(tmp_path, monkeypatch):
    """Synthetic HTTP fixture through actual owners and actual combined request builder."""
    from tests import rev8_source_fixtures as fixtures
    from tests.rev10_source_fixtures import wire_clock
    from tests.test_unified_stock_acquisition import plan as stock_plan
    from tests.test_reported_business_native_projection import window
    from scripts.r2b_r9_full_fresh_requalification import prepare_fresh_subject
    from app.services.integrated_business_core import build_request_parts
    original = fixtures._companyfacts_payload
    def payload(ticker, concepts):
        result = original(ticker, concepts)
        anchors = result['facts']['us-gaap']['Revenues']['units']['USD']
        for concept in SEC_DURATION_CONCEPTS:
            result['facts']['us-gaap'][concept] = {'units': {'USD': [dict(row,
                val=30 if row['start'].startswith('2026') else 20) for row in anchors]}}
        return result
    monkeypatch.setattr(fixtures, '_companyfacts_payload', payload)
    plan = stock_plan.__wrapped__()
    with wire_clock(plan.frozen_at + timedelta(seconds=4)):
        inputs = fixtures.fresh_inputs(tmp_path, 'CORZ', verified_identity=True, plan=plan)
    inputs.update(reported_comparison_business=True, source_window=window(plan))
    output = prepare_fresh_subject(inputs, execution_generation_id='sec-duration-wire-test')
    prepared = output['prepared']; ticker = prepared['view']['ticker']; chain = prepared['initial_chain']
    session = SimpleNamespace(gen='sec-duration-wire-test', source_gen=chain['source_generation_id'], market='us',
        prepared={ticker: prepared}, chains={ticker: chain}, catalogs={ticker: prepared['catalog']},
        subjects={ticker: prepared['subject']}, limitation_subjects=frozenset(),
        fresh_stocks={ticker: output['stock']}, valuation_context=lambda _: None,
        chain=lambda _: None)
    contexts, schema, prompt = build_request_parts(session, dict(subjects=[ticker], market='us', batch=1))
    actual = contexts[ticker]
    econ = actual['economic_context']
    pairs = [p for p in econ['relationships'] if p['kind'] == 'REPORTED_DURATION_COMPARISON_CONTEXT_ONLY']
    assert pairs and 'GROSS_PROFIT' in econ['earnings_reference_index']['component_refs']
    a_refs = {r['ref_id'] for r in actual['classification_input']['filing_context_only']}
    assert all(set(p['source_refs']) <= a_refs for p in pairs)
    directional = {o['source_ref'] for o in actual['observed_propositions'].values()}
    assert all(not set(p['source_refs']) & directional for p in pairs)
    assert 'Gross profit less SG&A is not a reported operating-profit' in prompt
    assert 'classifications' in schema['properties']
    assert output['readiness']['status'] == 'PASS'


def test_crowded_filing_keeps_cash_cause_with_acquisition_and_consolidation_timing():
    from app.services.reported_filing_context import _MAX_EXCERPT_BYTES, extract_filing, select_observations
    timing = 'On July 2, 2025, the Company completed the acquisition of Example Holdings.'
    inclusion = 'The consolidated statements of income include results of the acquired business from the date of acquisition.'
    cash = ('Operating: Cash used for operating activities was $230 million for the nine months ended '
            'September 30, 2026. The increase was primarily driven by changes in working capital.')
    paragraphs = [f'Net income increased due to stronger pricing and cash returns for product group {i}.'
                  for i in range(180)] + [timing, inclusion, cash]
    raw = ''.join('<p>' + p + '</p>' for p in paragraphs).encode()
    selected = select_observations(*extract_filing(PLAN, FILING, 'fixture.htm', raw))
    quotes = [row['observation']['excerpt'] for row in selected]
    assert all(sentence in quotes for sentence in (timing, inclusion, cash))
    assert len(selected) < len(paragraphs)
    assert sum(len(json.dumps(row, ensure_ascii=False, sort_keys=True).encode()) for row in selected) <= _MAX_EXCERPT_BYTES
