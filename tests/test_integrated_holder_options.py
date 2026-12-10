"""Real holder math and B/B2 acceptance for a non-first tactical choice."""
from copy import deepcopy

import pytest

from app.services import integrated_investment_decision as integrated
from app.services import new_buyer_base_contract as base
from app.services import new_buyer_request_owner as b2
from app.services.exact_research_holder_review import build_context
from app.services.unified_snapshot_contract import digest, encoded
from tests.test_exact_research_holder_quantitative import fixture as quantitative_fixture
from tests.test_exact_research_holder_review import reviewed_output
from tests.test_integrated_investment_decision import decision_fixture
from tests.test_newbuyer_b2_v2 import inputs as buyer_inputs


def holder_decision_fixture(monkeypatch):
    session, ticker = decision_fixture(monkeypatch)
    prepared = integrated.prepare_decision_context(session, ticker)
    candidates = [dict(candidate_id=choice, ticker=ticker, security_id='security-A',
        low=90, high=110, currency='USD', price_basis='regular_close', as_of='2026-10-01',
        eligible=True, relation_basis_proven=True, evidence_refs=['entry:'+choice])
        for choice in ('first-zone', 'selected-zone')]
    prepared['entries'] = dict(tactical_candidates=deepcopy(candidates))
    prepared['schema'] = integrated.domain.c.decision_schema('EVIDENCE_BASED',
        prepared['capability'], prepared['ranges'], prepared['entries'], {})
    monkeypatch.setattr(integrated, 'prepare_decision_context', lambda *args: deepcopy(prepared))
    projection, _, _, _ = quantitative_fixture(quantity='100', cash='25000', choices=True)
    payload = projection['context']
    payload['instrument'].update(ticker=ticker, market='US', exchange='NASDAQ', currency='USD')
    payload['analysis_as_of'] = '2026-10-02T00:00:00+00:00'
    for key, value in {'average_cost':'110', 'observed_price':'100', 'comparison_price':'80'}.items():
        payload['user_inputs'][key]['value'] = value
    payload['future_scenarios'][0].update(assumed_price='85', invalidation='80', target='110',
                                         available_cash_at_fill='25000')
    projection['sha256'] = digest(payload)
    private = build_context(projection, None, ticker=ticker, completed_session='2026-10-01',
                            analysis_as_of=payload['analysis_as_of'])

    def buyer_request(session, ticker, accepted, context, bundle):
        arguments = buyer_inputs(legacy=False, overall=accepted['overall_direction'])
        first = arguments['v1_request']
        subject = first['subject']
        subject.update(capability=deepcopy(prepared['capability']),
            frozen_business_claims=deepcopy(session.cores[ticker]['atomic_claims']),
            frozen_authority=dict(core=digest(session.cores[ticker]), pass_a=digest(session.arows[ticker]),
                accepted_b=digest(accepted), context=digest(context)),
            economic_context=deepcopy(context['economic_context']),
            valuation_history_policy=integrated.CURRENT_ONLY,
            tactical_catalog=deepcopy(candidates), selected_tactical_candidate=accepted['tactical_choice'])
        choice = accepted['tactical_choice']
        subject['selected_entry_scenario'] = dict(candidate_id=choice, reference_price=100,
            invalidation=90 if choice == 'first-zone' else 80, current_target=120,
            chart_only=True, currency='USD', as_of='2026-10-01', evidence_ref='entry:'+choice)
        first['output_schema'] = base.output_schema(subject)
        first['request_sha256'] = digest({k:v for k,v in first.items() if k != 'request_sha256'})
        return b2.build_request(**arguments, compact_wire=True, personal_holder_context=private,
                                valuation_history_policy=integrated.CURRENT_ONLY)

    monkeypatch.setattr(integrated, '_buyer_request', buyer_request)
    return session, ticker


