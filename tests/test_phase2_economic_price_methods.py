"""Offline coverage for the per-method B2 price review, with conditional choice independent of stance."""
from copy import deepcopy

import pytest

from app.services import new_buyer_base_contract as base
from app.services import new_buyer_request_owner as owner
from app.services import new_buyer_v2_contract as contract
from app.services.new_buyer_input_owner import official_price_diagnostics, historical_price_context
from app.services.unified_snapshot_contract import digest
from tests.test_c61_economic_judgment import outputs
from tests.test_c63_historical_price_context import context
from tests.test_newbuyer_b2_v2 import inputs


def method_request(*, risk=False, with_ranges=True, official=None):
    args = inputs(risk=risk)
    first = args['v1_request']
    subject = first['subject']
    subject['economic_context'] = dict(observations=[
        dict(ref_id='source:cash', kind='REPORTED_COMPARISON', observation={'metric': 'cash'})],
        relationships=[])
    subject['official_price_diagnostics'] = official or official_price_diagnostics({}, {})
    if with_ranges:
        source = context(subject['current_price'], subject['ticker'])
        source['official_price_diagnostics'] = subject['official_price_diagnostics']
        subject['historical_price_context'] = historical_price_context(source)
    first['output_schema'] = base.output_schema(subject)
    first['request_sha256'] = digest({k: v for k, v in first.items() if k != 'request_sha256'})
    return owner.build_request(**args)


@pytest.mark.parametrize('boundary', ['NONE', 'LOW', 'HIGH'])
def test_scenario_and_optional_preference_require_a_bound_economically_usable_method(boundary):
    req = method_request()
    inp = req['provider_request']['input']
    out = next(r for r in outputs(req) if r['new_buyer'] == 'ATTRACTIVE')
    out['valuation_context']['business_evidence_refs'] = ['business:p']
    by_method = {contract.price_method(r): r for r in inp['historical_price_context']['candidates']}
    pe, pb = by_method['PER'], by_method['PBR']
    review = out['economic_price_review']
    review.update(candidate_id=pe['candidate_id'], preferred_boundary=boundary)
    review['method_reviews']['PER'] = dict(suitability='PRIMARY',
        reason='현금 전환이 이익의 대표성을 뒷받침한다.', evidence_refs=['source:cash', pe['evidence_refs'][0]])
    review['method_reviews']['PBR'] = dict(suitability='UNSUITABLE',
        reason='장부가에 잡히지 않는 사업 자산이 많아 자본 기준 범위를 채택하기 어렵다.',
        evidence_refs=[pb['evidence_refs'][0]])
    def valid():
        return owner.validate_result({'new_buyer_shadow': out}, req,
            expected_request_sha256=req['request_sha256'])['status']
    assert valid() == 'PASS'
    assert inp['economic_price_diagnostics']['selectable_count'] == 2
    review['candidate_id'] = pb['candidate_id']
    assert valid() == 'FAIL'
    review.update(candidate_id='UNRESOLVED', preferred_boundary='NONE')
    assert valid() == 'PASS' and out['new_buyer'] == 'ATTRACTIVE'
    review['preferred_boundary'] = 'LOW'
    assert valid() == 'FAIL'
    review['preferred_boundary'] = 'NONE'
    review['method_reviews']['PBR']['evidence_refs'] = [pe['evidence_refs'][0]]
    assert valid() == 'FAIL'


def test_risk_restricts_selection_without_removing_arithmetic_and_empty_catalog_needs_no_review():
    active = method_request(risk=True)
    inp = active['provider_request']['input']
    diag = inp['economic_price_diagnostics']
    assert (diag['arithmetic_count'], diag['selectable_count']) == (2, 0)
    assert 'ACTIVE_RISK' in diag['selection_limits']
    assert all(o['new_buyer'] == 'AVOID' and o['economic_price_review']['candidate_id'] == 'UNRESOLVED'
               for o in outputs(active))
    empty = method_request(with_ranges=False)
    assert empty['provider_request']['input']['economic_price_diagnostics']['arithmetic_count'] == 0
    assert all('economic_price_review' not in o for o in outputs(empty))


