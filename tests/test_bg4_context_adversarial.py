"""Independent negative cases for optional SEC context, never full Source proof."""
import json

import pytest

from app.services.bounded_financial_projection import _sec_context_fields, field_record
from app.services.canonical_monitoring_input import pass_a_filing_context
from app.services.reported_filing_context import extract_filing
from app.services.unified_snapshot_contract import digest


PLAN = dict(provider='sec_edgar', market='us', ticker='EXAMPLE', issuer='123', cutoff='2026-11-28',
            security=dict(canonical_company_id='CIK:123', canonical_security_id='NYSE:EXAMPLE'))
FILING = dict(accessionNumber='0000000123-26-000001', filingDate='2026-11-03',
              reportDate='2026-09-30', form='10-Q')


def raw_payload():
    current = dict(accn=FILING['accessionNumber'], filed=FILING['filingDate'], form='10-Q',
                   fp='Q3', fy=2026, start='2026-07-01', end='2026-09-30')
    prior = dict(current, start='2025-07-01', end='2025-09-30')
    concepts = {
        'GrossProfit': (900, 700), 'NetIncomeLoss': (120, 100), 'ProfitLoss': (150, 110),
        'NetCashProvidedByUsedInOperatingActivities': (-180, -120),
    }
    facts = {concept: {'units': {'USD': [dict(current, val=values[0]), dict(prior, val=values[1])]}}
             for concept, values in concepts.items()}
    facts['NetCashProvidedByUsedInOperatingActivities']['units']['USD'][0]['start'] = '2026-01-01'
    facts['NetCashProvidedByUsedInOperatingActivities']['units']['USD'][1]['start'] = '2025-01-01'
    return dict(cik=123, facts={'us-gaap': facts})


def project_context(payload=None, *, filing=None, projection=None):
    filing = FILING if filing is None else filing
    projection = projection or dict(fields=[], comparison_candidates=[], plan_sha256=digest(PLAN))
    fields, denied = _sec_context_fields(PLAN, filing, json.dumps(payload or raw_payload()).encode(), True,
        business_analysis_fields=True, original_projection_sha256=digest(projection),
        projection_fields=projection['fields'])
    parent = dict(metric='revenue', source_receipt=FILING['accessionNumber'], period_end='2026-09-30',
                  prior_period_end='2025-09-30', prior_period_start='2025-07-01', currency='USD',
                  statement_basis='sec_companyfacts_entity_wide', issuer_id='CIK:123', source_ticker='EXAMPLE')
    stock = dict(ticker='EXAMPLE', fact_catalog=[dict(fact_type='earnings_comparison', fact_id='revenue', fields=parent)],
                 reported_absolute_context_fields=fields)
    view = dict(market='us', ticker='EXAMPLE', projection=projection,
        packet=dict(stocks=[stock], source_time_domains=dict(business_window=dict(
            source_query_cutoff='2026-11-28T05:00:00+00:00', business_availability_cutoff='2026-11-28T05:10:00+00:00'))),
        valuation_view={'security_id': 'NYSE:EXAMPLE'}, selected_financial_owner=dict(owner_type='direct_sec',
            issuer_identity='123', monitored_security='EXAMPLE', selected_projection_sha256=digest(projection)))
    return view, fields, denied


def a_rows(view):
    return pass_a_filing_context(view, dict(eligible_non_price_evidence=[{'ref_id': 'canonical:revenue'}],
        source_use_projection={'source_permissions': [dict(ref_id='canonical:revenue', allowed_uses=['PASS_A_ARCHETYPE'])]}))


def observations(rows, metric):
    return [row['observation'] for row in rows if row['observation'].get('metric') == metric]


