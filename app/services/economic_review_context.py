"""Batch 3A: bounded, read-only diagnostics over existing owned operands."""
from decimal import Decimal, InvalidOperation, localcontext
import math

VERSION = 'ECONOMIC_REVIEW_CONTEXT_V1'
SCENARIO_GUIDANCE_VERSION = 'CONDITIONAL_SCENARIO_ASSUMPTIONS_V1'
B_GUIDANCE = """For economic_review_context V1, separately consider representative earnings,
forecast vintage, cyclicality, business changes, margins, cash conversion and capital
allocation. Use the same-period, same-security evidence, including the actual reported
EPS comparisons and segment/cash notes when present. A very low forward multiple may
reflect peak earnings rather than sustainable earning power. Do not synthesize normal
EPS from FY1, multiply a cumulative EPS into an annual estimate, assume a stable ROE,
or manufacture missing payout, discount or growth assumptions. If using the existing
FY1 payout or common-book ROE method, explain which observed economic evidence supports
each model assumption, how reinvestment could fund growth and why adverse evidence does
not invalidate the range. If evidence is insufficient, keep the reasoned nonproposal.
Owned quote multiples below are arithmetic reference only; not normalized multiples,
new facts, or evidence IDs. Do not infer equivalence of adjusted chart and economic
quote even if their numbers coincide. Never combine an economic boundary and chart RR
without an existing authorized price-basis comparison. Distinguish assumption-derived
ranges from historical reference and preferred entry; no new decision authority."""
B_CONDITIONAL_GUIDANCE = """For economic_review_context V1 with conditional scenario guidance, separately
consider representative earnings, forecast vintage, cyclicality, business changes,
margins, cash conversion and capital allocation. Use the supplied same-period,
same-security EPS comparisons and segment/cash evidence. A low forward multiple can
reflect peak earnings; do not replace FY1 with invented normalized EPS or annualize
cumulative EPS. Keep factual denominators separate from MODEL_ASSUMPTION parameters.
Future required return, growth, payout or ROE need not be observed facts. They may be
explicit conditional low/base/high assumptions when their economic mechanism, business
support, adverse evidence and invalidation can be explained. Do not require a complete
financial dataset, a historical multiple distribution, or an observed exact future
rate as a universal prerequisite. Explain the reinvestment or funding needed for the
assumed growth. Do not choose parameters merely to obtain a desired price, apply a
generic sector grid, or claim unsupported assumptions are facts. If the evidence cannot
support even a conditional mechanism, keep the reasoned nonproposal; an unexplained
target multiple remains ARBITRARY_SENSITIVITY. A proposal is optional, not a quota.
A missing or conflicting current quote restricts price comparison and any combination
with chart entry; it does not by itself invalidate an independently owned denominator
or a conditional value range. The backend owns calculation and B2 reviews usefulness.
Quote multiples are arithmetic reference, not new evidence. Equal chart/economic
numbers do not prove matching basis. Do not combine an economic boundary with chart RR
without the existing authorized basis comparison. No new decision authority."""
B2_GUIDANCE = """For economic review V1, distinguish a structurally sustainable earning base from
cyclical, unusual, or not-yet-realized earnings. Explain why the supported valuation
method and its assumptions fit or why it should be declined; a low FY1 multiple alone
is not a conclusion. Do not upgrade a missing denominator or choose a target multiple
just to obtain a price. Keep the current chart scenario, intervening role-unconfirmed
barriers, and hypothetical support-entry scenario distinct. Explain why the farther
eligible target is appropriate, the intermediate path and what would change it. A
nearer observed barrier is not automatically an ENTRY resistance. Do not invent a new
stop, target, ATR or price basis, or combine a different-session/adjustment quote with
chart entry. Deterministic presentation owns intermediate barrier sensitivity numbers;
do not repeat or invent those numbers in prose. economic_review_diagnostics contains
only eligible source-bound arithmetic and model-assumption sensitivity. When an implied
payout exceeds all estimated earnings under the chosen base return/growth assumption,
explain its limitation; the assumed required ROE is not observed ROE. Positive growth
with full payout requires a separate funding explanation. These checks are not vetoes,
new facts, or additional price targets. No automatic change in timing, holder
or action authority."""
B2_CONDITIONAL_GUIDANCE = """For conditional scenario guidance, assess an explained model assumption as an
assumption, without requiring it to be an observed future fact. Check the business
mechanism, adverse evidence, funding and invalidation; do not waive a missing factual
denominator. An independently useful conditional value range may be VALUE_RANGE_ONLY
when a preferred boundary or current-price comparison is unresolved. Quote conflicts
still prevent unsupported current-price conclusions or combining economic and technical
entry prices. A reasoned decline remains valid; do not force a proposal, a target price
or a BUY verdict. Explain the specific remaining limitation in complete sentences."""