def test_official_and_provider_method_inputs_keep_missing_basis_zero_price_and_history_separate():
    quote = dict(value=100, currency='USD', as_of='2026-11-30', basis='regular_close')
    view = dict(price=100, currency='USD', price_session=quote['as_of'], price_basis=quote['basis'],
        denominator_candidate_inventory=[dict(metric='basic_eps'), dict(metric='common_equity')],
        official_per_share={'PER': dict(method='DILUTED_ANNUAL', qualified=True, value=0,
            quote_basis_comparable=True, currency='USD', evidence_refs=['source:eps']),
            'PBR': dict(qualified=False, reasons=['COMMON_EQUITY_ATTRIBUTION_UNRESOLVED'])})
    source = official_price_diagnostics({'valuation_view': view}, {'current_price': quote})
    assert source['PER']['denominator_status'] == 'NONPOSITIVE'
    assert source['PER']['reported_per_share']['value'] == 0
    assert source['PBR']['denominator_status'] == 'BASIS_UNRESOLVED'
    assert source['PBR']['history_status'] == 'MISSING'
    assert source['PBR']['reasons'] == ['COMMON_EQUITY_ATTRIBUTION_UNRESOLVED']
    inp = deepcopy(method_request(with_ranges=False)['provider_request']['input'])
    inp['provider_reference_context'] = dict(
        direct=[dict(metric='PER', value=10)],
        history=[dict(metric='PER', recent_five_years={'positive_periods': 3, 'price_sample_sufficient': False})])
    diag = owner.economic_price_diagnostics(source, inp)
    assert diag['provider']['PER']['history_status'] == 'INSUFFICIENT'
    assert diag['provider']['PER']['denominator_status'] == 'QUALIFIED'
    assert diag['provider']['PBR']['denominator_status'] == 'MISSING'
    assert diag['official']['PER']['arithmetic_count'] == 0
    assert diag['provider']['PER']['arithmetic_count'] == 0
    blocked = owner.economic_price_diagnostics(source, inp, blocked=['source:eps'])
    assert 'reported_per_share' not in blocked['official']['PER']
    assert 'SOURCE_USE_RESTRICTED' in blocked['official']['PER']['reasons']


def test_no_price_range_can_still_cite_a_specific_filing_period_without_promoting_it_to_ttm():
    matched = dict(metric='diluted_eps', occurrence_id='filing:current', accession='annual-filing',
        role='ANNUAL', unit='USD/shares', context_id='annual', publication_date='2026-10-20',
        primary_sha256='filing:document', period_start='2025-09-01', period_end='2026-08-31',
        value=70, reported_components={'NetIncomeLoss': {'value': 80, 'decimals': 0}})
    older = dict(matched, occurrence_id='filing:comparison', value=6,
                 period_start='2024-09-01', period_end='2025-08-31')
    unrelated = dict(older, accession='other-filing', occurrence_id='filing:unrelated')
    source = official_price_diagnostics({'valuation_view': {
        'denominator_candidate_inventory': [{'metric': 'diluted_eps'}],
        'official_per_share': {'PER': {'qualified': False, 'observations': [matched, unrelated, older],
                                       'reasons': ['PRICE_BASIS_UNRESOLVED']}}}}, {})
    assert [r['value'] for r in source['PER']['filing_observations']] == [70, 6]
    assert 'reported_per_share' not in source['PER']
    req = method_request(with_ranges=False, official=source)
    inp = req['provider_request']['input']
    out = next(r for r in outputs(req) if r['new_buyer'] == 'ATTRACTIVE')
    out['valuation_context']['business_evidence_refs'] = ['business:p']
    assert set(out['official_valuation_refs']) == {'PER'} and 'economic_price_review' not in out
    out['official_valuation_refs']['PER'] = ['filing:current']
    assert contract.validate_output(out, inp)['status'] == 'PASS'
    out['official_valuation_refs']['PER'] = ['filing:unrelated']
    assert contract.validate_output(out, inp)['status'] == 'FAIL'

def test_preexisting_candidate_keeps_own_basis_and_origin_even_if_separate_filing_is_unusable():
    quote = dict(value=100, currency='USD', as_of='2026-10-01', basis='regular_close')
    original_context = context(quote)
    old = historical_price_context(original_context)['candidates']
    source = official_price_diagnostics({}, {})
    source['PER']['reported_per_share'] = dict(quote_basis_comparable=False,
        occurrence_ids=['unrelated:filing-per'], evidence_refs=['unrelated:filing-document'])
    new = historical_price_context(dict(original_context, official_price_diagnostics=source))['candidates']
    for original, row in zip(old, new, strict=True):
        assert {k: v for k, v in row.items() if k not in {'origin','quote_basis_comparable'}} == original
        assert row['origin'] == 'CANONICAL_HISTORICAL' and row['quote_basis_comparable'] is True
        assert 'unrelated:filing-document' not in row['evidence_refs']
    inp = method_request(official=source)['provider_request']['input']
    diag = inp['economic_price_diagnostics']
    assert diag['arithmetic_count'] == diag['selectable_count'] == 2
    assert all(r['arithmetic_count'] == 0 for origin in ('provider','official') for r in diag[origin].values())
    assert all(r['arithmetic_count'] == r['selectable_count'] == 1 for r in diag['canonical_history'].values())
    assert diag['official']['PER']['history_status'] == 'MISSING'
    denied = context(quote, basis='UNRESOLVED')
    assert historical_price_context(dict(denied, official_price_diagnostics=source)) is None
