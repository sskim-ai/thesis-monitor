"""Same-filing EPS/share comparisons reach business context without valuation rights."""
from copy import deepcopy
import json

import pytest

from app.services.bounded_financial_projection import _sec_context_fields
from app.services.canonical_monitoring_input import economic_context, pass_a_filing_context
from app.services.sec_per_share_business_context import SPECS, comparable_periods, verified_fields
from app.services.unified_snapshot_contract import digest


PLAN = dict(provider='sec_edgar', ticker='EXAMPLE', issuer='123', cutoff='2026-11-28',
            security=dict(canonical_company_id='issuer', canonical_security_id='security'))
FILING = dict(accessionNumber='0000000123-26-000001', filingDate='2026-11-03',
              reportDate='2026-09-30', form='10-Q')


def source(*, mutate=None, periods=('2026-07-01', '2026-09-30', '2025-07-01', '2025-09-30'), fp='Q3'):
    filing = dict(FILING, reportDate=periods[1])
    current = dict(accn=filing['accessionNumber'], filed=filing['filingDate'], form=filing['form'],
                   fp=fp, fy=2026, start=periods[0], end=periods[1])
    prior = dict(current, start=periods[2], end=periods[3])
    facts = {}
    for concept, (metric, unit, _) in SPECS.items():
        # Loss-period diluted EPS and shares are reported as supplied, with no
        # reconstruction from basic EPS, income, or a guessed dilution factor.
        values = (-0.28, 0.05) if metric.endswith('eps') else (1795_000_000, 1864_000_000)
        facts[concept] = {'units': {unit: [dict(current, val=values[0]), dict(prior, val=values[1])]}}
    if mutate:
        mutate(facts, filing)
    projection = dict(fields=[], comparison_candidates=[], plan_sha256=digest(PLAN))
    raw = json.dumps(dict(cik=123, facts={'us-gaap': facts})).encode()
    fields, denied = _sec_context_fields(PLAN, filing, raw, True, business_analysis_fields=True,
                                        original_projection_sha256=digest(projection))
    stock = dict(ticker='EXAMPLE', fact_catalog=[], reported_absolute_context_fields=fields)
    view = dict(market='us', ticker='EXAMPLE', projection=projection,
        packet=dict(stocks=[stock], source_time_domains=dict(business_window=dict(
            source_query_cutoff='2026-11-28T05:00:00+00:00', business_availability_cutoff='2026-11-28T05:10:00+00:00'))),
        valuation_view={'security_id': 'security'}, selected_financial_owner=dict(owner_type='direct_sec',
            issuer_identity='123', monitored_security='EXAMPLE', selected_projection_sha256=digest(projection)))
    return view, fields, denied


def context(view):
    return economic_context(view, dict(decision_evidence=[], source_use_projection={'source_permissions': []}), {})


def diluted(view):
    return [r for r in context(view)['observations'] if r['observation'].get('metric') == 'diluted_eps']


def test_comparisons_reach_core_economic_and_pass_a_without_revenue_period_authority():
    view, fields, _ = source()
    assert len(verified_fields(view, view['packet']['stocks'][0])) == 8
    economy = context(view)
    assert len(economy['observations']) == 8
    assert len(economy['relationships']) == 4
    refs = {r['ref_id'] for r in economy['observations']}
    for pair in economy['relationships']:
        assert set(pair['source_refs']) <= refs
        assert pair['scope'] == 'SAME_FILING_CONTEXT_NOT_INDEPENDENT_DIRECTION_OR_VALUATION'
        assert pair['normalized_growth_eligible'] is False
        assert pair['current']['period_start'] == '2026-07-01'
        assert pair['prior']['period_start'] == '2025-07-01'
    eps = [r for r in economy['relationships'] if r['metric'] == 'diluted_eps'][0]
    assert (eps['prior_value'], eps['current_value']) == (0.05, -0.28)
    assert 'anti-dilutive' in economy['per_share_scope']
    final = dict(eligible_non_price_evidence=[], source_use_projection={'source_permissions': []})
    a_context = pass_a_filing_context(view, final)
    assert {row['ref_id'] for row in a_context} == refs
    assert all(row['observation']['valuation_or_recurring_profit_eligible'] is False for row in a_context)
    assert all(row['direction_eligible'] is False and row['valuation_denominator_eligible'] is False for row in fields)
    assert not view['projection']['comparison_candidates']
    for row in diluted(view):
        detail = row['observation']
        assert detail['raw_artifact_sha256'] and detail['occurrence_id'] and detail['source_document_type'] == '10-Q'


