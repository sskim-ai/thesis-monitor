"""Offline holder arithmetic for one already-matched security and currency.

All trades are analytical scenarios. The caller owns evidence, timing, currency
and share-basis binding. This module neither selects an action nor places trades.
"""

from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Literal


def _nonnegative(value: Decimal | None, name: str) -> None:
    if value is not None and (not value.is_finite() or value < 0):
        raise ValueError(name)


def _positive(value: Decimal, name: str) -> None:
    _nonnegative(value, name)
    if value == 0:
        raise ValueError(name)


@dataclass(frozen=True)
class Position:
    quantity: Decimal | None
    cost: Decimal | None
    cash: Decimal | None
    past_realized: Decimal | None = None

    def __post_init__(self) -> None:
        for name in ("quantity", "cost", "cash"):
            _nonnegative(getattr(self, name), name)
        if self.past_realized is not None and not self.past_realized.is_finite():
            raise ValueError("past_realized")

    @property
    def average_cost(self) -> Decimal | None:
        return self.cost / self.quantity if self.quantity and self.cost is not None else None

    def marked_value(self, price: Decimal) -> Decimal | None:
        _positive(price, "price")
        return self.quantity * price if self.quantity is not None else None

    def wealth(self, price: Decimal) -> Decimal | None:
        marked_value = self.marked_value(price)
        return marked_value + self.cash if marked_value is not None and self.cash is not None else None

    def unrealized(self, price: Decimal) -> Decimal | None:
        marked_value = self.marked_value(price)
        return marked_value - self.cost if marked_value is not None and self.cost is not None else None


FillState = Literal["ASSUMED_FILL", "UNFILLED", "FAILED_BEFORE_FILL"]
When = Literal["CURRENT", "FUTURE"]
Side = Literal["ADD", "REDUCE"]


@dataclass(frozen=True)
class TradeOutcome:
    state: str
    position: Position
    scenario_realized: Decimal | None = None


def apply_trade(
    position: Position,
    *,
    side: Side,
    quantity: Decimal,
    observed_price: Decimal,
    execution_price: Decimal,
    when: When,
    fill_state: FillState,
    available_cash_at_fill: Decimal | None = None,
) -> TradeOutcome:
    """Move only the scenario's position and cash after a feasible assumed fill."""
    _positive(quantity, "quantity")
    _positive(observed_price, "observed_price")
    _positive(execution_price, "execution_price")
    _nonnegative(available_cash_at_fill, "available_cash_at_fill")
    if side not in {"ADD", "REDUCE"} or when not in {"CURRENT", "FUTURE"}:
        raise ValueError("trade_scope")
    if fill_state not in {"ASSUMED_FILL", "UNFILLED", "FAILED_BEFORE_FILL"}:
        raise ValueError("fill_state")
    if when == "CURRENT" and (execution_price != observed_price or fill_state != "ASSUMED_FILL"):
        raise ValueError("current_comparison_requires_observed_price")
    if fill_state != "ASSUMED_FILL":
        return TradeOutcome(fill_state, position)
    if position.quantity is None:
        return TradeOutcome("POSITION_QUANTITY_UNKNOWN", position)

    amount = quantity * execution_price
    cash = available_cash_at_fill if when == "FUTURE" else position.cash
    if side == "ADD":
        if cash is None:
            return TradeOutcome("AVAILABLE_CASH_UNKNOWN", position)
        if amount > cash:
            return TradeOutcome("INSUFFICIENT_CASH", position)
        return TradeOutcome(fill_state, replace(
            position, quantity=position.quantity + quantity, cash=cash - amount,
            cost=position.cost + amount if position.cost is not None else None,
        ))

    if quantity > position.quantity:
        return TradeOutcome("REDUCTION_EXCEEDS_POSITION", position)
    sold_cost = None
    if position.cost is not None:
        sold_cost = position.cost if quantity == position.quantity else position.cost * quantity / position.quantity
    if cash is None:
        cash = position.cash
    return TradeOutcome(fill_state, replace(
        position, quantity=position.quantity - quantity,
        cash=cash + amount if cash is not None else None,
        cost=position.cost - sold_cost if sold_cost is not None else None,
    ), scenario_realized=amount - sold_cost if sold_cost is not None else None)


