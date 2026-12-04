"""Known-scale holder arithmetic, hypothetical fills and actual model choice stay separate."""

from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services.exact_research_holder import project_holder
from app.services.exact_research_holder_quantitative import render_quantitative_context
from app.services.exact_research_holder_review import build_context, enrich_context, validate_context, validate_output
from app.services.unified_snapshot_contract import digest
from tests.test_exact_research_holder_review import reviewed_output


SESSION = '2026-12-03'
AS_OF = '2026-12-04T00:00:00+00:00'


def supplied(value, status='KNOWN'):
    return dict(status=status, value=value)


def fixture(*, quantity=None, cash=None, examples=False, choices=False):
    inputs = dict(average_cost=supplied('10000'))
    if quantity is not None:
        inputs['quantity'] = supplied(quantity, 'EXAMPLE' if examples else 'KNOWN')
    if cash is not None:
        inputs['available_cash'] = supplied(cash, 'EXAMPLE' if examples else 'KNOWN')
    current = future = []
    if choices:
        inputs.update(comparison_price=supplied('8000'), holding_period=supplied('6개월'),
            realized_pnl=dict(status='UNKNOWN', value=None), observed_price=supplied('9100'))
        current = [dict(action='HOLD', reason='기존 보유'),
                   dict(action='ADD', reason='가정 증액', quantity='25'),
                   dict(action='REDUCE', reason='가정 축소', quantity='25')]
        future = [dict(action='ADD', assumed_price='8500', assumed_quantity='25', invalidation='8000',
            target='10000', available_cash_at_fill='250000', horizon='6개월',
            condition='조건 확인', unfilled='미체결', failed_before_fill='조건 실패')]
    payload = dict(version='TM_RESEARCH_CONTEXT_V1', analysis_as_of=AS_OF,
        instrument=dict(ticker='SYNTH', market='KR', exchange='KOSDAQ', currency='KRW', share_basis='TRADED_SECURITY'),
        stock=None, user_inputs=inputs, independent_analysis=None, current_choices=current, future_scenarios=future)
    projection = dict(context=payload, sha256=digest(payload), allowed_states=['HOLD', 'ADD', 'REDUCE', 'REVIEW'],
        calculations=dict(current=[], future=[], input_statuses={key: value['status'] for key, value in inputs.items()}))
    quote = dict(value=9000, currency='KRW', as_of=SESSION, basis='adjusted_close', ref_id='canonical:price')
    technical = dict(reference_price=9000, invalidation=8500, current_target=9500, chart_only=True,
        currency='KRW', as_of=SESSION, evidence_ref='canonical:support:fixture', candidate_id='support-fixture')
    context = build_context(projection, None, ticker='SYNTH', completed_session=SESSION, analysis_as_of=AS_OF)
    return projection, context, quote, technical


def test_average_cost_only_yields_ratios_without_inventing_quantity_or_account_return():
    projection, context, quote, technical = fixture()
    original = deepcopy(context)
    enriched = enrich_context(context, quote, selected_entry_scenario=technical)
    assert context == original and enriched['projection'] == projection
    data = enriched['quantitative_context']
    current = data['known_inputs']['current']
    assert Decimal(current['price_return_ratio']).quantize(Decimal('0.0001')) == Decimal('-0.1000')
    assert Decimal(current['required_rise_to_cost_ratio']).quantize(Decimal('0.0001')) == Decimal('0.1111')
    assert current['price_gap_per_share'] == '-1000'
    assert current['quantity'] is current['cost_basis'] is current['remaining_unrealized_price_pnl'] is None
    assert current['actual_account_return'] is None
    assert not data['cost_quote_basis_verified'] and not data['actual_account_return_verified']
    assert data['known_inputs']['existing_position_risk']['position_forward_change'] is None
    assert validate_context(enriched) == enriched
    text = '\n'.join(render_quantitative_context(data))
    assert '-10.00%' in text and '+11.11%' in text and '총 손익은 계산하지 않았습니다' in text
    assert '조정 기준이 같다는 조건' in text and '계좌 수익률은 확인되지' in text