@pytest.mark.parametrize('mutation', ['prior-unit', 'prior-accession', 'prior-dimensions', 'duplicate-prior', 'missing-prior'])
def test_bad_prior_is_local_and_never_removes_the_current_amount(mutation):
    payload = raw_payload()
    units = payload['facts']['us-gaap']['GrossProfit']['units']
    rows = units['USD']
    if mutation == 'prior-unit':
        units['EUR'] = [rows.pop()]
    elif mutation == 'prior-accession':
        rows[1]['accn'] = '0000000123-25-000001'
    elif mutation == 'prior-dimensions':
        rows[1]['dimensions'] = {'segment': 'OTHER'}
    elif mutation == 'duplicate-prior':
        rows.append(dict(rows[1], val=701))
    else:
        rows.pop()
    view, fields, denied = project_context(payload)
    visible = a_rows(view)
    assert [(row['current_prior_role'], row['value']) for row in observations(visible, 'gross_profit')] == [('current', 900)]
    assert len(observations(visible, 'owners_parent_net_income')) == 2
    assert any(row['metric'] == 'gross_profit' for row in denied)
    assert not view['projection']['comparison_candidates']


def test_same_filing_quarter_income_and_nine_month_cashflow_never_form_cross_period_pairs():
    view, _, _ = project_context()
    rows = a_rows(view)
    income = observations(rows, 'owners_parent_net_income')
    cash = observations(rows, 'operating_cashflow')
    assert {(r['period_start'], r['period_end']) for r in income} == {
        ('2026-07-01', '2026-09-30'), ('2025-07-01', '2025-09-30')}
    assert {(r['period_start'], r['period_end']) for r in cash} == {
        ('2026-01-01', '2026-09-30'), ('2025-01-01', '2025-09-30')}
    assert {r['period_role'] for r in cash} == {'year_to_date_cumulative'}
    assert {r['period_role'] for r in income} == {'reported_quarter_duration'}
    assert not observations(rows, 'operating_income')
    assert all(r['valuation_or_recurring_profit_eligible'] is False for r in (*cash, *income))


def test_parent_and_total_income_are_distinct_original_observations():
    view, _, _ = project_context()
    rows = a_rows(view)
    assert {(r['semantic'], r['value']) for r in observations(rows, 'net_income')} == {
        ('us-gaap:ProfitLoss', 150), ('us-gaap:ProfitLoss', 110)}
    assert {(r['semantic'], r['value']) for r in observations(rows, 'owners_parent_net_income')} == {
        ('us-gaap:NetIncomeLoss', 120), ('us-gaap:NetIncomeLoss', 100)}


def test_existing_total_income_projection_and_pair_refs_keep_precedence():
    payload = raw_payload()
    raw = json.dumps(payload).encode()
    from app.services.unified_run_artifacts import sha256_bytes
    existing = []
    for index, item in enumerate(payload['facts']['us-gaap']['ProfitLoss']['units']['USD']):
        lineage = dict(source_document_id=item['accn'], source_document_type=item['form'], filing_date=item['filed'],
            occurrence_id=f'facts.us-gaap.ProfitLoss.units.USD[{index}]', semantic='us-gaap:ProfitLoss',
            period_start=item['start'], period_end=item['end'], period_role='reported_quarter_duration',
            period_kind='duration', statement_basis='sec_companyfacts_entity_wide', currency='USD', unit='USD',
            unit_scale=1, exact_source_occurrence=item, fiscal_year=item['fy'], fiscal_period=item['fp'])
        existing.append(field_record(PLAN, metric='net_income', value=item['val'], lineage=lineage,
            quality=[], raw_sha=sha256_bytes(raw), role='current' if index == 0 else 'comparative'))
    refs = [r['normalized_hash'] for r in existing]
    projection = dict(fields=existing, plan_sha256=digest(PLAN),
                      comparison_candidates=[dict(metric='net_income', current_ref=refs[0], prior_ref=refs[1])])
    before = digest(projection)
    view, additions, _ = project_context(payload, projection=projection)
    assert digest(view['projection']) == before
    assert not [row for row in additions if row['metric'] == 'net_income']
    result = [r for r in a_rows(view) if r['observation'].get('metric') == 'net_income']
    assert {r['ref_id'] for r in result} == set(refs)
    assert {r['observation']['value'] for r in result} == {150, 110}


@pytest.mark.parametrize('changes', [{'val': float('nan')}, {'dimensions': {'segment': 'OTHER'}}, {'fy': True}])
def test_bad_new_current_field_does_not_remove_unrelated_existing_context(changes):
    payload = raw_payload()
    payload['facts']['us-gaap']['GrossProfit']['units']['USD'][0].update(changes)
    view, _, denied = project_context(payload)
    rows = a_rows(view)
    assert not observations(rows, 'gross_profit')
    assert len(observations(rows, 'owners_parent_net_income')) == 2
    assert len(observations(rows, 'operating_cashflow')) == 2
    assert any(row['metric'] == 'gross_profit' for row in denied)


