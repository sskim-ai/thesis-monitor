from copy import deepcopy

import pytest

from app.services import valuation_method_owner as owner
from app.services.economic_review_context import multiple_stress
from app.services.integrated_decision_guidance import prompt_guidance
from app.services.integrated_investment_decision import prepare_business_valuation
from tests.test_integrated_investment_decision import business_fixture


def inputs():
    c = dict(candidate_id='case', status='MODEL_METHOD_REVIEW_REQUIRED',
             method_id='FY1_EPS_MULTIPLE', assumptions=dict(basis='BUSINESS_JUDGMENT'),
             denominator=dict(ref_id='den', origin='REPORTED_ESTIMATE'),
             calculation=dict(prices=dict(low=80, base=100, high=125)))
    q = dict(quote_state='QUALIFIED_COMPLETED_CLOSE',quote_value=100,denominator_ref='den')
    return c, q


def test_inverse_is_per_share_change_not_new_target():
    c,q = inputs()
    original = deepcopy(c)
    stress = multiple_stress(c, q)
    assert stress['fixed_multiple_change_pct'] == dict(low=25, base=0, high=-20)
    assert not stress['price_target_authority'] and c == original
    value = dict(candidate=c, method_review_audit=[{}], state='VALUE_RANGE_ONLY',
        comparison={'state':'CURRENT_PRICE_COMPARISON_QUALIFIED'},
        economic_review_context=dict(assumption_diagnostics=[stress], quote_diagnostics=[q]))
    assert owner._selected_stress(value) == stress['fixed_multiple_change_pct']
    assert owner._selected_stress(dict(value, state='METHOD_REJECTED')) is None
    stress['fixed_multiple_change_pct']['low'] = 50
    with pytest.raises(ValueError, match='diagnostic_mismatch'):
        owner._selected_stress(value)


@pytest.mark.parametrize('change', ['restricted','wrong_ref','unavailable','sensitivity','zero','nonfinite'])
def test_no_reverse_stress_without_qualified_inputs(change):
    c,q = inputs()
    if change == 'restricted':
        c['denominator']['source_context'] = {'comparison_eligible': False}
    if change == 'wrong_ref':
        q['denominator_ref'] = 'other'
    if change == 'unavailable':
        q['quote_state'] = 'CONFLICT'
    if change == 'sensitivity':
        c['status'] = 'SENSITIVITY_ONLY'
    if change == 'zero':
        c['calculation']['prices']['low'] = 0
    if change == 'nonfinite':
        q['quote_value'] = 'NaN'
    assert multiple_stress(c,q) is None


def test_production_assumptions_remain_blind(tmp_path):
    session, _ = business_fixture(tmp_path)
    session.multi_source_valuation = True
    item = prepare_business_valuation(session, 'SYN_A')
    assert item['inputs']['multiple_stress_review']
    assert 'current_prices' not in item['model_context']
    assert 'scale of the multiple' in item['prompt']
    assert 'missing protection' in prompt_guidance()
