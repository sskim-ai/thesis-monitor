"""Fresh integrated MARKET prose guidance; evidence authority stays unchanged."""


MARKET_EVIDENCE_GUIDANCE = """
For this integrated MARKET judgment, explain what the eligible evidence establishes
before naming the dimensions it cannot establish. In breadth_state, distinguish the
observed direction of completed-session index and sector prices from the unobserved
exchange-wide advancing/declining-stock census. Missing census or cash-flow data does
not make available index, sector, relative-return or dated macro evidence unknown.
Describe observed price weakness, strength or divergence at its actual coverage level.

Choose the regime independently from the existing schema's eligible values; no regime
is prescribed. Missing actual breadth still prohibits a BROAD_RISK_ON or BROAD_RISK_OFF
verdict. If DATA_INSUFFICIENT is appropriate, identify the unavailable dimension while
retaining the useful observed price assessment. Do not call uniform observed weakness
a mixed price move merely to fit a regime label. Price proxies never become actual
breadth or investor flows, and relative resilience during a decline is not an inflow,
an absolute gain or proof of lasting leadership.

Explain the most material supportive and adverse macro channels together when both
are supported, preserving each observation's date and the existing numeric-free prose
rule. A rates change, a credit-spread change and an index move are not automatically
independent confirmations or a causal chain. Keep unavailable changes unknown, exact
references in their existing scopes, and all MARKET conclusions export-only.
""".strip()


# Keep the exact P0-P3 text available for a retained MARKET prefix; it is
# never the default for a new model call.
MACRO_TIMING_GUIDANCE = """
Separate completed-session price observations from the latest available published
macro observations. They may have different observation dates and publication lags.
When comparing nominal or real yields, credit spreads, the dollar, energy or FX,
identify whether the observations are contemporaneous or from different dates.
If dates or comparable previous observations are missing, state that limitation;
do not imply the macro series moved during the equity session. Preserve the
numeric-free prose rule: the backend displays exact dates and values.
Describe plausible transmission through financing costs, discount rates, credit
risk or exposure-dependent earnings as context, not as an established cause of
the observed stock or index move. A later publication cannot explain an earlier
session without separate evidence. When supportive and adverse channels coexist,
explain the conflict and what would change the interpretation. Keep eligible price
weakness or strength distinct from unobserved exchange-wide breadth and cash flows.
Do not add evidence, force citations, change the regime rules or expand the
export-only authority of MARKET.
""".strip()


def prompt_guidance(*, retained_v1=False):
    if retained_v1:
        return MARKET_EVIDENCE_GUIDANCE
    return MARKET_EVIDENCE_GUIDANCE + '\n' + MACRO_TIMING_GUIDANCE