def compare_value(
    starting: Position, after: Position, *, observed_price: Decimal, comparison_price: Decimal
) -> dict[str, Decimal | None]:
    """Compare a scenario against the original capital at the same evaluation price X."""
    initial = starting.wealth(observed_price)
    evaluated = after.wealth(comparison_price)
    return {
        "starting_capital": initial,
        "evaluated_capital": evaluated,
        "change_from_start": evaluated - initial if evaluated is not None and initial is not None else None,
        "remaining_unrealized": after.unrealized(comparison_price),
        "historical_realized": starting.past_realized,
    }


def compare_exposure(
    starting: Position, after: Position, *, comparison_price: Decimal, scenario_realized: Decimal | None = None
) -> dict[str, Decimal | None]:
    """Compare remaining exposure and cost-basis P&L at the same price X."""
    remaining = after.unrealized(comparison_price)
    return {
        "evaluation_price": comparison_price,
        "hold_share_value": starting.marked_value(comparison_price),
        "scenario_share_value": after.marked_value(comparison_price),
        "hold_unrealized": starting.unrealized(comparison_price),
        "scenario_remaining_unrealized": remaining,
        "scenario_cost_basis_pnl": remaining + scenario_realized
        if remaining is not None and scenario_realized is not None else None,
    }


def break_even_comparison(
    position: Position, *, fill_price: Decimal, new_average_cost: Decimal | None
) -> dict[str, Decimal | None]:
    """Compare both required rises at A, the same hypothetical fill price."""
    _positive(fill_price, "fill_price")

    def rise(average):
        return max(Decimal(0), average / fill_price - 1) if average is not None else None

    return {
        "fill_price": fill_price,
        "existing_required_rise_ratio": rise(position.average_cost),
        "changed_required_rise_ratio": rise(new_average_cost),
    }


def add_path(
    position: Position, *, observed_price: Decimal, fill_price: Decimal,
    add_quantity: Decimal, invalidation: Decimal, target: Decimal | None = None,
) -> dict[str, Decimal | None]:
    """Evaluate the conditional branch that fills, independently of feasibility."""
    for name, value in (("observed_price", observed_price), ("fill_price", fill_price),
                        ("add_quantity", add_quantity), ("invalidation", invalidation)):
        _positive(value, name)
    _nonnegative(target, "target")
    quantity = position.quantity
    current_to_fill = quantity * (fill_price - observed_price) if quantity is not None else None
    fill_to_invalidation = (quantity + add_quantity) * (invalidation - fill_price) if quantity is not None else None
    new_cost = position.cost + add_quantity * fill_price if position.cost is not None else None
    return {
        "current_pnl": position.unrealized(observed_price),
        "current_to_fill": current_to_fill,
        "fill_to_invalidation": fill_to_invalidation,
        "current_forward_change": (current_to_fill + fill_to_invalidation
                                   if current_to_fill is not None else None),
        "total_pnl_at_invalidation": ((quantity + add_quantity) * invalidation - new_cost
                                      if quantity is not None and new_cost is not None else None),
        "new_average_cost": new_cost / (quantity + add_quantity) if quantity is not None and new_cost is not None else None,
        "incremental_cash": add_quantity * fill_price,
        "same_price_pnl_at_fill_before": position.unrealized(fill_price),
        "same_price_pnl_at_fill_after": (quantity + add_quantity) * fill_price - new_cost
                                        if quantity is not None and new_cost is not None else None,
        "hold_pnl_at_invalidation": position.unrealized(invalidation),
        "additional_rr": ((target - fill_price) / (fill_price - invalidation)
                          if target is not None and invalidation < fill_price < target else None),
    }