def test_latest_accession_comparative_wins_and_wrong_accession_is_not_a_fallback():
    def mutate(facts, filing):
        rows = facts['EarningsPerShareDiluted']['units']['USD/shares']
        rows[1]['val'] = -0.45
        rows.append(dict(rows[1], accn='0000000123-25-000001', val=-0.46, filed='2025-11-03'))
    view, _, _ = source(mutate=mutate)
    values = {row['observation']['current_prior_role']: row['observation']['value'] for row in diluted(view)}
    assert values == {'current': -0.28, 'comparative': -0.45}

    def without_latest(facts, filing):
        mutate(facts, filing)
        del facts['EarningsPerShareDiluted']['units']['USD/shares'][1]
    view, _, denied = source(mutate=without_latest)
    assert [row['observation']['current_prior_role'] for row in diluted(view)] == ['current']
    assert any(r['metric'] == 'diluted_eps' and r['reason'] == 'PRIOR_COMPARABLE_OCCURRENCE_ABSENT' for r in denied)


def test_duplicate_prior_is_a_local_rejection_with_current_and_other_metrics_retained():
    def mutate(facts, filing):
        rows = facts['EarningsPerShareDiluted']['units']['USD/shares']
        rows.append(dict(rows[1], val=0.07))
    view, _, denied = source(mutate=mutate)
    assert len(diluted(view)) == 1
    assert len(context(view)['observations']) == 7
    assert any(r['reason'] == 'PRIOR_COMPARABLE_OCCURRENCE_AMBIGUOUS' for r in denied)
    assert diluted(view)[0]['observation']['reported_per_share_context']['comparison_status'].endswith('AMBIGUOUS')


def test_latest_amendment_keeps_its_own_comparative_without_borrowing_the_original():
    def mutate(facts, filing):
        filing['form'] = '10-Q/A'
        for spec in facts.values():
            for rows in spec['units'].values():
                for row in rows:
                    row['form'] = '10-Q/A'
        rows = facts['EarningsPerShareDiluted']['units']['USD/shares']
        rows.append(dict(rows[1], form='10-Q', accn='0000000123-26-000000', val=9))
    view, _, _ = source(mutate=mutate)
    assert len(diluted(view)) == 2
    assert {r['observation']['source_document_type'] for r in diluted(view)} == {'10-Q/A'}
    assert {r['observation']['value'] for r in diluted(view)} == {-0.28, 0.05}


@pytest.mark.parametrize('updates', [
    {'filed': '2026-10-30'}, {'form': '10-K'}, {'fp': 'Q2'}, {'fy': 2025},
    {'dimensions': {'class': 'preferred'}}, {'share_class': 'OTHER'}, {'val': float('nan')},
])
def test_ineligible_prior_is_not_borrowed_or_promoted(updates):
    def mutate(facts, filing):
        facts['EarningsPerShareDiluted']['units']['USD/shares'][1].update(updates)
    view, _, _ = source(mutate=mutate)
    assert len(diluted(view)) == 1
    assert len(context(view)['observations']) == 7


@pytest.mark.parametrize(('periods', 'fp', 'cautions'), [
    (('2026-05-01', '2026-07-31', '2025-05-01', '2025-07-31'), 'Q1', []),
    (('2024-01-01', '2024-03-31', '2023-01-01', '2023-03-31'), 'Q1', ['CALENDAR_DAY_COUNT_DIFFERENCE']),
    (('2026-01-25', '2026-05-02', '2025-01-26', '2025-04-26'), 'Q1', ['FISCAL_WEEK_COUNT_DIFFERENCE']),
    (('2026-01-25', '2026-07-25', '2025-01-26', '2025-07-26'), 'Q2', []),
])
def test_non_calendar_and_leap_or_fiscal_week_difference_are_explicit(periods, fp, cautions):
    view, _, _ = source(periods=periods, fp=fp)
    assert len(diluted(view)) == 2
    comparison = context(view)['relationships'][0]
    assert comparison['cautions'] == cautions
    assert comparison['normalized_growth_eligible'] is False


def test_cumulative_and_quarter_columns_are_separate_comparisons():
    def mutate(facts, filing):
        for unit_groups in facts.values():
            rows = next(iter(unit_groups['units'].values()))
            rows.extend([dict(rows[0], start='2026-01-01', val=3), dict(rows[1], start='2025-01-01', val=7)])
    view, _, _ = source(mutate=mutate)
    pairs = [r for r in context(view)['relationships'] if r['metric'] == 'diluted_eps']
    assert len(pairs) == 2
    assert {(r['current']['period_role'], r['current_value'], r['prior_value']) for r in pairs} == {
        ('reported_quarter_duration', -0.28, 0.05), ('year_to_date_cumulative', 3, 7)}
    # No arbitrary duration tolerance can turn a cumulative period into a quarter.
    assert comparable_periods(dict(start='2026-01-01', end='2026-09-30', form='10-Q', fp='Q3'),
                              dict(start='2025-07-01', end='2025-09-30', form='10-Q', fp='Q3')) is None