def test_example_quantities_are_separate_from_known_scale_and_never_promoted():
    projection, context, quote, technical = fixture(quantity='100', cash='250000', examples=True, choices=True)
    data = enrich_context(context, quote, selected_entry_scenario=technical)['quantitative_context']
    assert data['input_statuses']['quantity'] == 'EXAMPLE'
    assert data['known_inputs']['current']['quantity'] is None
    assert data['known_inputs']['current_scenarios'][1]['state'] == 'POSITION_QUANTITY_UNKNOWN'
    assert data['assumed_examples']['scope'] == 'ASSUMED_EXAMPLES_ONLY'
    assert data['assumed_examples']['current']['remaining_unrealized_price_pnl'] == '-100000'
    assert data['assumed_examples']['current_scenarios'][1]['state'] == 'ASSUMED_FILL'
    assert projection['context']['user_inputs']['quantity']['status'] == 'EXAMPLE'


def test_same_price_same_capital_comparison_and_pre_vs_post_fill_risks():
    _, context, quote, technical = fixture(quantity='100', cash='250000', choices=True)
    data = enrich_context(context, quote, selected_entry_scenario=technical)['quantitative_context']['known_inputs']
    assert data['current']['price'] == '9000'  # The original 9100 user scenario remains unchanged in projection.
    assert data['comparison_scope']['evaluation_price'] == '8000'
    assert data['comparison_scope']['horizon'] == '6개월'
    assert data['existing_position_risk']['position_forward_change'] == '-50000'
    add, reduce = data['current_scenarios'][1:]
    assert add['state'] == reduce['state'] == 'ASSUMED_FILL'
    assert add['same_capital_comparison'] == reduce['same_capital_comparison'] == 'SAME_SUPPLIED_CASH'
    assert add['comparison']['starting_capital'] == reduce['comparison']['starting_capital'] == '1150000'
    assert add['comparison']['hold_unrealized'] == reduce['comparison']['hold_unrealized'] == '-200000'
    assert reduce['scenario_realized'] == '-25000'
    assert reduce['comparison']['scenario_cost_basis_pnl'] == '-175000'
    future = data['future_scenarios'][0]
    assert future['unfilled_comparison'] == future['failed_before_fill_comparison'] == future['hold_benchmark']
    assert future['unfilled'] == future['failed_before_fill'] == 'NO_TRADE'
    assert future['comparison']['historical_realized'] is None
    path = future['hypothetical_fill_risk']
    assert path['current_to_fill'] == '-50000' and path['fill_to_invalidation'] == '-62500'
    assert path['current_forward_change'] == '-112500'
    assert path['hold_pnl_at_invalidation'] == '-200000' and path['total_pnl_at_invalidation'] == '-212500'
    assert path['same_price_pnl_at_fill_before'] == path['same_price_pnl_at_fill_after'] == '-150000'
    assert not path['invalidation_is_execution_price']
    assert Decimal(path['break_even_at_fill']['changed_required_rise_ratio']) < Decimal(
        path['break_even_at_fill']['existing_required_rise_ratio'])


def test_changed_funding_never_claims_same_capital_and_unknown_cash_never_claims_fill():
    projection, _, quote, technical = fixture(quantity='100', cash='250000', choices=True)
    projection['context']['future_scenarios'][0]['available_cash_at_fill'] = '500000'
    projection['sha256'] = digest(projection['context'])
    context = build_context(projection, None, ticker='SYNTH', completed_session=SESSION, analysis_as_of=AS_OF)
    row = enrich_context(context, quote)['quantitative_context']['known_inputs']['future_scenarios'][0]
    assert row['same_capital_comparison'] == 'FUNDING_CHANGE_UNRESOLVED'
    assert 'starting_capital' not in row['comparison'] and 'evaluated_capital' not in row['comparison']
    _, context, quote, technical = fixture(quantity='100', choices=True)
    row = enrich_context(context, quote, selected_entry_scenario=technical)[
        'quantitative_context']['known_inputs']['current_scenarios'][1]
    assert row['state'] == 'AVAILABLE_CASH_UNKNOWN'
    assert 'cash_after' not in row and 'comparison' not in row
    assert row['hypothetical_fill_risk']['scope'] == 'FILLED_BRANCH_NOT_EXECUTION_FEASIBILITY'


@pytest.mark.parametrize('change', [dict(currency='USD'), dict(as_of='2026-12-02'), dict(ref_id=''), dict(value=0)])
def test_mismatched_or_incomplete_quote_does_not_produce_a_ratio(change):
    _, context, quote, _ = fixture()
    data = enrich_context(context, dict(quote, **change))['quantitative_context']
    assert data['status'] == 'UNAVAILABLE'
    assert data['unavailable_reasons'] and 'known_inputs' not in data