def accepted_other_option(monkeypatch):
    session, ticker = holder_decision_fixture(monkeypatch)
    request = integrated.build(session, ticker)
    raw = integrated._schema_sample(request['schema'])
    raw['decision']['tactical_choice'] = 'selected-zone'
    # An actual personal review is checked by the unchanged holder validator.
    template = integrated._buyer_request(session, ticker,
        integrated.domain.c.schemas.normalize_decision(raw['decision']),
        request['backend']['prepared']['context'], None)
    raw['new_buyer_shadow']['personal_holder_review'] = reviewed_output(
        b2.semantic_input(template)['personal_holder_context'])
    result = integrated.accept(session, ticker, raw, request)
    return request, raw, result


def test_non_first_choice_uses_its_own_actual_input_arithmetic(monkeypatch):
    request, raw, result = accepted_other_option(monkeypatch)
    context = request['context']
    assert context['holder_quantitative_input_version'] == integrated.HOLDER_OPTIONS
    root = context['personal_holder_context']['quantitative_context']
    assert root['selected_entry_scenario'] == {}
    assert root['known_inputs']['existing_position_risk'] is None
    assert 'hypothetical_fill_risk' not in root['known_inputs']['current_scenarios'][1]
    first, selected = context['tactical_options']
    first_q, selected_q = (row['personal_holder_quantitative_context'] for row in (first,selected))
    assert first_q['known_inputs']['existing_position_risk']['position_forward_change'] == '-1000'
    assert selected_q['known_inputs']['existing_position_risk']['position_forward_change'] == '-2000'
    assert selected_q == result['b2_request']['provider_request']['input']['personal_holder_context']['quantitative_context']
    assert result['b_row']['tactical_choice'] == 'selected-zone'
    assert integrated.verify_derivation(raw, request, result)['status'] == 'PASS'
    assert result['receipt']['separate_b2_model_call'] is False
    assert 'authorization' not in result


@pytest.mark.parametrize('change', ['first_calculations', 'root_calculations', 'duplicate_choice', 'unknown_version'])
def test_changed_actual_holder_option_cannot_be_hidden_in_derived_receipts(monkeypatch, change):
    request, raw, result = accepted_other_option(monkeypatch)
    context = request['context']
    if change == 'first_calculations':
        context['tactical_options'][1]['personal_holder_quantitative_context'] = deepcopy(
            context['tactical_options'][0]['personal_holder_quantitative_context'])
    elif change == 'root_calculations':
        context['personal_holder_context']['quantitative_context']['known_inputs']['existing_position_risk'] = deepcopy(
            context['tactical_options'][0]['personal_holder_quantitative_context']['known_inputs']['existing_position_risk'])
    elif change == 'duplicate_choice':
        context['tactical_options'].append(deepcopy(context['tactical_options'][1]))
    else:
        context['holder_quantitative_input_version'] = 'UNSUPPORTED'
    # Even an otherwise rebound receipt cannot bless a different holder input.
    result['receipt']['integrated_input_sha256'] = digest(context)
    result['receipt'] = integrated._sealed({k:v for k,v in result['receipt'].items() if k != 'receipt_sha256'})
    result['b2_accepted']['integrated_derivation'] = result['receipt']
    with pytest.raises(ValueError, match='integrated_holder_'):
        integrated.verify_derivation(raw, request, result)


def test_historical_unversioned_input_remains_byte_preserving(monkeypatch):
    request, raw, result = accepted_other_option(monkeypatch)
    context = request['context']
    context.pop('holder_quantitative_input_version')
    historical = deepcopy(result['b2_request']['provider_request']['input']['personal_holder_context'])
    historical['quantitative_context'].pop('selected_entry_scenario')
    context['personal_holder_context'] = historical
    for option in context['tactical_options']:
        option.pop('personal_holder_quantitative_context')
    result['receipt']['integrated_input_sha256'] = digest(context)
    result['receipt'] = integrated._sealed({k:v for k,v in result['receipt'].items() if k != 'receipt_sha256'})
    result['b2_accepted']['integrated_derivation'] = result['receipt']
    before = encoded(dict(request=request, result=result, raw=raw))
    assert integrated.verify_derivation(raw, request, result)['status'] == 'PASS'
    assert before == encoded(dict(request=request, result=result, raw=raw))
