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


# Compact prose is a separate, identifiable revision. Never edit this frozen
# revision in place: retained QC rebuilds the exact original request payload.
COMPACT_MARKET_PROMPT_REVISION_V1 = 'market-compact-v1'
COMPACT_MARKET_PROMPT_REVISION_V2 = 'market-compact-v2'
FRESH_MARKET_PROMPT_REVISION = 'market-compact-v3'
COMPACT_MARKET_PROMPT_REVISIONS = (COMPACT_MARKET_PROMPT_REVISION_V1,
                                   COMPACT_MARKET_PROMPT_REVISION_V2,
                                   FRESH_MARKET_PROMPT_REVISION)

COMPACT_MARKET_PROMPT_V1 = """
ROLE AND EVIDENCE
Provide independent, export-only MARKET analysis. The frozen packet is the sole source of factual observations; no tools or external data. Use general economic reasoning to explain plausible transmission, not to add external observations, forecasts, causal attributions or stock judgments. Respect dates, comparison, eligibility and scope. Absent, suppressed, lagging and unverified values are unknown, not zero, neutral or current direction; a coverage label never overrides a row denial.

PRICE, PARTICIPATION AND REGIME
Explain observed completed-session direction, divergence, leadership and counterweights using the full eligible index, sector, style and exact relative-pair evidence set; summarize material signals rather than listing every row. Separate absolute gains/losses from relative resilience and single-session rotation from durable leadership. Describe breadth within actual coverage: scoped KOSPI and KOSDAQ participation separately from their index direction, and US equal-weight, small-cap and sector prices as price proxies, never census or flows. Choose independently from schema-eligible regimes; BROAD_RISK_ON/OFF requires current index evidence and owner-eligible actual aggregate breadth, not necessarily an exchange-wide census. Where evidence is insufficient for regime, retain observed prices and explain material gaps; do not call uniform weakness mixed. Sparse macro alone does not establish leadership or broad direction. Set confidence from the evidence and its limitations.
In flows_or_participation, describe admitted dated market-level aggregate investor flows alongside index/breadth. These context-only refs do not establish direction, concentration, cause, investor expectations, stock attribution or forced zero-sum balances.

FINANCIAL CONDITIONS
In rates_or_macro_context explain material supportive and adverse channels, conflicts and an observable condition that would change the interpretation. Distinguish observation dates and publication lags, levels and verified changes versus the actual previous same-series observation; compare curve, nominal/real yield, inflation compensation and spread levels on compatible observation dates. Missing comparisons are unknown. A later publication cannot explain an earlier session without separate evidence. Distinguish policy-rate settings, government maturity measures and corporate credit; DTWEXBGS is broad USD, not DXY. Explain plausible financing cost, discount-rate/duration, credit, risk appetite, FX exposure and energy channels without assuming automatic stock effects or counting one risk as independent confirmations. If macro is absent, say what is missing, without obstructing price analysis.

OUTPUT AND SCOPES
Write concise, complete qualitative Korean in the four narrative fields, well below their schema caps. No numeric literals, dates, tenors, maturity codes, instrument names containing digits or quantities spelled out as a workaround. The backend renders typed facts with exact values, dates and instruments; do not quote non-prose-eligible previous levels or calculate new changes. Cite source refs only in structured arrays. supporting_refs and contradicting_refs must be distinct, representative and in eligible directional facts. Use macro_context_refs and night_context_refs only for genuinely described evidence in their authorized scopes; where a nonempty set is required, describe and cite genuine eligible material, not filler. Do not duplicate typed rows or expand authority. Return only requested JSON.
""".strip()

# V2 deliberately changes only the observation-status and financial-conditions
# prose. Freeze V1 and these substitutions for exact future replay.
_STATUS_V1 = ('Absent, suppressed, lagging and unverified values are unknown, not zero, neutral '
              'or current direction; a coverage label never overrides a row denial.')
_STATUS_V2 = ('Absent, suppressed or unverified values are unknown, not zero or neutral. An eligible '
              'verified earlier publication remains a dated observation, not evidence of current-session '
              'direction. A coverage label never overrides a row denial.')
_FINANCIAL_CONDITIONS_V1 = COMPACT_MARKET_PROMPT_V1.split('FINANCIAL CONDITIONS\n', 1)[1].split('\n\nOUTPUT AND SCOPES', 1)[0]
_FINANCIAL_CONDITIONS_V2 = (
    'In rates_or_macro_context retain material eligible observed levels and economically meaningful '
    'level relationships before caveats about changes. A missing comparable previous observation makes '
    'the change unknown, not the verified level. Distinguish policy-rate settings, government maturity '
    'measures and corporate credit; compare yield-curve, nominal/real yield, inflation compensation '
    'and matched-maturity credit levels qualitatively only on compatible dates and bases. If comparison '
    'is incompatible, keep the known dated component levels distinct without inferring their relationship. '
    'Distinguish these levels from verified changes versus actual previous same-series observations; keep '
    'publication lags and observation dates distinct from the equity session. A later publication cannot '
    'explain an earlier session without separate evidence. DTWEXBGS is broad USD, not DXY. Explain material '
    'supportive and adverse financing cost, discount-rate/duration, credit, risk appetite, FX exposure '
    'and energy channels, conflicts and an observable condition that would change the interpretation; '
    'no automatic stock effects or counting one risk as independent confirmations. Prioritize material '
    'signals, not every available row; if macro is absent, say what is missing without obstructing price analysis.'
)