def test_calculation_or_selected_candidate_tampering_is_rejected():
    _, context, quote, technical = fixture()
    enriched = enrich_context(context, quote, selected_entry_scenario=technical)
    enriched['quantitative_context']['known_inputs']['current']['price_return_ratio'] = '0.2'
    with pytest.raises(ValueError, match='quantitative_calculation_changed'):
        validate_context(enriched)
    with pytest.raises(ValueError, match='technical_comparison_binding_changed'):
        enrich_context(context, quote, selected_entry_scenario=dict(technical, reference_price=8900))


@pytest.mark.parametrize('action', ['HOLD', 'ADD', 'REDUCE', 'REVIEW'])
def test_derived_numbers_reach_private_render_without_changing_model_action(monkeypatch, action):
    from app.services import monitoring_summary

    projection, context, quote, technical = fixture()
    private = enrich_context(context, quote, selected_entry_scenario=technical)
    reviewed = reviewed_output(private, action)
    assert validate_output(reviewed, private) == reviewed
    monkeypatch.setattr(monitoring_summary, 'accepted_stock_summary', lambda *a: dict(
        holder='REVIEW', economic='ATTRACTIVE', technical='MIXED', action_class='WAIT', action='공통 판단'))
    plan = SimpleNamespace(base=SimpleNamespace(accepted_calibration=SimpleNamespace(decision={'holder_reason': '공통 근거'})),
        b2_result={'output': {'new_buyer_shadow': {'active_risk_refs': [], 'personal_holder_review': reviewed}}},
        b2_request={'provider_request': {'input': {'personal_holder_context': private}}}, acceptance_sha256='a' * 64)
    finding = project_holder(projection, None, packet=SimpleNamespace(ticker='SYNTH'), plan=plan,
        entry_context={}, company_text_sha256='b' * 64)
    assert finding['review']['state'] == finding['current']['action'] == action
    assert finding['calculations'] == projection['calculations']
    assert finding['quantitative_context'] == private['quantitative_context']
    assert '-10.00%' in finding['text'] and '11.11%' in finding['text']
    assert finding['current']['actual_execution'] != 'CONDITIONAL_ON_SUPPLIED_ASSUMPTIONS'


@pytest.mark.parametrize(('original_price', 'accepted_price', 'old_state', 'new_state'), [
    ('100', 200, 'ASSUMED_FILL', 'INSUFFICIENT_CASH'),
    ('200', 100, 'INSUFFICIENT_CASH', 'ASSUMED_FILL'),
])
@pytest.mark.parametrize('enriched', [False, True])
def test_execution_description_uses_the_same_price_as_the_consumed_calculation(
        monkeypatch, original_price, accepted_price, old_state, new_state, enriched):
    from app.services import monitoring_summary

    projection, _, quote, _ = fixture(quantity='10', cash='150')
    payload = projection['context']
    payload['user_inputs'].update(average_cost=supplied('80'), observed_price=supplied(original_price))
    payload['current_choices'] = [dict(action='ADD', reason='합성 조건 비교', quantity='1')]
    projection['sha256'] = digest(payload)
    projection['calculations']['current'] = [dict(action='ADD', state=old_state)]
    original = deepcopy(projection)
    private = build_context(projection, None, ticker='SYNTH', completed_session=SESSION, analysis_as_of=AS_OF)
    if enriched:
        private = enrich_context(private, dict(quote, value=accepted_price))
    reviewed = reviewed_output(private, 'ADD')
    monkeypatch.setattr(monitoring_summary, 'accepted_stock_summary', lambda *a: dict(
        holder='REVIEW', economic='NEUTRAL', technical='MIXED', action_class='WAIT', action='공통 판단'))
    plan = SimpleNamespace(base=SimpleNamespace(accepted_calibration=SimpleNamespace(decision={'holder_reason': '공통 근거'})),
        b2_result={'output': {'new_buyer_shadow': {'active_risk_refs': [], 'personal_holder_review': reviewed}}},
        b2_request={'provider_request': {'input': {'personal_holder_context': private}}}, acceptance_sha256='a' * 64)
    finding = project_holder(projection, None, packet=SimpleNamespace(ticker='SYNTH'), plan=plan,
        entry_context={}, company_text_sha256='b' * 64)
    expected_state = new_state if enriched else old_state
    assert finding['current']['candidate_states'] == [expected_state]
    assert finding['current']['actual_execution'] == (
        'CONDITIONAL_ON_SUPPLIED_ASSUMPTIONS' if expected_state == 'ASSUMED_FILL'
        else 'ACTUAL_CONSTRAINTS_UNRESOLVED_OR_FAILED')
    assert finding['review']['state'] == 'ADD' and finding['adjudication']['output'] == reviewed
    assert finding['calculations'] == original['calculations'] and projection == original