def test_source_document_without_eligible_current_parent_does_not_enter_pass_a():
    payload = raw_payload()
    other = dict(FILING, accessionNumber='0000000123-26-000002')
    for concept in payload['facts']['us-gaap'].values():
        for rows in concept['units'].values():
            for row in rows:
                row['accn'] = other['accessionNumber']
    view, _, _ = project_context(payload, filing=other)
    assert a_rows(view) == []


def test_wrong_entity_rejects_context_before_fields_are_assembled():
    payload = raw_payload()
    payload['cik'] = 999
    with pytest.raises(ValueError, match='^issuer_mismatch$'):
        project_context(payload)


@pytest.mark.parametrize('key,value', [
    ('unit', 'EUR'), ('unit_scale', True), ('raw_artifact_sha256', '0'*64),
    ('period_start', '2025-01-01'), ('reported_duration_comparison', 'INVALID_OPTIONAL_CONTEXT'),
])
def test_changed_prior_lineage_is_rejected_locally_even_if_row_is_rehashed(key, value):
    view, fields, _ = project_context()
    prior = next(row for row in fields if row['metric'] == 'gross_profit'
                 and row['current_prior_role'] == 'comparative')
    prior[key] = value
    prior['normalized_hash'] = digest({k: v for k, v in prior.items() if k != 'normalized_hash'})
    rows = a_rows(view)
    assert len(observations(rows, 'gross_profit')) == 1
    assert len(observations(rows, 'owners_parent_net_income')) == 2


@pytest.mark.parametrize('verb', ['completed', 'closed', 'consummated'])
def test_generic_completed_acquisition_verbs_are_observations(verb):
    sentence = f'On July 2, 2025, the Company {verb} the acquisition of Example Holdings.'
    rows, _ = extract_filing(PLAN, FILING, 'fixture.htm', ('<html><p>' + sentence + '</p></html>').encode())
    assert len(rows) == 1
    record = rows[0][2]
    assert record['excerpt'] == sentence
    assert 'acquisition_timing' in record['evidence_topics']
    assert record['classification'] == 'COMPANY_REPORTED_OBSERVATION'


@pytest.mark.parametrize('sentence,scope', [
    ('The Company expects the acquisition of Example Holdings to be completed in 2027.', None),
    ('Pro forma revenues were presented as if the acquisition had been completed on January 1, 2025.',
     'HYPOTHETICAL_PRO_FORMA_NOT_AS_REPORTED'),
])
def test_acquisition_selection_preserves_outlook_and_hypothetical_classification(sentence, scope):
    rows, _ = extract_filing(PLAN, FILING, 'fixture.htm', ('<html><p>' + sentence + '</p></html>').encode())
    assert len(rows) == 1
    assert rows[0][2]['excerpt'] == sentence
    assert rows[0][2]['classification'] == 'MANAGEMENT_OUTLOOK_OR_ESTIMATE'
    assert rows[0][2].get('reported_scope') == scope


@pytest.mark.parametrize('sentence,classification', [
    ('The Company has not completed the acquisition of Example Holdings as of September 30, 2026.',
     'COMPANY_REPORTED_OBSERVATION'),
    ('The acquisition of Example Holdings was not completed as of September 30, 2026.',
     'COMPANY_REPORTED_OBSERVATION'),
    ('The acquisition of Example Holdings will be completed subject to closing conditions.',
     'MANAGEMENT_OUTLOOK_OR_ESTIMATE'),
])
def test_pending_or_negated_acquisition_does_not_claim_completed_scope(sentence, classification):
    rows, _ = extract_filing(PLAN, FILING, 'fixture.htm', ('<html><p>' + sentence + '</p></html>').encode())
    assert len(rows) == 1
    record = rows[0][2]
    assert record['excerpt'] == sentence
    assert record['classification'] == classification
    assert record.get('reported_scope') in {None, 'PENDING_OR_CONDITIONAL_TRANSACTION'}

