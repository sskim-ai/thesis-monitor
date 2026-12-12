"""Display existing RR values without rounding a small positive value to zero.

Only the F01--F06 presentation opts in. No scenario, threshold, target or
invalidation calculation belongs here; old presentations keep their formatter.
"""
from decimal import Decimal


def precise_rr_display(value, *, boundary_label='2배 미만'):
    amount = Decimal(str(value))
    if not amount.is_finite():
        raise ValueError('rr_display_requires_finite_value')
    if 0 < amount < Decimal('0.01'):
        return '0.01배 미만'
    if Decimal('-0.01') < amount < 0:
        return '-0.01배 초과(음수)'
    # Preserve the owner's existing numeric formatting outside the narrow
    # zero/threshold boundaries, including float versus Decimal rounding.
    rendered = f'{value:.2f}'
    if amount < 2 and rendered == '2.00':
        return boundary_label
    return rendered + '배'