def test_hold_with_supplied_cash_does_not_claim_cash_is_unknown():
    projection, _, quote, _ = fixture(quantity='100', cash='250000', choices=True)
    projection['context']['current_choices'] = [dict(action='HOLD', reason='유지 비교')]
    projection['context']['future_scenarios'] = []
    projection['sha256'] = digest(projection['context'])
    context = build_context(projection, None, ticker='SYNTH', completed_session=SESSION, analysis_as_of=AS_OF)
    enriched = enrich_context(context, quote)
    row = enriched['quantitative_context']['known_inputs']['current_scenarios'][0]
    assert row['state'] == 'NO_TRADE' and row['same_capital_comparison'] == 'SAME_SUPPLIED_CASH'
    assert '현금이 미상 또는 변경' not in '\n'.join(render_quantitative_context(enriched['quantitative_context']))
    assert validate_context(enriched) == enriched


@pytest.mark.parametrize(('action', 'state', 'capital'), [
    ('ADD', 'AVAILABLE_CASH_UNKNOWN', 'CASH_UNKNOWN'),
    ('REDUCE', 'ASSUMED_FILL', 'SAME_SUPPLIED_CASH'),
])
def test_future_cash_scope_matches_the_cash_actually_used_by_trade_math(action, state, capital):
    projection, _, quote, _ = fixture(quantity='100', cash='250000', choices=True)
    future = projection['context']['future_scenarios'][0]
    future['action'] = action
    del future['available_cash_at_fill']
    projection['sha256'] = digest(projection['context'])
    context = build_context(projection, None, ticker='SYNTH', completed_session=SESSION, analysis_as_of=AS_OF)
    enriched = enrich_context(context, quote)
    row = enriched['quantitative_context']['known_inputs']['future_scenarios'][0]
    assert row['state'] == state and row['same_capital_comparison'] == capital
    if action == 'ADD':
        assert 'cash_after' not in row and 'comparison' not in row
    assert validate_context(enriched) == enriched


def test_unavailable_reference_cannot_reuse_the_old_affordable_trade_state(monkeypatch):
    from app.services import monitoring_summary

    projection, _, quote, _ = fixture(quantity='100', cash='250000', choices=True)
    projection['calculations']['current'] = [dict(action='ADD', state='ASSUMED_FILL')]
    private = build_context(projection, None, ticker='SYNTH', completed_session=SESSION, analysis_as_of=AS_OF)
    private = enrich_context(private, dict(quote, currency='USD'))
    reviewed = reviewed_output(private, 'ADD')
    monkeypatch.setattr(monitoring_summary, 'accepted_stock_summary', lambda *a: dict(
        holder='REVIEW', economic='NEUTRAL', technical='MIXED', action_class='WAIT', action='공통 판단'))
    plan = SimpleNamespace(base=SimpleNamespace(accepted_calibration=SimpleNamespace(decision={'holder_reason': '공통 근거'})),
        b2_result={'output': {'new_buyer_shadow': {'active_risk_refs': [], 'personal_holder_review': reviewed}}},
        b2_request={'provider_request': {'input': {'personal_holder_context': private}}}, acceptance_sha256='a' * 64)
    finding = project_holder(projection, None, packet=SimpleNamespace(ticker='SYNTH'), plan=plan,
        entry_context={}, company_text_sha256='b' * 64)
    assert finding['current']['candidate_states'] == ['REFERENCE_PRICE_COMPARISON_UNAVAILABLE']
    assert finding['current']['actual_execution'] == 'ACTUAL_CONSTRAINTS_UNRESOLVED_OR_FAILED'
    assert finding['calculations']['current'][0]['state'] == 'ASSUMED_FILL'
    assert finding['review']['state'] == 'ADD'

