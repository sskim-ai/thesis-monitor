"""Conditional holder arithmetic using an already accepted research price.

The user envelope remains unchanged. A research quote is price evidence, while
the user's cost, quantity and cash remain private assertions. In particular,
the personal-context contract does not establish a split/adjustment basis for
cost: every cost comparison below explicitly preserves that uncertainty.
"""

from copy import deepcopy
from decimal import Decimal, InvalidOperation

from app.services.research_holder_math import (
    Position, add_path, apply_trade, break_even_comparison, compare_exposure, compare_value,
)


CONTRACT = 'tm-private-holder-quantitative-v1'
INPUTS = ('average_cost', 'quantity', 'available_cash', 'realized_pnl', 'comparison_price')
INSTRUCTIONS = (
    'The separate quantitative_context is deterministic conditional arithmetic, not an account '
    'verification or a new recommendation. Its reference_price is the accepted completed-session '
    'research price; it does not replace the original user scenario price or projection. Use '
    'known_inputs and assumed_examples separately. A price-return ratio can be discussed without '
    'a known quantity, but total P&L and exposure require the supplied quantity. Cost and quote '
    'split/adjustment compatibility remains unverified: make that condition explicit, and never '
    'call the result an actual account return. Fees, dividends and unknown historical realized '
    'P&L are not included. Compare each strategy to its hold benchmark at the same evaluation '
    'price and stated horizon; do not claim equal capital when funding changed. A lower average '
    'cost reduces the break-even rise but does not remove the existing loss or increase the '
    'probability of success. Discuss existing-position risk before hypothetical added-position '
    'risk. An invalidation level is a comparison level, not an assumed executable stop price. '
    'Missing amounts or horizon must remain missing. The arithmetic never chooses HOLD/ADD/REDUCE.'
)


def _number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return result if result.is_finite() else None


def _positive(value):
    value = _number(value)
    return value if value is not None and value > 0 else None


def _input(payload, key, *, examples=False):
    field = payload['user_inputs'].get(key) or {}
    allowed = {'KNOWN', 'EXAMPLE'} if examples else {'KNOWN'}
    return _number(field.get('value')) if field.get('status') in allowed else None


