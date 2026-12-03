from copy import deepcopy

import pytest

from app.services.campaign_runtime_cap import apply_plan_http_event, apply_runtime_event, runtime_state
from app.services.exact_research_holder_review import build_context, validate_context
from app.services.unified_snapshot_contract import digest


def _begin(state, authority, provider, attempt_id):
    intent = dict(kind="HTTP", market="us", provider=provider, key="HTTP:us:" + provider, plan="plan")
    apply_plan_http_event(state, "INTENT", intent, authority)
    apply_runtime_event(state, "PHYSICAL_INTENT", dict(provider=provider, attempt_id=attempt_id,
        market="us", phase="SOURCE", generation="fixture", owner="SelectedSourceDispatcher"), authority)
    apply_runtime_event(state, "PHYSICAL_DISPATCH", {"attempt_id": attempt_id}, authority)


@pytest.mark.parametrize(("isolated", "status", "error_type", "stop"), [
    (True, 429, None, False), (True, 503, None, False), (True, None, "ReadTimeout", False),
    (True, 403, None, True), (True, None, "CancelledError", True), (False, 429, None, True),
])
def test_only_proven_research_provider_failure_allows_other_slots(isolated, status, error_type, stop):
    providers = {"fred": 2, "sec_edgar": 1}
    authority = dict(plan_http_market="us", runtime_cap=dict(endpoints={p: [] for p in providers},
        isolate_exact_research_provider_failure=isolated, stop_on_first_external_failure=True),
        exact_research_limits=dict(max_http=None, providers=dict.fromkeys(providers), identity_http={}),
        children={"us": {"generation": "fixture"}})
    state = runtime_state()
    apply_plan_http_event(state, "PLAN", dict(market="us", http_budget=dict(total=3, providers=providers),
        http_slots={name: name for name in providers}, sha256="plan"), authority)
    _begin(state, authority, "fred", "first")
    event = dict(attempt_id="first", status=status, outcome="TRANSPORT_UNKNOWN" if error_type else "HTTP_RESPONSE")
    if error_type:
        event["error_type"] = error_type
    apply_runtime_event(state, "PHYSICAL_RESULT", event, authority)
    apply_plan_http_event(state, "RESULT", {}, authority)
    assert (state["first_external_failure"] is not None) is stop
    assert state["pending"] == {}
    if not stop:
        with pytest.raises(ValueError, match="PHYSICAL_OUTSIDE_FROZEN_SOURCE_SLOTS"):
            _begin(state, authority, "fred", "repeated")
        _begin(state, authority, "sec_edgar", "independent")
        assert state["providers"] == {"fred": 1, "sec_edgar": 1}
    else:
        with pytest.raises(ValueError, match="CAP_EXHAUSTED"):
            _begin(state, authority, "sec_edgar", "independent")


def test_direct_holder_context_grants_no_chart_authority():
    payload = dict(instrument={"ticker": "COST", "currency": "USD", "market": "US"}, stock=None,
        analysis_as_of=None, user_inputs={"average_cost":{"status":"KNOWN","value":"100"}},
        independent_analysis=None, current_choices=[], future_scenarios=[])
    projection = dict(context=payload, sha256=digest(payload), allowed_states=["HOLD","ADD","REDUCE","REVIEW"])
    private = validate_context(build_context(projection, None, ticker="COST",
        completed_session="2026-12-02", analysis_as_of="2026-12-03T12:00:00+00:00"))
    assert private["stock_reference"]["chronology"] == "NOT_PROVIDED"
    forged = deepcopy(private)
    forged["stock_reference"]["current_price_authority"] = True
    with pytest.raises(ValueError, match="custody_changed"):
        validate_context(forged)
