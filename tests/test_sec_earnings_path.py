"""Incremental SEC earnings observations stay local to the reporting issuer."""
from copy import deepcopy

from app.services.canonical_monitoring_input import pass_a_filing_context
from app.services.integrated_business_core import _reference_valuation_copies
from app.services.reported_absolute_display import numeric_bindings
from app.services.reported_earnings_context import SEC_EARNINGS_CONCEPTS, guidance_for
from app.services.unified_snapshot_contract import digest
from tests.test_bg4_sec_duration_context import source, context


def add_earnings(facts):
    anchors = facts['GrossProfit']['units']['USD']
    for concept in SEC_EARNINGS_CONCEPTS:
        quarter = [dict(anchors[0], val=-32), dict(anchors[1], val=21)]
        ytd = [dict(a, val=v, start=a['start'][:4] + '-01-01') for a, v in zip(quarter, [102, 60])]
        facts[concept] = {'units': {'USD': quarter + ytd}}


def test_signed_same_filing_rows_keep_distinct_durations_and_display_binding():
    view, fields, _, _, final = source(mutate=add_earnings)
    ec = context(view)
    ids = {f['normalized_hash'] for f in fields if f['metric'] in SEC_EARNINGS_CONCEPTS.values()}
    assert len(ids) == 28
    assert ids <= {o['ref_id'] for o in pass_a_filing_context(view, final)}
    comparisons = [r for r in ec['relationships'] if r['metric'] == 'non_operating_income_expense']
    assert {(r['current_value'], r['prior_value']) for r in comparisons} == {(-32, 21), (102, 60)}
    assert all(not r['normalized_growth_eligible'] for r in comparisons)
    index = ec['earnings_reference_index']['component_refs']
    assert len(index['EQUITY_SECURITY_GAINS']) == 12
    assert len(index['NONOPERATING_RESULT']) == 4
    assert not view['projection']['comparison_candidates']
    ctx = dict(ticker='EXAMPLE', security_id='NYSE:EXAMPLE', source_generation='g', economic_context=ec)
    bindings = numeric_bindings(ctx, sorted(ids), dict(view, fresh_run_id='g'))
    assert len(bindings) == 28
    assert all(not b['fact']['overall_direction_use'] and not b['fact']['valuation_denominator_eligible']
               for b in bindings)
    assert 'overlapping rows' in guidance_for({'EXAMPLE':ctx})


def test_income_context_invalid_unit_duplicate_and_similar_extension_stay_absent():
    def corrupt(facts):
        add_earnings(facts)
        units = facts['NonoperatingIncomeExpense']['units']
        units['CAD'] = units.pop('USD')
        facts['CustomIncomeTaxExpenseBenefit'] = facts.pop('IncomeTaxExpenseBenefit')
        values = facts['InterestExpenseNonoperating']['units']['USD']
        values.extend(deepcopy(values))
    view, _, _, _, _ = source(mutate=corrupt)
    refs = context(view)['earnings_reference_index']['component_refs']
    assert not {'INCOME_TAX', 'NONOPERATING_INTEREST', 'NONOPERATING_RESULT'} & refs.keys()
    assert 'PRETAX_RESULT' in refs and 'EQUITY_SECURITY_GAINS' in refs


def test_only_an_exact_duplicate_can_be_omitted_from_visible_alias():
    ec = context(source(mutate=add_earnings)[0])
    obs = ec['observations'][0]
    alias = dict(observation=deepcopy(obs), source_refs=[obs['ref_id']], ref_id='source-business:' + digest(obs))
    other = dict(alias, source_refs=['unknown'])
    context_row = dict(economic_context=ec, valuation_assumptions={'evidence':[deepcopy(alias), other]})
    _reference_valuation_copies(context_row)
    a, b = context_row['valuation_assumptions']['evidence']
    assert 'observation' not in a and a['ref_id'] == alias['ref_id']
    assert b['observation'] == obs and alias['observation'] == obs
