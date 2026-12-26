"""Exact supplemental SEC financial components; no forecast or authority promotion."""
from copy import deepcopy
from datetime import date, timedelta

import pytest

from app.services.bounded_financial_projection import field_record
from app.services.reported_earnings_context import (
    SEC_ADDITIONAL_DURATION_CONCEPTS, SEC_ADDITIONAL_DURATION_GUIDANCE, SEC_BALANCE_GUIDANCE,
    INDEX_KEY, guidance_for, has_sec_earnings, sec_duration_context,
    verified_sec_additional_duration_current_refs, verified_sec_duration_comparatives,
    with_earnings_reference_index,
)
from app.services.unified_snapshot_contract import digest


PLAN = {'market': 'us', 'provider': 'sec_edgar', 'ticker': 'EXAMPLE', 'issuer': '123',
        'security': {'canonical_company_id': 'issuer', 'canonical_security_id': 'common'},
        'cutoff': '2026-12-26T00:00:00+00:00'}
FILING = {'accessionNumber': '0000000123-26-000001', 'filingDate': '2026-12-16',
          'reportDate': '2026-11-22', 'form': '10-Q'}
PROJECTION = {'plan_sha256': digest(PLAN)}
VIEW = {'selected_financial_owner': {'owner_type': 'direct_sec', 'monitored_security': 'EXAMPLE',
        'selected_projection_sha256': digest(PROJECTION), 'issuer_identity': '123'},
        'projection': PROJECTION, 'ticker': 'EXAMPLE', 'valuation_view': {'security_id': 'common'}}
RAW_SHA = 'f' * 64
INVENTORY = 'IncreaseDecreaseInInventories'


def occurrences(*, days=84, current=50, prior=-40):
    ce = date.fromisoformat(FILING['reportDate'])
    cs = ce - timedelta(days=days - 1)
    def occurrence(start, end, value):
        return {'start': start.isoformat(), 'end': end.isoformat(), 'val': value,
                'accn': FILING['accessionNumber'], 'filed': FILING['filingDate'],
                'fy': 2027, 'fp': 'Q1', 'form': '10-Q'}
    return [occurrence(cs-timedelta(days=364), ce-timedelta(days=364), prior),
            occurrence(cs, ce, current)]


def replay(concepts, *, unit='USD', existing=(), projection_fields=(), issuer=123):
    payload = {'cik': issuer, 'facts': {'us-gaap': {concept: {'units': {unit: rows}}
        for concept, rows in concepts.items()}}}
    return sec_duration_context(PLAN, FILING, payload, RAW_SHA, field_builder=field_record,
        existing_fields=existing, projection_fields=projection_fields,
        projection_sha256=digest(PROJECTION))


def stock(rows):
    return {'reported_absolute_context_fields': rows}


def reseal(row):
    row['normalized_hash'] = digest({k: v for k, v in row.items() if k != 'normalized_hash'})


@pytest.mark.parametrize('concept,metric', tuple(SEC_ADDITIONAL_DURATION_CONCEPTS.items()))
def test_exact_entity_wide_signed_component_pair(concept, metric):
    items = occurrences()
    rows, _ = replay({concept: items})
    assert [(r['metric'], r['current_prior_role'], r['value']) for r in rows] == [
        (metric, 'current', 50), (metric, 'comparative', -40)]
    assert [r['exact_source_occurrence'] for r in rows] == list(reversed(items))
    assert all(r['valuation_denominator_eligible'] is False
        and r['valuation_or_recurring_profit_eligible'] is False
        and r['direction_eligible'] is False and r['source_use'] == 'ABSOLUTE_CONTEXT_ELIGIBLE'
        and r['raw_artifact_sha256'] == RAW_SHA for r in rows)
    assert rows[1]['reported_duration_comparison']['comparison']['normalized_growth_eligible'] is False
    assert verified_sec_additional_duration_current_refs(VIEW, stock(rows)) == {rows[0]['normalized_hash']}
    assert verified_sec_duration_comparatives(VIEW, stock(rows)) == [rows[1]]