COMPACT_MARKET_PROMPT_V2 = COMPACT_MARKET_PROMPT_V1.replace(_STATUS_V1, _STATUS_V2).replace(
    _FINANCIAL_CONDITIONS_V1, _FINANCIAL_CONDITIONS_V2)

# V3 fixes a scope collision, not fact eligibility. A macro ref can be denied
# for directional use in the parity matrix while admitted by the separate macro
# owner as a dated observation. Retain the exact old prompt for sealed replay.
_STATUS_V3 = (
    'The facts, request_eligible_refs, suppressed_refs and parity_matrix.eligible govern '
    'directional-evidence eligibility. A verified level in macro_context is known at its observation '
    'date even if its ref is in suppressed_refs, not evidence of current-session direction. '
    'Apply the same scope distinction to admitted aggregate-flow and night context; context does '
    'not promote denied directional refs or authorize stock attribution. Absent, source-denied '
    'or unverified values within the relevant scope are unknown, not zero or neutral. A coverage '
    'label never overrides a row denial in that scope.'
)

COMPACT_MARKET_PROMPT = COMPACT_MARKET_PROMPT_V2.replace(_STATUS_V2, _STATUS_V3)

COMPACT_NIGHT_EXCLUSION = """
Korean night futures are excluded: omit them from every narrative field, with no inference from them. The backend adds its exclusion/unavailable notice; other eligible evidence stays usable.
""".strip()

COMPACT_NIGHT_COMMON = """
Admitted completed_kr_night_context is dated Korean overnight fixed-contract evidence, not a current US futures quote. Use only supplied comparison when comparison_verified is true; otherwise the change is unknown. Partial/in-progress week or month references cannot establish a completed trend. Never use this context as breadth, regime, stock or directional citation evidence. For observations or period references described in rates_or_macro_context, list their fact_ref in night_context_refs.
""".strip()

COMPACT_NIGHT_KIS = """
For KIS observations use the supplied reference_session and reference_date: DAY means the same contract's preceding day close, NIGHT its preceding completed overnight close. period_only gives partial weekly/monthly references without a confirmed daily close.
""".strip()

COMPACT_NIGHT_LEGACY = """
For completed overnight observations compare only the supplied verified day-session reference.
""".strip()


def _compact_market_prompt(context, *, kis_night_policy, revision):
    if revision == COMPACT_MARKET_PROMPT_REVISION_V1:
        prompt = COMPACT_MARKET_PROMPT_V1
    elif revision == COMPACT_MARKET_PROMPT_REVISION_V2:
        prompt = COMPACT_MARKET_PROMPT_V2
    elif revision == FRESH_MARKET_PROMPT_REVISION:
        prompt = COMPACT_MARKET_PROMPT
    else:
        raise ValueError('qc_resume_market_prompt_revision_unknown')
    night = context.get('completed_kr_night_context')
    excluded = (context.get('korean_night_futures') or {}).get('economic_use') is False
    if excluded:
        return prompt + '\n\n' + COMPACT_NIGHT_EXCLUSION
    if not night:
        return prompt
    comparison = (COMPACT_NIGHT_KIS if night.get('kis_night_policy') == kis_night_policy
                  else COMPACT_NIGHT_LEGACY)
    return prompt + '\n\n' + COMPACT_NIGHT_COMMON + '\n' + comparison


def fresh_market_prompt(context, *, kis_night_policy):
    return _compact_market_prompt(context, kis_night_policy=kis_night_policy,
                                  revision=FRESH_MARKET_PROMPT_REVISION)


def compose_market_prompt(legacy_prompt, context, *, kis_night_policy, retained_v1=None,
                          retained_revision=None):
    """Fresh MARKET uses compact guidance; recognized retained branches are exact."""
    if retained_revision is not None:
        if retained_revision not in COMPACT_MARKET_PROMPT_REVISIONS or retained_v1 is not False:
            raise ValueError('qc_resume_market_prompt_revision_unknown')
        return _compact_market_prompt(context, kis_night_policy=kis_night_policy,
                                      revision=retained_revision)
    if retained_v1 is None:
        return fresh_market_prompt(context, kis_night_policy=kis_night_policy)
    if type(retained_v1) is not bool:
        raise ValueError('qc_resume_market_prompt_revision_unknown')
    return legacy_prompt + '\n' + prompt_guidance(retained_v1=retained_v1)


def retained_market_prompt_revision(prose, context, *, kis_night_policy):
    """Recognize exact compact preambles or either preexisting legacy suffix.

    Historical suffix checks only select the legacy reconstruction. The downstream
    retained replay still rejects any difference in the entire request payload.
    """
    for revision in COMPACT_MARKET_PROMPT_REVISIONS:
        if prose == _compact_market_prompt(context, kis_night_policy=kis_night_policy,
                                           revision=revision):
            return revision
    if prose.endswith(MARKET_EVIDENCE_GUIDANCE):
        return 'legacy-v1'
    if prose.endswith(MARKET_EVIDENCE_GUIDANCE + '\n' + MACRO_TIMING_GUIDANCE):
        return 'legacy-v2'
    return None
