from copy import deepcopy

import pytest

from app.services import new_buyer_v2_contract
from app.services.model_input_projection import project_context
from app.services.price_expectation_business_context import (
    build_business_counterpoints, FIELD, PROMPT_SUFFIX, SCOPE, VERSION,
)


def _canonical(metric, current, prior):
    return dict(ref_id='canonical:earnings_comparison:subject:' + metric,
                kind='REPORTED_COMPARISON', observation=dict(metric=metric,
                    current_value=current, prior_comparable_value=prior,
                    issuer_id='issuer', source_ticker='subject', source_receipt='receipt',
                    statement_basis='consolidated', currency='KRW', period_type='single_quarter',
                    period_start='2026-07-01', period_end='2026-09-30',
                    prior_period_start='2025-07-01', prior_period_end='2025-09-30'))


def _cash(role, value):
    year = '2026' if role == 'current' else '2025'
    return dict(ref_id='cash-' + role, kind='REPORTED_ABSOLUTE_CONTEXT_ONLY',
                observation=dict(metric='operating_cash_flow', value=value,
                    period_start=year+'-01-01', period_end=year+'-09-30', period_role='year_to_date_cumulative',
                    current_prior_role=role, currency='KRW', unit='KRW', statement_basis='consolidated',
                    semantic='ifrs-full:CashFlowsFromUsedInOperatingActivities', source_document_id='receipt',
                    provider_issuer_id='issuer', source_provider='opendart',
                    reported_value_basis='DOCUMENT_XML_CFS_RECONCILED',
                    valuation_or_recurring_profit_eligible=False))


def _eps(role, value):
    year = '2026' if role == 'current' else '2025'
    return dict(ref_id='eps-' + role, kind='REPORTED_EPS_CONTEXT_ONLY',
                observation=dict(metric='basic_eps', value=value, subject_class='ORDINARY',
                  statement_basis='CFS', profit_scope='TOTAL', currency='KRW', unit='KRW/shares',
                  period_start=year+'-07-01', period_end=year+'-09-30', role=role,
                  period_type='QUARTER', occurrence_id='eps-'+role, accession='receipt',
                  publication_date='2026-11-16', xml_sha256='source-sha'))


def _context():
    rev, op = _canonical('revenue', 100, 80), _canonical('operating_income', 10, 12)
    cash, cash_prior = _cash('current', -3), _cash('prior', -5)
    return dict(observations=[rev, op, cash, cash_prior, _eps('current', 2), _eps('prior', 3)],
                relationships=[
                    dict(kind='OPERATING_MARGIN_COMPARISON', current_pct=10.0, prior_pct=15.0,
                         change_pp=-5.0, source_refs=[rev['ref_id'], op['ref_id']],
                         scope='DERIVED_CONTEXT_NOT_INDEPENDENT_DIRECTION'),
                    dict(kind='REPORTED_CASH_FLOW_SAME_FISCAL_PERIOD', metric='operating_cash_flow',
                         change=2, currency='KRW', unit='KRW',
                         source_refs=[cash['ref_id'],cash_prior['ref_id']],
                         scope='CONTEXT_ONLY_NO_INDEPENDENT_DIRECTION_OR_VALUATION'),
                ], business_assessment=dict(facets=[dict(facet='CASH_AND_CAPITAL', reason='ordinary burden',
                   evidence_refs=[cash['ref_id'], cash_prior['ref_id'], 'absent-ref'])], risk_materiality=[]))


def _rows(context):
    return [item for group in build_business_counterpoints(context)['comparison_groups']
            for item in group['rows']]


def _metrics(context):
    return {row['metric']:row for row in _rows(context)}


def test_preserve_context_only_groups_refs_and_signed_amounts():
    context = _context()
    before = deepcopy(context)
    output = build_business_counterpoints(context)
    assert context == before and output['version'] == VERSION and output['scope'] == SCOPE
    assert output['observed_pattern'] == 'MIXED_REPORTED_CONTEXT'
    rows = _metrics(context)
    assert rows['revenue']['observed_change'] == 'HIGHER'
    assert rows['operating_income']['observed_change'] == rows['operating_margin']['observed_change'] == 'LOWER'
    assert rows['basic_eps']['observed_change'] == 'LOWER'
    # Negative operating cash can improve in reported terms without becoming
    # proof of positive cash generation, normalized earnings or direction.
    assert rows['operating_cash_flow']['observed_change'] == 'HIGHER'
    assert rows['operating_cash_flow']['current_value'] == -3
    assert all(set(row['source_refs']) <= {r['ref_id'] for r in context['observations']}
               for row in rows.values())
    cash = next(g for g in output['comparison_groups'] if g['group']=='CASH_GENERATION')
    assert cash['accepted_facet_refs'] == ['cash-current', 'cash-prior']
    assert build_business_counterpoints({**context, FIELD:output}) == output
    assert not {'supporting_refs', 'contradicting_refs', 'active_risk_refs', 'denominator_ref'} & set(output)
    assert build_business_counterpoints(dict(context, observations=list(reversed(context['observations'])))) == output


@pytest.mark.parametrize('key,value', [('accession','other'), ('subject_class','PREFERRED'),
                                       ('profit_scope','CONTINUING'), ('period_type','ANNUAL'),
                                       ('period_start','2025-01-01'), ('currency','USD'),
                                       ('xml_sha256','different-vintage'), ('value',True)])
def test_eps_scope_basis_and_restatement_conflicts(key,value):
    context = _context()
    context['observations'][-1]['observation'][key] = value
    assert 'basic_eps' not in _metrics(context)