def test_declaration_total_payment_and_ordinary_payment_are_distinct():
    rows, _ = replay({
        'DividendsCash': occurrences(current=13967, prior=577),
        'PaymentsOfDividends': occurrences(current=653, prior=577),
        'PaymentsOfDividendsCommonStock': occurrences(current=552, prior=477),
    })
    observed = {(row['metric'], row['current_prior_role']): row['value'] for row in rows}
    assert observed == {
        ('cash_dividends_declared', 'current'): 13967, ('cash_dividends_declared', 'comparative'): 577,
        ('cash_dividends_paid', 'current'): 653, ('cash_dividends_paid', 'comparative'): 577,
        ('dividends', 'current'): 552, ('dividends', 'comparative'): 477}
    assert len(verified_sec_additional_duration_current_refs(VIEW, stock(rows))) == 2
    assert len(verified_sec_duration_comparatives(VIEW, stock(rows))) == 3


@pytest.mark.parametrize('mutation', [
    'no_prior', 'duplicate', 'another_currency', 'dimensions', 'wrong_fy', 'wrong_filing',
    'wrong_kind', 'wrong_amount', 'wrong_issuer',
])
def test_new_twelve_week_context_rejects_bad_occurrence(mutation):
    items = occurrences()
    unit = 'USD'
    if mutation == 'no_prior': items.pop(0)
    elif mutation == 'duplicate': items.append(deepcopy(items[1]))
    elif mutation == 'another_currency': unit = 'EUR'
    elif mutation == 'dimensions': items[0]['dimensions'] = ['segment']
    elif mutation == 'wrong_fy': items[0]['fy'] = 2026
    elif mutation == 'wrong_filing': items[0]['accn'] = 'another'
    elif mutation == 'wrong_kind': items[1].pop('start')
    elif mutation == 'wrong_amount': items[1]['val'] = True
    elif mutation == 'wrong_issuer':
        with pytest.raises(ValueError, match='issuer_mismatch'):
            replay({INVENTORY: items}, issuer=999)
        return
    rows, _ = replay({INVENTORY: items}, unit=unit)
    assert rows == []


@pytest.mark.parametrize('key,value', [
    ('valuation_denominator_eligible', True), ('valuation_or_recurring_profit_eligible', True),
    ('direction_eligible', True), ('semantic', 'us-gaap:WrongConcept'),
    ('provider_issuer_id', 'wrong'), ('canonical_security_id', 'wrong'),
    ('source_provider', 'opendart'), ('period_kind', 'instant'), ('value', 51),
    ('source_document_id', 'wrong'), ('fiscal_year', 2026), ('occurrence_id', 'wrong'),
    ('raw_artifact_sha256', 'wrong'), ('unit_scale', True),
])
def test_current_reproof_requires_exact_occurrence_and_context_rights(key, value):
    rows, _ = replay({INVENTORY: occurrences(days=91)})
    current = deepcopy(rows[0]); current[key] = value; reseal(current)
    # A normally recognized duration can stand alone, so rejection here is
    # attributable to the new field's exact occurrence/identity/rights check.
    assert not verified_sec_additional_duration_current_refs(VIEW, stock([current]))


@pytest.mark.parametrize('key,value', [('value', -41), ('valuation_denominator_eligible', True),
    ('valuation_or_recurring_profit_eligible', True), ('fiscal_period', 'Q2'), ('occurrence_id', 'wrong')])
def test_prior_reproof_rejects_tampering_even_after_rehash(key, value):
    rows, _ = replay({INVENTORY: occurrences()})
    current, prior = deepcopy(rows)
    prior[key] = value; reseal(prior)
    assert not verified_sec_duration_comparatives(VIEW, stock([current, prior]))
    assert not verified_sec_additional_duration_current_refs(VIEW, stock([current, prior]))