def test_present_prior_with_wrong_period_is_described_as_incomparable_not_uncollected():
    def mutate(facts, filing):
        facts['EarningsPerShareDiluted']['units']['USD/shares'][1]['start'] = '2025-01-01'
    view, _, denied = source(mutate=mutate)
    assert len(diluted(view)) == 1
    assert any(r['metric'] == 'diluted_eps' and r['reason'] == 'PRIOR_REPORTED_PERIOD_OR_UNIT_NOT_COMPARABLE' for r in denied)


def test_reported_annual_is_context_not_a_ttm_or_fy1_derivation():
    def mutate(facts, filing):
        filing['form'] = '10-K'
        for spec in facts.values():
            for rows in spec['units'].values():
                for row in rows:
                    row.update(form='10-K', fp='FY')
    view, fields, _ = source(periods=('2025-05-01', '2026-04-30', '2024-05-01', '2025-04-30'), mutate=mutate)
    assert len(diluted(view)) == 2
    assert {r['observation']['period_role'] for r in diluted(view)} == {'full_year'}
    assert all(r['valuation_denominator_eligible'] is False for r in fields)
    assert view['valuation_view'] == {'security_id': 'security'}


@pytest.mark.parametrize(('key', 'value'), [
    ('value', 88), ('unit', 'shares'), ('share_basis', 'BASIC'), ('canonical_security_id', 'other'),
    ('statement_basis', 'standalone'), ('occurrence_id', 'fake'), ('valuation_denominator_eligible', True),
    ('per_share_context', 'malformed_optional_context'),
])
def test_rehashed_field_tampering_cannot_bypass_its_own_occurrence(key, value):
    view, fields, _ = source()
    field = next(r for r in fields if r['metric'] == 'diluted_eps' and r['current_prior_role'] == 'comparative')
    field[key] = value
    field['normalized_hash'] = digest({k: v for k, v in field.items() if k != 'normalized_hash'})
    assert len(diluted(view)) == 1


def test_no_class_conversion_or_cross_projection_reuse_and_legacy_route_unchanged():
    view, fields, _ = source()
    assert all(r['per_share_context']['share_class_basis'] == 'SEC_ENTITY_WIDE_NOT_TRADED_CLASS_QUALIFIED' for r in fields)
    view['projection']['another_generation'] = True
    view['selected_financial_owner']['selected_projection_sha256'] = digest(view['projection'])
    assert diluted(view) == []
    raw = json.dumps(dict(cik=123, facts={'us-gaap': {}})).encode()
    original, denied = _sec_context_fields(PLAN, FILING, raw, True)
    assert original == []
    assert not any(r['metric'].endswith('eps') or r['metric'].endswith('shares') for r in denied)


def test_real_source_assembler_and_core_preflight_carry_the_comparisons(tmp_path, monkeypatch):
    """Mock HTTP is consumed by original raw owners; no post-seal field injection."""
    from datetime import timedelta
    from tests import rev8_source_fixtures as fixtures
    from tests.rev10_source_fixtures import wire_clock
    from tests.test_unified_stock_acquisition import plan as stock_plan
    from tests.test_reported_business_native_projection import window
    from scripts.r2b_r9_full_fresh_requalification import prepare_fresh_subject

    original = fixtures._companyfacts_payload
    def payload(taxonomy, concepts):
        result = original(taxonomy, concepts)
        anchors = concepts['OperatingIncomeLoss']
        for concept, (metric, unit, _) in SPECS.items():
            result['facts']['us-gaap'][concept] = {'units': {unit: [dict(row,
                val=(-0.28 if row['start'].startswith('2026') else 0.05) if metric.endswith('eps') else 1000)
                for row in anchors]}}
        return result
    monkeypatch.setattr(fixtures, '_companyfacts_payload', payload)
    plan = stock_plan.__wrapped__()
    with wire_clock(plan.frozen_at + timedelta(seconds=4)):
        inputs = fixtures.fresh_inputs(tmp_path, 'CORZ', verified_identity=True, plan=plan)
    inputs.update(reported_comparison_business=True, source_window=window(plan))
    result = prepare_fresh_subject(inputs, execution_generation_id='q04-core-offline')
    prepared = result['prepared']
    assert prepared['mode'] == 'EVIDENCE_BASED'
    assert result['readiness']['status'] == 'PASS'
    economic = prepared['core_input']['economic_context']
    per_share = [r for r in economic['relationships'] if r['kind'] == 'REPORTED_PER_SHARE_COMPARISON_CONTEXT_ONLY']
    assert len(per_share) == 4
    eps = next(r for r in per_share if r['metric'] == 'diluted_eps')
    assert (eps['prior_value'], eps['current_value']) == (0.05, -0.28)
    model = prepared['core_input']
    directional = {o['source_ref'] for o in model['observed_propositions'].values()}
    assert not set(eps['source_refs']) & directional
    stock = prepared['view']['packet']['stocks'][0]
    assert stock['reported_per_share_context_limits']['denied'] == []