@pytest.mark.parametrize('key,value', [('source_document_id','other'), ('provider_issuer_id','other'),
                                       ('issuer_scope','issuer_business_only'), ('period_start','2025-07-01'),
                                       ('statement_basis','separate'), ('current_prior_role','current'),
                                       ('reported_value_basis','unverified'), ('currency','USD'),
                                       ('valuation_or_recurring_profit_eligible',True)])
def test_cash_scope_and_proof_rejected(key,value):
    context = _context()
    context['observations'][3]['observation'][key] = value
    assert 'operating_cash_flow' not in _metrics(context)


def test_cash_comparison_is_not_industrial_funding_basis_for_bank_or_insurer():
    for marker in (_canonical('bank_net_revenue', 1, 2),
                   dict(ref_id='insurance', kind='REPORTED_OPERATING_CONTEXT_ONLY',
                        observation=dict(metric='insurance_service_result', value=10))):
        context = _context()
        context['observations'].append(marker)
        assert build_business_counterpoints(context)['financial_cash_interpretation_excluded']
        assert 'operating_cash_flow' not in _metrics(context)


def test_duplicate_and_altered_relationships_not_promoted():
    context = _context()
    context['observations'].append(deepcopy(context['observations'][3]))
    context['relationships'][0]['current_pct'] = 9.9
    assert 'operating_cash_flow' not in _metrics(context)
    assert 'operating_margin' not in _metrics(context)


def test_observations_without_match_are_not_burden_or_missing_safety_proof():
    only = dict(observations=[_eps('current', 1)], relationships=[])
    result = build_business_counterpoints(only)
    assert result['comparison_groups'] == [] and result['observed_pattern'] == 'NO_MATCHED_CONTEXT'


def test_prompt_opt_in_and_projection_keep_older_byte_contract():
    context = _context()
    old = dict(economic_context=context, prompt_version='old')
    text = new_buyer_v2_contract.prompt_for(old)
    augmented = deepcopy(old)
    augmented['economic_context'][FIELD] = build_business_counterpoints(context)
    assert new_buyer_v2_contract.prompt_for(augmented) == text
    augmented['prompt_version'] += PROMPT_SUFFIX
    new = new_buyer_v2_contract.prompt_for(augmented)
    assert FIELD in new and 'price_implications' in new and 'not reconstructed EPS' in new
    projected, _ = project_context('B2', augmented)
    assert projected['economic_context'][FIELD] == augmented['economic_context'][FIELD]


def _sec_duration():
    comparison = dict(
        current=dict(period_start='2026-01-01', period_end='2026-09-30', period_role='year_to_date_cumulative'),
        prior=dict(period_start='2025-01-01', period_end='2025-09-30', period_role='year_to_date_cumulative'),
        basis='SAME_FILING_SAME_REPORTED_PERIOD', cautions=[],
        normalized_growth_eligible=False,
    )
    context = dict(observations=[], relationships=[])
    for role, value in (('current', 2), ('prior', 3)):
        obs=dict(metric='owners_parent_net_income', value=value, source_document_id='SEC-accession',
                 statement_basis='sec_companyfacts_entity_wide', source_provider='sec_edgar',
                 currency='USD', unit='USD', semantic='us-gaap:NetIncomeLoss',
                 current_prior_role=role if role=='current' else 'comparative', **comparison[role])
        if role=='prior':
            obs['reported_duration_comparison'] = dict(scope='SAME_FILING_DURATION_CONTEXT_ONLY',
                current_ref='sec-current', comparison=deepcopy(comparison),
                direction_eligible=False, valuation_denominator_eligible=False)
        context['observations'].append(dict(kind='REPORTED_ABSOLUTE_CONTEXT_ONLY',
                                            ref_id='sec-'+role, observation=obs))
    context['relationships'].append(dict(kind='REPORTED_DURATION_COMPARISON_CONTEXT_ONLY',
        metric='owners_parent_net_income', unit='USD', current_value=2, prior_value=3,
        source_refs=['sec-current','sec-prior'], **comparison,
        scope='SAME_FILING_CONTEXT_NOT_INDEPENDENT_DIRECTION_OR_VALUATION'))
    return context


def test_sec_same_filing_duration_proof_not_generic_cross_vintage_amounts():
    context = _sec_duration()
    assert _metrics(context)['owners_parent_net_income']['observed_change'] == 'LOWER'
    context['observations'][1]['observation']['source_document_id'] = 'different-accession'
    assert 'owners_parent_net_income' not in _metrics(context)
    context = _sec_duration()
    context['observations'][1]['observation']['reported_duration_comparison']['valuation_denominator_eligible'] = True
    assert 'owners_parent_net_income' not in _metrics(context)
    context = _sec_duration()
    context['observations'][1]['observation']['reported_duration_comparison']['comparison']['current']['period_end'] = '2026-08-30'
    assert 'owners_parent_net_income' not in _metrics(context)


def test_sec_same_filing_per_share_context_not_traded_eps_denominator():
    context = _sec_duration()
    rel = context['relationships'][0]
    comparison = context['observations'][1]['observation'].pop('reported_duration_comparison')['comparison']
    for obs in context['observations']:
        v = obs['observation']
        v.update(metric='diluted_eps', unit='USD/shares', semantic='us-gaap:EarningsPerShareDiluted',
                 share_basis='DILUTED',
                 reported_per_share_context=dict(contract='owner', receipt_sha256='same-receipt',
                     comparison_status='SAME_FILING_COMPARISON_AVAILABLE', comparison=deepcopy(comparison)))
    rel.update(kind='REPORTED_PER_SHARE_COMPARISON_CONTEXT_ONLY', metric='diluted_eps',
               share_basis='DILUTED', unit='USD/shares')
    assert _metrics(context)['diluted_eps']['observed_change'] == 'LOWER'
    context['observations'][1]['observation']['share_basis'] = 'BASIC'
    assert 'diluted_eps' not in _metrics(context)