def _serialize(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {key: _serialize(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_serialize(item) for item in value]
    return value


def _horizon(payload, *, examples=False):
    row = payload['user_inputs'].get('holding_period') or {}
    return row.get('value') if row.get('status') in ({'KNOWN', 'EXAMPLE'} if examples else {'KNOWN'}) else None


def _scope(position, *, reference, evaluation, horizon):
    result = dict(evaluation_price=evaluation, horizon=horizon,
        horizon_state='SUPPLIED_HORIZON' if horizon else 'UNSPECIFIED_PRICE_COMPARISON_ONLY',
        available_cash=position.cash, historical_realized=position.past_realized)
    if evaluation is not None:
        result['hold_benchmark'] = dict(
            **compare_value(position, position, observed_price=reference, comparison_price=evaluation),
            **compare_exposure(position, position, comparison_price=evaluation, scenario_realized=Decimal(0)))
    return result


def _capital_comparison(current_cash, scenario_cash):
    if current_cash is None or scenario_cash is None:
        return 'CASH_UNKNOWN'
    return 'SAME_SUPPLIED_CASH' if current_cash == scenario_cash else 'FUNDING_CHANGE_UNRESOLVED'


def _scenario(row, position, *, reference, evaluation, horizon, future, technical):
    action = row['action']
    result = dict(action=action, **_scope(position, reference=reference, evaluation=evaluation,
        horizon=row.get('horizon') if future and row.get('horizon') else horizon))
    if future:
        result.update(unfilled='NO_TRADE', failed_before_fill='NO_TRADE')
        if 'hold_benchmark' in result:
            result['unfilled_comparison'] = deepcopy(result['hold_benchmark'])
            result['failed_before_fill_comparison'] = deepcopy(result['hold_benchmark'])
    quantity = _positive(row.get('assumed_quantity' if future else 'quantity'))
    execution = _positive(row.get('assumed_price')) if future else reference
    if action == 'HOLD':
        result.update(state='NO_TRADE', comparison=deepcopy(result.get('hold_benchmark')),
            same_capital_comparison=_capital_comparison(position.cash, position.cash))
        return result
    if quantity is None or execution is None:
        return dict(result, state='TRADE_PRICE_OR_QUANTITY_NOT_SUPPLIED')
    cash = _number(row.get('available_cash_at_fill')) if future else position.cash
    outcome = apply_trade(position, side=action, quantity=quantity,
        observed_price=reference, execution_price=execution, when='FUTURE' if future else 'CURRENT',
        fill_state='ASSUMED_FILL', available_cash_at_fill=cash)
    # apply_trade requires explicit cash for a future ADD, while REDUCE can
    # preserve the supplied current cash. Describe the cash that it actually
    # used; present cash alone does not establish future purchasing capacity.
    scenario_cash = position.cash if action == 'REDUCE' and cash is None else cash
    capital_comparison = _capital_comparison(position.cash, scenario_cash)
    result.update(state=outcome.state, assumed_quantity=quantity, assumed_price=execution,
        same_capital_comparison=capital_comparison,
        scenario_realized=outcome.scenario_realized)
    if outcome.state == 'ASSUMED_FILL':
        result.update(position_quantity_after=outcome.position.quantity, cash_after=outcome.position.cash,
            average_cost_after=outcome.position.average_cost,
            trade_cash_flow=quantity * execution * (-1 if action == 'ADD' else 1))
        if evaluation is not None:
            result['comparison'] = compare_exposure(position, outcome.position,
                comparison_price=evaluation,
                scenario_realized=outcome.scenario_realized if action == 'REDUCE' else Decimal(0))
            if capital_comparison == 'SAME_SUPPLIED_CASH':
                result['comparison'].update(compare_value(position, outcome.position,
                    observed_price=reference, comparison_price=evaluation))
    invalidation = _positive(row.get('invalidation')) if future else _positive(technical.get('invalidation'))
    target = _positive(row.get('target')) if future else _positive(technical.get('current_target'))
    if action == 'ADD' and invalidation is not None:
        path = add_path(position, observed_price=reference, fill_price=execution,
            add_quantity=quantity, invalidation=invalidation, target=target)
        result['hypothetical_fill_risk'] = dict(scope='FILLED_BRANCH_NOT_EXECUTION_FEASIBILITY',
            invalidation_is_execution_price=False, invalidation=invalidation, **path,
            break_even_at_fill=break_even_comparison(position, fill_price=execution,
                new_average_cost=path['new_average_cost']))
    return result


def _calculations(payload, reference, technical, *, examples=False):
    values = {key: _input(payload, key, examples=examples) for key in INPUTS}
    quantity, average = values['quantity'], values['average_cost']
    position = Position(quantity=quantity, cost=quantity * average if None not in (quantity, average) else None,
        cash=values['available_cash'], past_realized=values['realized_pnl'])
    horizon, evaluation = _horizon(payload, examples=examples), values['comparison_price']
    current = dict(average_cost=average, quantity=quantity, price=reference,
        price_return_ratio=reference / average - 1 if average is not None and average > 0 else None,
        required_rise_to_cost_ratio=max(Decimal(0), average / reference - 1) if average is not None else None,
        price_gap_per_share=reference - average if average is not None else None,
        cost_basis=position.cost, marked_share_value=position.marked_value(reference),
        remaining_unrealized_price_pnl=position.unrealized(reference),
        historical_realized=position.past_realized, actual_account_return=None)
    invalidation = _positive(technical.get('invalidation'))
    risk = None
    if invalidation is not None:
        change = invalidation - reference
        risk = dict(scope='EXISTING_HOLDING_BEFORE_ANY_FUTURE_FILL', invalidation=invalidation,
            invalidation_is_execution_price=False, per_share_change=change,
            price_change_ratio=change / reference,
            position_forward_change=quantity * change if quantity is not None else None,
            cost_basis_pnl_at_invalidation=position.unrealized(invalidation))
    kwargs = dict(reference=reference, evaluation=evaluation, horizon=horizon, technical=technical)
    return dict(scope='ASSUMED_EXAMPLES_ONLY' if examples else 'SUPPLIED_KNOWN_INPUTS_ONLY',
        current=current, existing_position_risk=risk,
        comparison_scope=_scope(position, reference=reference, evaluation=evaluation, horizon=horizon),
        current_scenarios=[_scenario(row, position, future=False, **kwargs) for row in payload['current_choices']],
        future_scenarios=[_scenario(row, position, future=True, **kwargs) for row in payload['future_scenarios']])


def build_quantitative_context(projection, reference_price, *, completed_session, selected_entry_scenario=None):
    """Derive arithmetic without editing the sealed user projection or asserting basis compatibility."""
    payload = projection['context']
    quote, technical = deepcopy(reference_price or {}), deepcopy(selected_entry_scenario or {})
    reasons = []
    price = _positive(quote.get('value'))
    if price is None:
        reasons.append('REFERENCE_PRICE_UNAVAILABLE')
    if quote.get('currency') != payload['instrument']['currency']:
        reasons.append('REFERENCE_CURRENCY_MISMATCH')
    if quote.get('as_of') != completed_session:
        reasons.append('REFERENCE_COMPLETED_SESSION_MISMATCH')
    if not quote.get('basis') or not quote.get('ref_id'):
        reasons.append('REFERENCE_PRICE_BASIS_OR_EVIDENCE_MISSING')
    if technical and (technical.get('currency') != quote.get('currency')
            or technical.get('as_of') != quote.get('as_of')
            or _number(technical.get('reference_price')) != price
            or technical.get('chart_only') is not True or not technical.get('evidence_ref')):
        # The same accepted quote does not qualify a different candidate's risk.
        raise ValueError('exact_holder_technical_comparison_binding_changed')
    result = dict(contract=CONTRACT, reference_price=quote, selected_entry_scenario=technical,
        status='UNAVAILABLE' if reasons else 'CONDITIONAL_SAME_BASIS_COMPARISON', unavailable_reasons=reasons,
        currency=payload['instrument']['currency'], input_scope='USER_ASSERTED_NOT_ACCOUNT_VERIFIED',
        cost_quote_basis_verified=False, fees_included=False, dividends_included=False,
        actual_account_return_verified=False,
        input_statuses={key: (payload['user_inputs'].get(key) or {}).get('status', 'UNKNOWN') for key in INPUTS})
    if not reasons:
        result['known_inputs'] = _calculations(payload, price, technical)
        if any((row or {}).get('status') == 'EXAMPLE' for row in payload['user_inputs'].values()):
            result['assumed_examples'] = _calculations(payload, price, technical, examples=True)
    return _serialize(result)


def render_quantitative_context(value):
    """Render already validated arithmetic; never choose a holder action."""
    if value['status'] == 'UNAVAILABLE':
        return ['개인 수치 비교: 같은 통화·완료 거래일의 연구 가격 근거가 부족해 계산하지 않았습니다.']

    def amount(number):
        return format(Decimal(number), ',.2f').rstrip('0').rstrip('.')

    def percent(number):
        return f'{Decimal(number) * 100:+.2f}%'

    quote = value['reference_price']
    lines = [f"개인 수치 비교 · {quote['as_of']} 연구 가격 {amount(str(quote['value']))} {quote['currency']} ({quote['basis']})"]
    current = value['known_inputs']['current']
    if current['price_return_ratio'] is not None:
        lines.append(f"제공 평단 {amount(current['average_cost'])} 대비 단순 가격 차이는 {percent(current['price_return_ratio'])}, "
            f"평단 회복에 필요한 상승률은 {percent(current['required_rise_to_cost_ratio'])}입니다.")
        lines.append('평단과 연구 가격의 주식수·분할·조정 기준이 같다는 조건의 계산입니다. '
            '수수료·배당·과거 실현손익을 포함한 실제 계좌 수익률은 확인되지 않았습니다.')
    if current['quantity'] is None:
        lines.append('보유 수량이 없어 전체 평가금액과 총 손익은 계산하지 않았습니다.')
    elif current['remaining_unrealized_price_pnl'] is not None:
        lines.append(f"제공 수량 기준 잔여 보유의 가격 평가손익은 {amount(current['remaining_unrealized_price_pnl'])} "
            f"{value['currency']}입니다.")
    risk = value['known_inputs']['existing_position_risk']
    if risk:
        lines.append(f"추가 체결 전 기존 보유 위험: 비교 무효화 수준 {amount(risk['invalidation'])}까지 "
            f"현재 연구 가격 대비 {percent(risk['price_change_ratio'])}입니다. 실제 손절 체결가격을 뜻하지 않습니다.")
    for label, key in (('현재 선택', 'current_scenarios'), ('미래 가정', 'future_scenarios')):
        for index, row in enumerate(value['known_inputs'][key]):
            comparison = row.get('comparison') or {}
            if comparison.get('scenario_cost_basis_pnl') is not None and row['evaluation_price'] is not None:
                horizon = row.get('horizon') or '기간 미지정'
                lines.append(f"{label} {index + 1} {row['action']} · 평가가격 {amount(row['evaluation_price'])}, {horizon}: "
                    f"기존 보유 유지 손익 {amount(comparison['hold_unrealized'])}, "
                    f"가정 조정 후 잔여·이번 실현손익 합계 {amount(comparison['scenario_cost_basis_pnl'])} {value['currency']}.")
                if row.get('same_capital_comparison') != 'SAME_SUPPLIED_CASH':
                    lines.append('현금이 미상 또는 변경되어 동일 총자본의 성과 비교는 확정하지 않았습니다.')
            path = row.get('hypothetical_fill_risk') or {}
            if path.get('total_pnl_at_invalidation') is not None:
                lines.append(f"{label} {index + 1}의 추가 체결 가정 후 비교 무효화 수준 손익은 "
                    f"{amount(path['total_pnl_at_invalidation'])} {value['currency']}입니다. "
                    '평단 하락으로 기존 손실이 사라지거나 성공 확률이 높아지는 것은 아닙니다.')
    if 'assumed_examples' in value:
        lines.append('예시 입력을 사용한 계산은 별도 가정 자료이며 실제 수량·현금으로 합산하지 않았습니다.')
    return lines
