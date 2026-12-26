"""Reported SEC balance components are absolute context, never a new authority."""
from copy import deepcopy
import json

import pytest

from app.services.bounded_financial_projection import (
    _sec_context_fields, _sec_balance_context, verified_sec_balance_currents,
    verified_sec_balance_comparatives,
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
CURRENT, EARLIER = '2026-11-22', '2026-08-30'
CONCEPTS = {
    'Assets': (100, 90), 'Liabilities': (70, 50), 'StockholdersEquity': (30, 40),
    'CashAndCashEquivalentsAtCarryingValue': (20, 25), 'DividendsPayableCurrent': (15, 0),
    'LongTermDebtCurrent': (4, 4), 'LongTermDebtNoncurrent': (6, 6),
}


def occurrence(end, value):
    return {'end': end, 'val': value, 'accn': FILING['accessionNumber'],
            'filed': FILING['filingDate'], 'fy': 2027, 'fp': 'Q1', 'form': '10-Q'}


def payload():
    return {'cik': 123, 'facts': {'us-gaap': {concept: {'units': {'USD': [
        occurrence(EARLIER, values[1]), occurrence(CURRENT, values[0])]}}
        for concept, values in CONCEPTS.items()}}}


def replay(data, *, filing=FILING, plan=PLAN, projection=PROJECTION, projection_fields=(),
           business=True):
    return _sec_context_fields(plan, filing, json.dumps(data).encode(), True,
        business_analysis_fields=business, original_projection_sha256=digest(projection),
        projection_fields=projection_fields)


def selected(rows, func, view=VIEW):
    return func(view, {'reported_absolute_context_fields': rows})


def rehash(row):
    row['normalized_hash'] = digest({k: v for k, v in row.items() if k != 'normalized_hash'})


def test_current_and_literal_earlier_balance_context_preserve_existing_rows():
    original, _ = replay(payload(), business=False)
    rows, _ = replay(payload())
    assert all(r in rows for r in original)
    new = selected(rows, verified_sec_balance_currents)
    priors = selected(rows, verified_sec_balance_comparatives)
    assert {(r['metric'], r['value']) for r in new} == {
        ('dividends_payable_current', 15), ('long_term_debt_current', 4), ('long_term_debt_noncurrent', 6)}
    assert len(priors) == 7
    assert {r['period_end'] for r in priors} == {EARLIER}
    assert next(r for r in priors if r['metric'] == 'dividends_payable_current')['value'] == 0
    assert all(r['valuation_denominator_eligible'] is False
        and r['valuation_or_recurring_profit_eligible'] is False
        and r['direction_eligible'] is False for r in new + priors)
    assert all(r['period_kind']=='instant' for r in new + priors)
    for r in priors:
        p = r['reported_balance_comparison']
        assert p['comparison']['current_as_of'] == CURRENT
        assert p['comparison']['earlier_as_of'] == EARLIER
        assert set(p['comparison']['anchor_current_refs']) == {'Assets', 'Liabilities'}


@pytest.mark.parametrize('bad', ['units', 'duplicates', 'dimensions', 'duration', 'bool', 'negative',
                                 'wrong_filing', 'wrong_filed', 'wrong_form', 'wrong_fp'])
def test_new_current_exact_occurrence_validation_is_field_local(bad):
    data = payload()
    unit = data['facts']['us-gaap']['DividendsPayableCurrent']['units']
    rows = unit['USD']
    if bad == 'units': unit['EUR'] = unit.pop('USD')
    elif bad == 'duplicates': rows.append(deepcopy(rows[-1]))
    elif bad == 'dimensions': rows[-1]['dimensions'] = ['segment']
    elif bad == 'duration': rows[-1]['start'] = EARLIER
    elif bad == 'bool': rows[-1]['val'] = True
    elif bad == 'negative': rows[-1]['val'] = -1
    elif bad == 'wrong_filing': rows[-1]['accn'] = 'other'
    elif bad == 'wrong_filed': rows[-1]['filed'] = '2026-12-17'
    elif bad == 'wrong_form': rows[-1]['form'] = '10-K'
    elif bad == 'wrong_fp': rows[-1]['fp'] = 'FY'
    rows, _ = replay(data)
    assert {r['metric'] for r in selected(rows, verified_sec_balance_currents)} == {
        'long_term_debt_current','long_term_debt_noncurrent'}


@pytest.mark.parametrize('bad', ['missing_anchor', 'duplicate_anchor', 'multiple_earlier_dates',
                                 'different_anchor_date', 'anchor_metadata_conflict', 'old_filing',
                                 'anchor_nonfinite', 'future_anchor'])
def test_ambiguous_or_incompatible_anchor_never_qualifies_earlier_balances(bad):
    data = payload()
    items = data['facts']['us-gaap']['Assets']['units']['USD']
    if bad == 'missing_anchor': items.pop(0)
    elif bad == 'duplicate_anchor': items.append(deepcopy(items[0]))
    elif bad == 'multiple_earlier_dates': items.append(occurrence('2025-11-23', 89))
    elif bad == 'different_anchor_date': items[0]['end'] = '2026-08-29'
    elif bad == 'anchor_metadata_conflict': items[0]['fy'] = 2026
    elif bad == 'old_filing': items[0]['accn'] = 'old'
    elif bad == 'anchor_nonfinite': items[0]['val'] = float('nan')
    elif bad == 'future_anchor': items[0]['end'] = '2026-11-23'
    rows, _ = replay(data)
    assert len(selected(rows, verified_sec_balance_currents)) == 3
    assert selected(rows, verified_sec_balance_comparatives) == []
    assert not any('reported_balance_comparison' in r for r in rows)


def test_other_metric_earlier_columns_do_not_override_the_anchor():
    data = payload()
    rows = data['facts']['us-gaap']['DividendsPayableCurrent']['units']['USD']
    rows.insert(0, occurrence('2025-11-23', 11))  # earlier note comparison does not own BS anchor
    result, _ = replay(data)
    prior = [r for r in selected(result, verified_sec_balance_comparatives) if r['metric']=='dividends_payable_current']
    assert len(prior)==1 and prior[0]['value']==0 and prior[0]['period_end']==EARLIER


def test_canonical_owner_cannot_be_overwritten_even_by_exact_context():
    owned = {'metric':'dividends_payable_current', 'source_document_id':FILING['accessionNumber'],
             'period_start':CURRENT, 'period_end':CURRENT}
    rows, _ = replay(payload(), projection_fields=[owned])
    assert not any(r['metric']=='dividends_payable_current' for r in rows)
    # A canonical earlier anchor is not synthesized; other earlier proofs are
    # inadmissible if the original layer owns either of the anchors.
    owned.update(metric='assets', period_start=EARLIER, period_end=EARLIER)
    rows, _ = replay(payload(), projection_fields=[owned])
    assert selected(rows, verified_sec_balance_comparatives)==[]


def test_forged_current_and_orphan_comparative_do_not_pass_verification():
    rows, _ = replay(payload())
    target = next(r for r in rows if r['metric']=='dividends_payable_current'
                  and r['current_prior_role']=='current')
    target['reported_balance_current']['original_projection_sha256'] = 'f'*64
    rehash(target)
    assert not any(r['metric']=='dividends_payable_current' for r in selected(rows, verified_sec_balance_currents))
    assert not any(r['metric']=='dividends_payable_current' for r in selected(rows, verified_sec_balance_comparatives))
    rows, _ = replay(payload())
    without_anchor = [r for r in rows if not (r['metric']=='assets' and r['current_prior_role']=='comparative')]
    assert selected(without_anchor, verified_sec_balance_comparatives)==[]


@pytest.mark.parametrize('key,value',[('owner_type','direct_opendart'),('issuer_identity','321'),
                                    ('selected_projection_sha256','f'*64),('bridge_receipt',{'nonempty':True})])
def test_selected_owner_binding_applies_to_every_new_balance_row(key,value):
    rows, _ = replay(payload())
    view = deepcopy(VIEW)
    view['selected_financial_owner'][key]=value
    assert selected(rows, verified_sec_balance_currents,view)==[]
    assert selected(rows, verified_sec_balance_comparatives,view)==[]


def test_tampered_prior_value_or_authority_and_duplicate_balance_are_rejected():
    rows, _ = replay(payload())
    prior = next(r for r in rows if r['metric']=='dividends_payable_current' and r['current_prior_role']=='comparative')
    prior['value']=1
    rehash(prior)
    assert not any(r['metric']=='dividends_payable_current' for r in selected(rows, verified_sec_balance_comparatives))
    rows,_=replay(payload())
    prior = next(r for r in rows if r['metric']=='dividends_payable_current' and r['current_prior_role']=='comparative')
    prior['valuation_denominator_eligible']=True
    rehash(prior)
    assert not any(r['metric']=='dividends_payable_current' for r in selected(rows, verified_sec_balance_comparatives))
    rows,_=replay(payload())
    prior = next(r for r in rows if r['metric']=='dividends_payable_current' and r['current_prior_role']=='comparative')
    rows.append(deepcopy(prior))
    assert not any(r['metric']=='dividends_payable_current' for r in selected(rows, verified_sec_balance_comparatives))


def test_foreign_or_wrong_subject_does_not_add_balance_rows():
    data = payload()
    data['cik'] = 321
    with pytest.raises(ValueError,match='issuer_mismatch'):
        replay(data)
    data = payload()
    rows, denied = _sec_balance_context(PLAN, FILING | {'form':'20-F'}, data, 'a'*64,
        existing_fields=(), projection_fields=(), projection_sha256=digest(PROJECTION))
    assert rows == denied == []