def test_exclusion_and_precedence_and_no_unknown_taxonomy():
    items = occurrences()
    rows, _ = replay({INVENTORY: items})
    metric = SEC_ADDITIONAL_DURATION_CONCEPTS[INVENTORY]
    same_period = {'metric': metric, 'source_document_id': FILING['accessionNumber'],
        'period_start': items[1]['start'], 'period_end': items[1]['end']}
    suppressed, _ = replay({INVENTORY: items}, projection_fields=[same_period])
    assert suppressed == []
    prior_only, _ = replay({INVENTORY: items}, existing=[rows[0]])
    assert prior_only == [rows[1]]
    unknown, _ = replay({'InventoryUnknownIssuerExtension': items})
    assert unknown == []
    for bad_owner in ({**VIEW, 'ticker': 'wrong'}, {**VIEW, 'projection': {'plan_sha256': 'wrong'}}):
        assert not verified_sec_additional_duration_current_refs(bad_owner, stock(rows))


def test_normal_duration_can_stand_alone_but_short_context_needs_proven_pair():
    regular, _ = replay({INVENTORY: occurrences(days=91)[1:]})
    assert len(regular) == 1
    assert verified_sec_additional_duration_current_refs(VIEW, stock(regular)) == {regular[0]['normalized_hash']}
    short, _ = replay({INVENTORY: occurrences()})
    assert not verified_sec_additional_duration_current_refs(VIEW, stock(short[:1]))


def test_guidance_and_reference_index_are_scoped_to_present_context_refs():
    rows, _ = replay({
        INVENTORY: occurrences(current=3690, prior=3157),
        'IncreaseDecreaseInOtherOperatingCapitalNet': occurrences(current=-1071, prior=-873),
        'DividendsCash': occurrences(current=13967, prior=577),
        'PaymentsOfDividends': occurrences(current=653, prior=577),
    })
    observations = [{'ref_id': r['normalized_hash'], 'kind': 'REPORTED_ABSOLUTE_CONTEXT_ONLY',
                     'observation': r} for r in rows]
    observations.extend([
        dict(ref_id='balance', kind='REPORTED_ABSOLUTE_CONTEXT_ONLY',
             observation=dict(metric='dividends_payable_current', source_provider='sec_edgar')),
        dict(ref_id='issuer-text', kind='FILING_EXCERPT_CONTEXT_ONLY',
             observation=dict(evidence_topics=['discrete_tax', 'material_dividend'])),
    ])
    economic = dict(observations=observations, relationships=[])
    indexed = with_earnings_reference_index(economic)
    assert indexed['observations'] == economic['observations']
    assert indexed['relationships'] == economic['relationships']
    assert INDEX_KEY not in economic
    refs = {r['ref_id'] for r in observations}
    index = indexed[INDEX_KEY]
    assert set(r for group in index['component_refs'].values() for r in group) <= refs
    assert index['component_refs']['BALANCE_SHEET_CAPITAL_COMPOSITION'] == ['balance']
    assert index['related_filing_excerpt_refs'] == ['issuer-text']
    assert len(index['component_refs']['WORKING_CAPITAL_REPORTED_CHANGES']) == 4
    assert len(index['component_refs']['DISTRIBUTIONS_DECLARED_VS_PAID']) == 4
    assert with_earnings_reference_index(indexed) == indexed
    assert has_sec_earnings(indexed)
    guidance = guidance_for({'EXAMPLE': dict(economic_context=indexed)})
    assert SEC_ADDITIONAL_DURATION_GUIDANCE in guidance and SEC_BALANCE_GUIDANCE in guidance
    # Non-SEC observations must not activate these new US-GAAP groups.
    unrelated = dict(observations=[dict(ref_id='kr', kind='REPORTED_ABSOLUTE_CONTEXT_ONLY',
        observation=dict(metric='operating_income', source_provider='opendart'))])
    old = with_earnings_reference_index(unrelated)
    assert not has_sec_earnings(old)
    assert 'WORKING_CAPITAL_REPORTED_CHANGES' not in old[INDEX_KEY]['component_refs']
    assert SEC_ADDITIONAL_DURATION_GUIDANCE not in guidance_for({'KR': dict(economic_context=old)})
