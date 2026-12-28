"""Fresh V2 context is pre-decision only; historical result replay stays V1."""
from copy import deepcopy

import pytest

from app.services import integrated_investment_decision as integrated
from app.services import new_buyer_request_owner as b2
from app.services.price_expectation_business_context import FIELD, PROMPT_SUFFIX
from app.services.valuation_price_implications import VERSION, EXPECTATION_VERSION
from app.services.model_input_projection import project_context
from app.services.regular_summary_presentation import _value_line
from tests.test_p2_business_counterpoints import _context


def _input(version):
    return dict(prompt_version='prompt-v1', valuation_method_owner={
        'inputs': {'price_implication_review': version}},
        economic_context=_context())


def test_fresh_context_only_after_existing_economic_context():
    old = _input(VERSION)
    before = deepcopy(old)
    b2.attach_price_expectation_business_context(old)
    b2.verify_price_expectation_business_context(old)
    assert old == before

    fresh = _input(EXPECTATION_VERSION)
    before = deepcopy(fresh)
    b2.attach_price_expectation_business_context(fresh)
    b2.verify_price_expectation_business_context(fresh)
    assert fresh['prompt_version'] == before['prompt_version'] + PROMPT_SUFFIX
    assert fresh['valuation_method_owner'] == before['valuation_method_owner']
    other = deepcopy(fresh['economic_context'])
    paired = other.pop(FIELD)
    assert other == before['economic_context']
    provider, _ = project_context('B2', fresh)
    assert provider['economic_context'][FIELD] == paired
    with pytest.raises(ValueError, match='duplicate'):
        b2.attach_price_expectation_business_context(fresh)


@pytest.mark.parametrize('corruption', ['marker', 'context', 'comparison', 'old'])
def test_predecision_context_rejects_tampering(corruption):
    fresh = _input(EXPECTATION_VERSION)
    b2.attach_price_expectation_business_context(fresh)
    if corruption == 'marker':
        fresh['prompt_version'] = 'prompt-v1'
    elif corruption == 'context':
        fresh['economic_context'].pop(FIELD)
    elif corruption == 'comparison':
        fresh['economic_context'][FIELD]['observed_pattern'] = 'FORGED'
    else:
        fresh['valuation_method_owner']['inputs']['price_implication_review'] = VERSION
    with pytest.raises(ValueError, match='v2_price_expectation'):
        b2.verify_price_expectation_business_context(fresh)


def test_integrated_template_selected_and_readback_share_the_same_wire():
    fresh = _input(EXPECTATION_VERSION)
    b2.attach_price_expectation_business_context(fresh)
    before, _ = project_context('B2', fresh)
    before['valuation_method_catalog'] = {
        'economic_review_diagnostics': {'price_implications': {'version': EXPECTATION_VERSION, 'rows': []}}}
    selected = deepcopy(before)
    selected['timing_state'] = 'OTHER'
    integrated._verify_price_expectation_wire(before, selected)
    selected['valuation_method_catalog']['economic_review_diagnostics']['price_implications']['rows'].append('forged')
    with pytest.raises(ValueError, match='integrated_price_expectation_wire_changed'):
        integrated._verify_price_expectation_wire(before, selected)
    selected = deepcopy(before)
    selected['economic_context'].pop(FIELD)
    with pytest.raises(ValueError, match='integrated_price_expectation_wire_changed'):
        integrated._verify_price_expectation_wire(before, selected)


def test_regular_summary_legacy_no_extra_line():
    assert _value_line({}, {}) is None
    assert _value_line({'economic_method': {
        'economic_review_context': {'price_implications': {'version': VERSION}}}}, {}) is None


def test_regular_summary_diagnostic_is_not_an_independent_value_range():
    block = dict(version=EXPECTATION_VERSION, price_target_authority=False,
                 action_authority=False, rows=[], provider_rows=[])
    row = {'economic_method': {'economic_review_context': {'price_implications': block}}}
    assert _value_line(row, {}) is None
    block['rows'].append(dict(denominator_ref='owned', kind='FY1_EPS',
        origin='REPORTED_ESTIMATE', period='2026.12E', multiple_unit='x',
        lower_input_multiple=10/0.9, reference_multiple=10.0, higher_input_multiple=10/1.1,
        factors=[0.9,1.0,1.1], evidence_refs=['owned-source'],
        scope='FIXED_QUALIFIED_VALUATION_QUOTE_ARITHMETIC_ONLY',
        price_target_authority=False, action_authority=False))
    line = _value_line(row, {})
    assert '산술 민감도' in line and '10.00' in line
    assert all(word not in line for word in ('목표가', '적정가', '매수'))
