import pytest

from app.services.campaign_runtime_cap import apply_plan_http_event, apply_runtime_event, runtime_state
from app.services.exact_research_admission import valid_provider_scope


@pytest.mark.parametrize(("providers", "maximum", "accepted"), [
    ({"sec_edgar": None}, None, True),
    ({"sec_edgar": 3}, 3, True),
    ({"sec_edgar": None, "kiwoom": 1}, None, False),
    ({"sec_edgar": 3}, None, False),
    ({"sec_edgar": None}, 3, False),
])
def test_standing_provider_permission_cannot_be_mixed_with_numeric_caps(providers, maximum, accepted):
    assert valid_provider_scope(providers, maximum) is accepted


def test_dynamic_scope_keeps_frozen_slots_and_named_provider_permission():
    def receipt(provider):
        return dict(market="us", http_budget=dict(total=1, providers={provider: 1}),
                    http_slots={"document": provider}, sha256="plan")

    identity = dict(plan_http_market="us", runtime_cap={"endpoints": {"sec_edgar": [], "finnhub": []}},
                    exact_research_limits=dict(max_http=None, providers={"sec_edgar": None},
                                               identity_http={"sec_edgar": 2}),
                    children={"us": {"generation": "fixture"}})
    state = runtime_state()
    with pytest.raises(ValueError, match="exact_research_provider_or_physical_budget_exceeded"):
        apply_plan_http_event(state, "PLAN", receipt("finnhub"), identity)
    apply_plan_http_event(state, "PLAN", receipt("sec_edgar"), identity)
    intent = dict(kind="HTTP", market="us", provider="sec_edgar", key="HTTP:us:document", plan="plan")
    apply_plan_http_event(state, "INTENT", intent, identity)
    apply_runtime_event(state, "PHYSICAL_INTENT", dict(
        provider="sec_edgar", attempt_id="first", market="us", phase="SOURCE", generation="fixture"), identity)
    with pytest.raises(ValueError, match="PHYSICAL_OUTSIDE_FROZEN_SOURCE_SLOTS"):
        apply_plan_http_event(state, "INTENT", intent, identity)
