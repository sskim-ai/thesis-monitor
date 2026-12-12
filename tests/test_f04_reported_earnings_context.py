"""F04 source excerpts and isolated projections; no original acceptance replay."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path

import pytest

from app.services import reported_earnings_context as earnings
from app.services import canonical_monitoring_input as pre
from app.services import integrated_business_core as business
from app.services.unified_snapshot_contract import digest


FIXTURES = Path(__file__).with_name('fixtures')
RAW = json.loads((FIXTURES / 'f04_dart_earnings_raw.json').read_text())['subjects']
CONTEXTS = json.loads((FIXTURES / 'f04_earnings_economic_context.json').read_text())['subjects']


def fresh_test_view(records, plan):
    """A new unit-test view, never a patched preserved Source envelope."""
    projection = {'fields': []}
    return dict(ticker=plan['ticker'], market='kr', projection=projection,
        valuation_view={'security_id': plan['security']['canonical_security_id']},
        selected_financial_owner=dict(owner_type='direct_opendart', issuer_identity=plan['issuer'],
            monitored_security=plan['ticker'], selected_projection_sha256=digest(projection)),
        packet={'stocks': [dict(ticker=plan['ticker'], fact_catalog=[], reported_filing_context=records)]})


@pytest.mark.parametrize('ticker', tuple(RAW))
def test_actual_cfs_rows_reach_economic_context_with_exact_signed_values(ticker):
    item = RAW[ticker]
    before = deepcopy(item)
    records = earnings.dart_observations(item['plan_excerpt'], item['filing'], item['rows'], item['raw_sha256'])
    expected = {(p['concept'], role): p[role] for p in item['expected_exact_amount_pairs']
                for role in ('current', 'prior')}
    assert len(records) == len(expected)
    assert {(r['observation']['semantic'], r['observation']['current_prior_role']):
            r['observation']['value'] for r in records} == expected
    assert all(r['observation']['raw_artifact_sha256'] == item['raw_sha256'] for r in records)
    assert all(r['observation']['selection_version'] == earnings.DART_VERSION for r in records)
    assert all(r['observation']['direction_eligible'] is False and
               r['observation']['valuation_or_recurring_profit_eligible'] is False for r in records)
    assert all(r['numeric_registry_entry']['registered'] and
               r['numeric_registry_entry']['unit'] == 'KRW' for r in records)
    assert all(r['observation']['period_role'] == 'single_quarter' for r in records)
    assert {r['observation']['period_start'] for r in records} == {'2026-07-01', '2025-07-01'}
    source = fresh_test_view(records, item['plan_excerpt'])
    economic = pre.economic_context(source,
        dict(decision_evidence=[], source_use_projection={'source_permissions': []}), {})
    assert {r['ref_id'] for r in economic['observations']} == {r['ref_id'] for r in records}
    assert not economic['relationships']  # no new bridge, tax rate or EPS arithmetic
    assert not source['packet']['stocks'][0]['fact_catalog']
    assert item == before


@pytest.mark.parametrize('change', ['separate', 'wrong_issuer', 'wrong_fiscal_period', 'ambiguous'])
def test_unqualified_scope_or_ambiguous_occurrence_is_not_recovered(change):
    item = deepcopy(RAW['047810'])
    if change == 'separate':
        item['rows'] = [dict(r, fs_div='OFS') for r in item['rows']]
    elif change == 'wrong_issuer':
        item['plan_excerpt']['issuer'] = '00000000'
    elif change == 'wrong_fiscal_period':
        item['filing']['report_name'] = '분기보고서 (2026.08)'
    else:
        row = next(r for r in item['rows'] if r['account_id'] == 'ifrs-full_ProfitLossBeforeTax')
        item['rows'].append(dict(row, thstrm_amount='999'))
    records = earnings.dart_observations(item['plan_excerpt'], item['filing'], item['rows'], item['raw_sha256'])
    if change == 'ambiguous':
        assert len(records) == 10
        assert 'income_before_tax' not in {r['observation']['metric'] for r in records}
    else:
        assert records == []


def test_negative_amount_and_unpaired_missing_component_keep_reported_meaning():
    item = deepcopy(RAW['012450'])
    tax = next(r for r in item['rows'] if r['account_id'] == 'ifrs-full_IncomeTaxExpenseContinuingOperations')
    assert int(tax['thstrm_amount']) < 0
    tax['frmtrm_q_amount'] = ''
    records = earnings.dart_observations(item['plan_excerpt'], item['filing'], item['rows'], item['raw_sha256'])
    assert len(records) == 10
    assert 'income_tax_expense' not in {r['observation']['metric'] for r in records}
    assert all('ComprehensiveIncome' not in r['observation']['semantic'] for r in records)
    assert 'noncontrolling_net_income' in {r['observation']['metric'] for r in records}


def test_existing_production_filing_path_adds_context_without_changing_comparisons(monkeypatch, tmp_path):
    from app.services import bounded_financial_projection as projection
    item = RAW['047810']
    raw = json.dumps(item['rows'], ensure_ascii=False).encode()
    monkeypatch.setattr(projection, '_dart_cfs_document', lambda *a, **kw: (raw, item['rows']))
    records = projection.reported_filing_context(item['plan_excerpt'],
        {'selected_filings': [item['filing']]}, tmp_path, [])
    observed = [r for r in records if r['observation'].get('selection_version') == earnings.DART_VERSION]
    assert len(observed) == 12
    assert all(r['observation']['raw_artifact_sha256'] == sha256(raw).hexdigest() for r in observed)
    assert projection.METRICS == ('revenue', 'operating_income', 'net_income')
    from app.services.dart_operating_quality import IS_CONCEPTS
    assert set(IS_CONCEPTS) == {'gross_profit', 'selling_general_admin_expense'}


@pytest.mark.parametrize('ticker', tuple(CONTEXTS))
def test_retained_model_input_index_preserves_original_observations_and_refs(ticker):
    original = CONTEXTS[ticker]['economic_context']
    before = deepcopy(original)
    new = earnings.with_earnings_reference_index(original)
    assert original == before
    assert new['observations'] == before['observations']
    assert new['relationships'] == before['relationships']
    refs = {r['ref_id'] for r in original['observations']}
    if ticker == 'SKHY':
        assert new == before  # no fabricated earnings bridge for revenue-only input
        return
    index = new[earnings.INDEX_KEY]
    assert {ref for values in index['component_refs'].values() for ref in values} <= refs
    assert set(index['related_filing_excerpt_refs']) <= refs
    assert set(index) == {'version', 'scope', 'component_refs',
                         'components_not_supplied_in_model_observations', 'related_filing_excerpt_refs'}
    assert 'PRETAX_RESULT' in index['components_not_supplied_in_model_observations']
    assert 'INCOME_TAX' in index['components_not_supplied_in_model_observations']
    if CONTEXTS[ticker]['market'] == 'kr':
        assert 'WEIGHTED_SHARES' not in index['component_refs']
    else:
        assert 'WEIGHTED_SHARES' in index['component_refs']
    assert earnings.with_earnings_reference_index(new) == new
    business.require_business_input_isolation(new)


def test_business_builder_wires_index_without_new_schema_permissions(monkeypatch):
    from tests.test_integrated_business_core import session_fixture
    session, _, _ = session_fixture(monkeypatch)
    # Exact observations from an archived input; the test session owns only
    # schema-building mechanics and never accepts a historical model response.
    session.prepared['FICTIONAL']['core_input']['economic_context'] = deepcopy(CONTEXTS['CORZ']['economic_context'])
    before = deepcopy(session.prepared)
    contexts, schema, prompt = business.build_request_parts(session,
        dict(market='us', batch=1, subjects=['FICTIONAL']))
    assert earnings.INDEX_KEY in contexts['FICTIONAL']['economic_context']
    assert earnings.GUIDANCE in prompt
    assert contexts['FICTIONAL']['economic_context']['observations'] == before['FICTIONAL']['core_input']['economic_context']['observations']
    assert session.prepared == before
    unindexed = deepcopy(contexts)
    unindexed['FICTIONAL']['economic_context'].pop(earnings.INDEX_KEY)
    old_schema = business.domain.c.schemas.core_schema(unindexed)
    assert schema['properties']['cores'] == old_schema['properties']['cores']
    assert earnings.guidance_for(unindexed) is None


def test_generic_quarter_and_annual_use_original_columns_without_summing():
    from tests.test_dart_economic_p0 import P, F, account
    plan = dict(P, provider='opendart', market='kr')
    rows = [account('ifrs-full_ProfitLossBeforeTax', 31, 19, c=1000, d=900)]
    result = earnings.dart_observations(plan, F, rows, 'a' * 64)
    assert [r['observation']['value'] for r in result] == [31, 19]
    filing = dict(F, report_code='11011', report_name='사업보고서 (2026.12)', receipt_date='2027-03-15')
    plan['cutoff'] = '2027-03-20'
    rows = [dict(rows[0], reprt_code='11011', thstrm_amount='120', frmtrm_amount='85')]
    result = earnings.dart_observations(plan, filing, rows, 'a' * 64)
    assert [r['observation']['value'] for r in result] == [120, 85]
    assert {r['observation']['period_role'] for r in result} == {'full_year'}
    assert not earnings.dart_observations(dict(plan, provider='sec_edgar'), filing, rows, 'a' * 64)
