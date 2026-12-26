"""Optional raw completed-session comparison reference for the opening view.

Use the already accepted regular snapshot, never change its Summary or promote
an unadjusted close to the adjusted technical chart basis.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from app.services.market_session import preceding_exchange_session_date
from app.services.new_buyer_base_contract import number


@dataclass(frozen=True)
class RegularCloseReference:
    ticker: str
    security_id: str
    currency: str
    session: date
    value: Decimal
    snapshot_sha256: str
    state_receipt_sha256: str
    projection_sha256: str
    source_receipt_sha256: str

    def report(self):
        return dict(basis='regular_close', scope='RAW_PRICE_DIFFERENCE_ONLY',
            session=self.session.isoformat(), value=float(self.value),
            source='kiwoom:usa20590', snapshot_sha256=self.snapshot_sha256,
            state_receipt_sha256=self.state_receipt_sha256,
            projection_sha256=self.projection_sha256,
            source_receipt_sha256=self.source_receipt_sha256,
            corporate_action_conversion='UNPROVEN')


def _eligible_quote(row, quote):
    pre = row.get('preopen') or {}
    if not isinstance(pre, dict):
        return False
    security = pre.get('security') or {}
    if not isinstance(security, dict) or not isinstance(quote, dict):
        return False
    return (row.get('status') == 'COMPLETE' and pre.get('market') == 'us'
            and pre.get('price_basis') == 'adjusted_close'
            and security.get('ticker') == row.get('ticker')
            and security.get('canonical_security_id') == pre.get('security_id')
            and quote.get('market') == 'us'
            and quote.get('evidence_class') == 'PROVIDER_LIVE'
            and quote.get('observation_only') is not True
            and quote.get('share_basis_comparable') is True
            and quote.get('security_id') == pre.get('security_id')
            and quote.get('currency') == pre.get('currency') == 'USD'
            and quote.get('adjustment_basis') == 'unadjusted')


def _reference(stock, row, *, session, cutoff, source_generation, snapshot_sha256):
    pre = row['preopen']
    security = pre['security']
    exchange = {'NASDAQ': 'ND', 'NYSE': 'NY', 'AMEX': 'NA'}.get(security.get('exchange'))
    if (not exchange or stock.get('ticker') != row['ticker']
            or pre.get('close_session') != session.isoformat()):
        return None
    from app.services.preopen_kis_rest import _share_basis_comparable
    if not _share_basis_comparable(security):
        return None
    from app.services.completed_price_state import CurrentPriceState
    state = CurrentPriceState.model_validate(stock['current_price_state'])
    owner = state.numeric_owner
    if (state.state != 'AVAILABLE' or owner is None
            or state.provider_result != 'ACQUIRED_SUCCESS_BODY'
            or state.observation_time > cutoff or state.target_session != session
            or state.ticker != row['ticker'] or state.security_id != pre['security_id']
            or state.source_generation != source_generation
            or state.raw_sha256 not in owner.raw_sha256
            or not state.raw_sha256 or owner.market != 'us' or owner.exchange != exchange
            or owner.currency != pre['currency'] or owner.adjustment_basis != 'regular_close'
            or owner.supplement_generation_id != source_generation
            or owner.technical_compatibility.get('raw_price_display_allowed') is not True):
        return None
    value = number(owner.current_price)
    if value is None or value <= 0:
        return None
    return RegularCloseReference(state.ticker, state.security_id, owner.currency, session,
        value, snapshot_sha256, state.receipt_sha256, owner.projection_sha256,
        owner.source_receipt_sha256)


def regular_close_references(base, *, window, rows, quotes, cutoff):
    """Derive independent price references only for real, eligible observations.

    A missing or malformed optional snapshot/owner limits comparison; it does
    not invalidate the ordinary briefing. The source snapshot reader validates
    the original pin, child binding, cohort and generation. Read it at most once.
    """
    pending = [row for row in rows if _eligible_quote(row, quotes.get(row['ticker']))]
    if (not pending or not base.is_current or base.session != window.base_session
            or preceding_exchange_session_date('XNYS', window.opening_session) != base.session):
        return {}
    try:
        snapshot = base.source_snapshot()
        prepared = snapshot['collection']['monitoring_input']['prepared']
        pin = base.snapshot_pin
        # Only use an owner already present in the accepted source generation
        # and available by the base's own accepted cutoff.
        accepted_cutoff = min(cutoff, base.cutoff)
    except (AttributeError, KeyError, TypeError, ValueError, OSError, OverflowError):
        return {}
    refs = {}
    for row in pending:
        try:
            stock, = prepared[row['ticker']]['view']['packet']['stocks']
            ref = _reference(stock, row, session=base.session, cutoff=accepted_cutoff,
                             source_generation=base.source_generation_id, snapshot_sha256=pin)
            if ref is not None:
                refs[row['ticker']] = ref
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            # Missing/denied owner is subject-local, never a fabricated zero.
            continue
    return refs
