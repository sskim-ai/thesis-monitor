"""Opt-in explanation guidance for new common monitoring/research requests.

This module neither judges an action nor widens source permissions. The marker
is written at a new request boundary; preserved inputs keep their original
prompt. Text inside filings or private interpretations cannot opt in a request.
"""

from collections.abc import Mapping


LEGACY_VERSION = 'decision-comparison-v1'
VERSION = 'decision-comparison-v2'
MARKER = 'decision_comparison_version'

# These v1 texts are frozen: stored requests must reconstruct their own prompt.
B2_GUIDANCE_V1 = """Separate evidence that the current price is expensive relative to a supported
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

FINANCIAL_BRIDGE_GUIDANCE_V1 = """Where relevant supplied profit and cash observations differ materially, trace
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

B_GUIDANCE_V1 = """Keep realized business improvement, its recurrence and its reward at the
current price separate. Consider an evidenced conditional valuation method and
its adverse evidence independently of unavailable methods. Explain the operating
and funding mechanism behind assumptions and the specific remaining uncertainty;
do not require observed future rates or every financial field. Preserve actual
fiscal periods and estimate dates. Do not infer overvaluation merely from a
missing value range or a negative conclusion merely from one cash-flow ratio.
Do not change the fundamental Holder contract: price or technical evidence alone
cannot create its REDUCE state. Private conditional position choices are handled
separately and must not overwrite the company's frozen fundamental judgment."""


B2_GUIDANCE = """Separate supported overvaluation from insufficient support that today's price
is justified; missing support proves neither deterioration nor safety. Explain
why usable current multiples can inform a stance while assumptions for a numeric
value range remain insufficient. Include the strongest counterpoint. For WAIT,
link a supplied price or specific operating, cash or funding condition to what
would need reassessment; invent no threshold or promise of a future BUY.
Keep FY1's actual fiscal period, estimate vintage and normalization assumptions.
It is not automatically next year, next twelve months or current consensus. When
FY1 and current multiples differ greatly, explain those bases; an EPS with an
unknown period cannot establish realized earnings growth by division.
Consider supported ranges for uncertain future assumptions; future variables
need not already be observed. One appropriate conditional method, including
VALUE_RANGE_ONLY, can be useful; cross-check relevant supplied evidence when
available without requiring every method or complete financial data. If no
range is supportable, identify the actual missing link in representative earnings,
profitability, reinvestment or required return and its reassessment condition.
Preserve justified nonproposal; arbitrary multiple sensitivity is not a target
price and no value-range or action quota applies. Use complete concise Korean
reasons within existing limits, not repeated accounting checklists. Do not change
frozen Overall, the fundamental Holder axis, technical prices, action authority,
usable-metric rules, economic-state rules or evidence scope."""

FINANCIAL_BRIDGE_GUIDANCE = """When supplied profit and cash observations materially differ, trace supported
links from operating profit through non-operating items, pre-tax profit and tax
to net profit and common-share attributable earnings. Match entity, consolidation
scope, duration, currency and units first. A segment subtotal is not consolidated
operating profit. Identify missing links; do not invent residual explanations,
zeroes, tax benefits or normalized EPS. A signed tax adjustment alone establishes
neither recurrence nor the cause of a gain. Separate this profit bridge from
noncash adjustments, working capital and actual cash taxes/interest; partial
tables remain partial. OCF/net income alone does not prove weak cash conversion,
nor does inventory cash outflow alone prove obsolescence or weaker demand.
Compare supplied cash balances at their as-of dates with period cash flows and
the stated investment outlays; a balance is not a period flow. Identify supported
funding buffers and unresolved restrictions, debt maturities, remaining commitments
or recovery schedules. Do not infer cash runway by dividing cash by cumulative
outflow, or assume all cash is freely deployable. Distinguish growth/maintenance
investment when evidenced and relate funding to expected returns; total capex
above OCF alone is neither distress nor a negative score. For insurers, use
relevant capital, reserve and distribution constraints rather than an industrial
cash bridge. Add no figures, evidence claims, denominators or decision gates."""

B_GUIDANCE = """Separate realized improvement, recurrence and reward at today's price. Link
usable current valuation evidence to any missing assumption needed for a numeric
value scenario. Consider supported ranges for uncertain future earnings,
profitability, reinvestment and required return; future variables need not already
be observed. A single appropriate conditional method or VALUE_RANGE_ONLY can be
useful; cross-check available evidence without requiring every method or field.
Preserve FY1's actual fiscal period and estimate vintage; explain normalization
when it drives a low multiple. Do not divide by an EPS of unknown duration and
call the result realized growth. Missing ranges alone do not prove overvaluation.
For each method not proposed, explain one or two actual constraints and a specific
reassessment condition in two or three complete, short Korean sentences, well
within the existing field limit. Distinguish unavailable current denominators,
method unsuitability and insufficient support for assumption ranges. Name the
blocked economic link; do not repeat a full accounting checklist or invent a
conclusion to fill space. Nonproposal remains valid; no numeric-price quota applies.
Keep the fundamental Holder contract: price or technical evidence alone cannot
create REDUCE. General conditional holding and partial-reduction alternatives
may be compared without personal data; personal suitability, quantities and
concentration require actual supplied information. Private choices must not
overwrite the company's frozen fundamental judgment."""

_GUIDANCE_BY_VERSION = {
    LEGACY_VERSION: (B2_GUIDANCE_V1, FINANCIAL_BRIDGE_GUIDANCE_V1, B_GUIDANCE_V1),
    VERSION: (B2_GUIDANCE, FINANCIAL_BRIDGE_GUIDANCE, B_GUIDANCE),
}


def _version(value):
    if not isinstance(value, Mapping):
        return None
    version = value.get(MARKER)
    return version if isinstance(version, str) and version in _GUIDANCE_BY_VERSION else None


def _context_version(contexts):
    """Accept an owned context or a one-level ticker map, never embedded text."""
    if not isinstance(contexts, Mapping):
        return None
    if version := _version(contexts):
        return version
    versions = {_version(context) for context in contexts.values()} - {None}
    # Fresh batches have one version. Never silently upgrade a mixed archive.
    return next(iter(versions)) if len(versions) == 1 else None


def _guidance(version, index):
    return _GUIDANCE_BY_VERSION[version][index] if version is not None else ''


def b2_guidance_for(model_input):
    """A B2 model input must carry its own exact opt-in marker."""
    return _guidance(_version(model_input), 0)


def financial_guidance_for(contexts):
    """For newly marked source contexts carrying the relevant observations."""
    return _guidance(_context_version(contexts), 1)


def b_guidance_for(contexts):
    """For newly marked Pass B contexts; does not alter a response schema."""
    return _guidance(_context_version(contexts), 2)
