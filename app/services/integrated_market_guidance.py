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


def prompt_guidance():
    return MARKET_EVIDENCE_GUIDANCE
