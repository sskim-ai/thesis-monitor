"""Opt-in explanation guidance for new common monitoring/research requests.

This module neither judges an action nor widens source permissions. The marker
is written at a new request boundary; preserved inputs keep their original
prompt. Text inside filings or private interpretations cannot opt in a request.
"""

from collections.abc import Mapping


VERSION = 'decision-comparison-v1'
MARKER = 'decision_comparison_version'

B2_GUIDANCE = """Separate evidence that the current price is expensive relative to a supported
earnings/value basis from insufficient evidence that the price is justified.
Missing support is not proof of overvaluation, business deterioration or safety;
keep the existing usable-metric and economic-state rules. Explain which judgment
your evidence supports, the strongest counterpoint and what would change it.
If an economic WAIT is appropriate, identify a supplied price condition or a
specific observable operating, cash or funding condition for reassessment.
Do not invent a numerical threshold or promise a BUY when that condition occurs.
Preserve FY1's actual fiscal period and estimate vintage; the source label alone
does not mean the next calendar year, next twelve months or current consensus.
An adequate conditional method can be useful independently. Cross-check with
other relevant supplied evidence where available, without requiring every method,
a precise fair value or complete financial data. Preserve reasoned nonproposal
when the economic mechanism remains unsupported; arbitrary multiple sensitivity
is not a target price. Use the existing reason fields and length limits without
repeating a full accounting checklist. Do not change frozen Overall or the
fundamental Holder axis, technical prices, action authority or evidence scope."""

FINANCIAL_BRIDGE_GUIDANCE = """Where relevant supplied profit and cash observations differ materially, trace
the supported links from operating profit through non-operating items, pre-tax
profit and tax to net profit and common-share attributable earnings. Match
entity, consolidated/separate scope, duration, currency and units first. A segment
profit subtotal is not automatically consolidated operating profit. Identify
missing links rather than calculating an unexplained residual, assuming zero,
or inventing a tax benefit or normalized EPS. A signed tax reconciliation item
alone establishes neither its recurring nature nor the cause of a tax gain.
Separate that profit bridge from noncash adjustments, working-capital effects
and actual tax/interest cash flows. Partial tables remain partial. An OCF/net
income ratio alone does not prove weak operating cash conversion; an inventory
cash outflow alone does not prove obsolete stock or weaker demand. Explain the
available operating evidence and the unresolved alternatives. Assess investment
funding with supplied cash, debt maturities, remaining commitments and expected
returns; distinguish growth and maintenance investment when evidenced. Total
capex exceeding OCF is not by itself financial distress or a negative score.
Use only relevant issuer mechanisms; do not force an industrial cash bridge onto
an insurer. No new figures, evidence claims, denominators or decision gates."""

B_GUIDANCE = """Keep realized business improvement, its recurrence and its reward at the
current price separate. Consider an evidenced conditional valuation method and
its adverse evidence independently of unavailable methods. Explain the operating
and funding mechanism behind assumptions and the specific remaining uncertainty;
do not require observed future rates or every financial field. Preserve actual
fiscal periods and estimate dates. Do not infer overvaluation merely from a
missing value range or a negative conclusion merely from one cash-flow ratio.
Do not change the fundamental Holder contract: price or technical evidence alone
cannot create its REDUCE state. Private conditional position choices are handled
separately and must not overwrite the company's frozen fundamental judgment."""


def _marked(value):
    return isinstance(value, Mapping) and value.get(MARKER) == VERSION


def _has_marked_context(contexts):
    """Accept an owned context or a one-level ticker map, never embedded text."""
    if not isinstance(contexts, Mapping):
        return False
    if _marked(contexts):
        return True
    return any(_marked(context) for context in contexts.values())


def b2_guidance_for(model_input):
    """A B2 model input must carry its own exact opt-in marker."""
    return B2_GUIDANCE if _marked(model_input) else ''


def financial_guidance_for(contexts):
    """For newly marked source contexts carrying the relevant observations."""
    return FINANCIAL_BRIDGE_GUIDANCE if _has_marked_context(contexts) else ''


def b_guidance_for(contexts):
    """For newly marked Pass B contexts; does not alter a response schema."""
    return B_GUIDANCE if _has_marked_context(contexts) else ''