def b_guidance_for(contexts):
    """New input marker opts into guidance; preserved requests retain their old text."""
    reviews = [context.get('valuation_method_inputs', {}).get('economic_review_context', {})
               for context in contexts.values()]
    supported = [review for review in reviews if review.get('version') == VERSION]
    if not supported:
        return None
    if any(review.get('scenario_guidance_version') == SCENARIO_GUIDANCE_VERSION for review in supported):
        return B_CONDITIONAL_GUIDANCE
    return B_GUIDANCE


def _positive(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        return None
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() and d > 0 else None


def _rounded(value):
    # A context-only diagnostic must never fail an otherwise qualified source
    # due to extreme magnitudes or JSON-inexpressible arithmetic.
    try:
        amount = float(value)
        return round(amount, 4) if math.isfinite(amount) else None
    except (ValueError, OverflowError):
        return None


def denominator_comparison_allowed(denominator):
    """Respect the existing owner's explicit source scope, without granting it.

    Legacy denominators have no source_context and retain their exact behavior.
    Provider-reported inputs require the new owner's positive comparison proof;
    a retrieval date or a numerical match is not a substitute for that proof.
    """
    context = denominator.get('source_context')
    if context is None:
        return denominator.get('origin') != 'PROVIDER_REPORTED_VALUE'
    return (isinstance(context, dict)
            and context.get('scenario_use') == 'CONDITIONAL_REVIEW'
            and context.get('comparison_eligible') is True)


def quote_diagnostics(subject, denominators, prices, chart):
    """Only arithmetic on matching, positive, method-owned completed quotes.

    The chart comparison is an observation, never evidence of equivalent basis.
    """
    rows = []
    for d in denominators:
        if d.get('subject') != subject or d.get('kind') not in ('FY1_EPS', 'REPORTED_EPS', 'BPS'):
            continue
        if (not d.get('observed_on') or d['observed_on'] > subject['assessment_date']
                or (d['kind'] == 'FY1_EPS') != (d.get('origin') == 'REPORTED_ESTIMATE')):
            continue
        denominator = _positive(d.get('value'))
        if denominator is None:
            continue
        quote = prices.get(d['ref_id']) or {}
        price = _positive(quote.get('value'))
        same_scope = quote.get('subject') == subject and quote.get('observed_on') == subject['completed_session']
        row = dict(denominator_ref=d['ref_id'], kind=d['kind'],
                   quote_state='CONFLICT' if same_scope and quote.get('status') == 'CONFLICT' else 'UNAVAILABLE',
                   chart_relationship='UNAVAILABLE', combined_price_authority=False)
        if (denominator_comparison_allowed(d)
                and quote.get('subject') == subject and quote.get('status') == 'QUALIFIED_COMPLETED_CLOSE'
                and quote.get('observed_on') == subject['completed_session'] and price is not None):
            with localcontext() as ctx:
                ctx.prec = 50
                row.update(quote_state='QUALIFIED_COMPLETED_CLOSE', quote_value=float(price),
                           arithmetic_multiple=_rounded(price/denominator))
            chart_price = _positive(chart.get('value'))
            if (chart_price is not None and chart.get('session') == subject['completed_session']
                    and chart.get('currency') == subject['currency']):
                row['chart_relationship'] = ('SAME_NUMBER_NOT_BASIS_PROOF' if chart_price == price
                                             else 'DIFFERENT_NUMERIC_PRICE_NOT_ALIGNED')
        rows.append(row)
    return rows


def trailing_eps_period(d):
    if d.get('kind') != 'REPORTED_EPS':
        return None
    source = d.get('source_context') or {}
    if (d.get('origin') == 'DERIVED_VERIFIED_VALUE' and source.get('provider') == 'official_filing'
            and source.get('official_reproof') is True and source.get('period_basis') == 'TTM'
            and d.get('period') and source.get('period_end') == d['period']):
        return 'TTM'
    if d.get('period') in ('PROVIDER_TTM', 'TTM'):
        return d['period']
    return None


def attach_reported_yield(diagnostics, denominators, *, include_filing_ttm=False):
    """Augment only the already subject/quote/role-filtered rows provided by the owner."""
    by_ref = {r['ref_id']: r for r in denominators}
    for row in diagnostics:
        d = by_ref.get(row['denominator_ref'])
        if (not d or row['quote_state'] != 'QUALIFIED_COMPLETED_CLOSE'
                or row.get('combined_price_authority') is not False
                or row['kind'] != 'REPORTED_EPS' or d['kind'] != row['kind']
                or (not include_filing_ttm and d.get('period') not in {'PROVIDER_TTM', 'TTM'})
                or not trailing_eps_period(d) or not denominator_comparison_allowed(d)):
            continue
        eps, close = _positive(d['value']), _positive(row.get('quote_value'))
        if eps and close:
            with localcontext() as ctx:
                ctx.prec = 50
                pct = _rounded(100 * eps / close)
            if pct is not None and pct > 0:
                row.update(reported_period=trailing_eps_period(d), reported_yield_pct=pct)


def barrier_sensitivity(scenario):
    """Fixed-stop sensitivity for a distinct, still unconfirmed intermediate obstacle.

    Caller must first validate all five operands against its exact chart registry.
    Never promotes a barrier to eligible resistance or changes the original scenario.
    """
    basis = scenario.get('possible_current_barrier_basis')
    if (not isinstance(basis, dict) or basis.get('timeframe') not in ('daily', 'weekly', 'monthly')
            or basis.get('role_basis') != 'ROLE_TRANSITION_UNCONFIRMED'):
        return None
    p, stop, target, low, high = map(_positive, (scenario.get('reference_price'),
        scenario.get('invalidation'), scenario.get('current_target'), basis.get('zone_low'), basis.get('zone_high')))
    if any(v is None for v in (p, stop, target, low, high)) or _positive(scenario.get('possible_current_barrier')) != low or not stop < p < low <= high < target:
        return None
    with localcontext() as ctx:
        ctx.prec = 50
        return dict(rr_low=(low-p)/(p-stop), rr_high=(high-p)/(p-stop),
                    timeframe=basis['timeframe'])


def rr_display(value):
    # The UI must not round a sub-two result into a qualifying signal.
    return '2배 미만(반올림 경계)' if value < 2 and f'{value:.2f}' == '2.00' else f'{value:.2f}배'


def assumption_diagnostics(candidate, quote):
    """Reverse check of the existing *base model assumption*, not a valuation model.

    P/E × (r−g) is the payout implied by the method's owned quote.
    g + P/B × (r−g) is the ROE implied by that quote. No inference when
    current quote is unavailable; no use of adjusted chart price.
    """
    assumptions = candidate.get('assumptions') or {}
    if assumptions.get('basis') != 'ECONOMIC_MECHANISM':
        return None
    base = (assumptions.get('scenarios') or {}).get('base') or {}
    if base.get('unit') != 'DECIMAL_FRACTION':
        return None
    method = candidate.get('method_id')
    denominator = candidate.get('denominator') or {}
    if method not in ('FY1_EPS_MULTIPLE', 'BOOK_VALUE_MULTIPLE') or not candidate.get('candidate_id'):
        return None
    try:
        r, g = (Decimal(str(base[k])) for k in ('required_return','sustainable_growth'))
        if not r.is_finite() or not g.is_finite() or not 0 < r < 1 or not -1 < g < r:
            return None
    except (KeyError, InvalidOperation, ValueError):
        return None
    row = dict(candidate_id=candidate['candidate_id'], denominator_ref=denominator['ref_id'],
               assumption_basis='BASE_MODEL_ASSUMPTION_ONLY', price_target_authority=False)
    if method == 'FY1_EPS_MULTIPLE':
        payout = _positive(base.get('payout_fraction'))
        if payout is None or payout > 1:
            return None
        row['growth_funding_question'] = ('FULL_PAYOUT_POSITIVE_GROWTH_REQUIRES_SEPARATE_SUPPORT'
                                          if payout == 1 and g > 0 else 'REINVESTMENT_SUPPORT_NOT_PROVEN')
    else:
        roe = _positive(base.get('sustainable_roe'))
        if roe is None or roe >= 1 or roe <= g:
            return None
    if (not denominator_comparison_allowed(denominator)
            or quote.get('denominator_ref') != denominator['ref_id']
            or quote.get('quote_state') != 'QUALIFIED_COMPLETED_CLOSE'):
        return row
    price, value = _positive(quote.get('quote_value')), _positive(denominator.get('value'))
    if price is None or value is None:
        return row
    with localcontext() as ctx:
        ctx.prec = 50
        multiple = price/value
        implied = multiple*(r-g) if method == 'FY1_EPS_MULTIPLE' else g+multiple*(r-g)
        output = _rounded(implied)
        if output is None:
            return row
        row.update(implied_parameter=('PAYOUT_FRACTION' if method == 'FY1_EPS_MULTIPLE' else 'ROE'),
                   implied_value=output, value_kind='DERIVED_FROM_FACT_AND_BASE_ASSUMPTION',
                   exceeds_one=(implied > 1))
    return row


def multiple_stress(candidate, quote):
    """Change in the same per-share input that would equate each case to the quote."""
    denominator = candidate['denominator']
    if (candidate['status'] != 'MODEL_METHOD_REVIEW_REQUIRED'
            or candidate['assumptions']['basis'] not in ('BUSINESS_JUDGMENT', 'COMPARABLE_MULTIPLES')
            or not denominator_comparison_allowed(denominator)
            or quote.get('denominator_ref') != denominator['ref_id']
            or quote.get('quote_state') != 'QUALIFIED_COMPLETED_CLOSE'):
        return None
    price = _positive(quote.get('quote_value'))
    if price is None:
        return None
    changes = {}
    with localcontext() as ctx:
        ctx.prec = 50
        for boundary in ('low', 'base', 'high'):
            # This diagnostic always measures change from the original EPS.
            # Dividing by a scaled price would silently move the reference point.
            if candidate['assumptions'].get('eps_factors'):
                original = _positive(denominator['value'])
                multiple = _positive(candidate['calculation']['applied_multiples'][boundary])
                if original is None or multiple is None:
                    return None
                amount = original * multiple
            else:
                amount = _positive(candidate['calculation']['prices'][boundary])
            if amount is None:
                return None
            delta = _rounded((price / amount - 1) * 100)
            if delta is None:
                return None
            changes[boundary] = delta
    return dict(candidate_id=candidate['candidate_id'], denominator_ref=denominator['ref_id'],
                fixed_multiple_change_pct=changes, price_target_authority=False,
                assumption_basis='FIXED_MODEL_MULTIPLE_VS_ECONOMIC_QUOTE_ONLY')
