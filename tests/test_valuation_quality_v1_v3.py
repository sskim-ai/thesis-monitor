"""V1/V3 and V2: reuse the existing owned method and decision contracts.

No provider or model is invoked. V1/V3 use the production CORE request
builder. V2 uses a synthetic admitted catalog and existing selection owner.
"""
from copy import deepcopy

from app.services import integrated_investment_decision as integrated
from app.services import valuation_method_owner as owner
from app.services.integrated_decision_guidance import PREFERENCE_REVIEW
from app.services.integrated_business_core import require_business_input_isolation
from app.services.valuation_method_scenarios import EARNINGS
from tests.test_conditional_eps_factors import fresh, staged_case
from tests.test_multi_source_valuation_owner import selection_for


def test_core_guidance_economic_magnitude_and_book_role_without_new_contract():
    _, _, prepared, _ = fresh()
    prompt = prepared['prompt']
    assert 'future realization itself is not\na prerequisite' in prompt
    assert 'which factor or multiple\ncannot be bounded' in prompt
    assert 'A book stress case may show asset downside' in prompt
    assert 'Do not\nsubstitute book merely because a forecast is uncertain' in prompt
    assert 'No industry-wide multiplier' in prompt
    assert prepared['schema'] == owner.review_schema(prepared['inputs'])
    require_business_input_isolation(prepared['model_context'])
    assert 'not independent corroboration or a precondition for using FY1' in integrated.FOLLOWING_EPS_GUIDANCE


def test_decision_preference_guidance_retains_owned_selection_and_quote_limits():
    assert 'a lower price that already compensates a bounded adverse outcome' in PREFERENCE_REVIEW
    assert 'why even the adverse\nboundary cannot supply a defensible preference' in PREFERENCE_REVIEW
    sem = staged_case()
    before = deepcopy(sem)
    choice = selection_for(sem, EARNINGS)
    preferred = owner.projection(sem, dict(method_scenario_review=choice))
    assert preferred['preferred_value'] == preferred['prices']['base'] == 52.8
    assert preferred['action_authority'] is False
    assert preferred['comparison']['entry_condition_met'] is None
    range_only = owner.projection(sem, dict(method_scenario_review=selection_for(
        sem, EARNINGS, state='VALUE_RANGE_ONLY')))
    assert range_only['preferred_value'] is None
    assert range_only['prices'] == preferred['prices']
    assert sem == before
