"""Closed B2 v2 valuation judgments and independent backend timing, offline only."""
from copy import deepcopy
import re

from app.services import new_buyer_base_contract as v1
from app.services import new_buyer_v2_policy as policy
from app.services.price_expectation_business_context import (
    FIELD as PRICE_EXPECTATION_BUSINESS_CONTEXT_FIELD,
    VERSION as PRICE_EXPECTATION_BUSINESS_CONTEXT_VERSION,
    PROMPT_SUFFIX as PRICE_EXPECTATION_BUSINESS_CONTEXT_PROMPT_SUFFIX,
)
from scripts.kis_eps_wire_calibration import digest

CONTRACT = 'newbuyer-qualified-valuation-context-v2'
PROMPT_VERSION = 'newbuyer-b2-v2-qualified-multiple-context-v2'
SCHEMA_VERSION = 'newbuyer-b2-v2-closed-output-v1'
BUSINESS_METHOD_PROMPT_SUFFIX = '-business-method-link-v1'
DART_CONTRACT_CLAUSES_SUFFIX = '-dart-contract-clauses-v2'
QUALITY_CONTEXT_PROMPT_SUFFIX = '-business-quality-v2'
ECONOMIC_REASON_SUFFIX = '-economic-reason-v2'
METHOD_REVIEW_PROSE_SUFFIX = '-complete-method-reason-v1'
METHOD_REASON_FORMAT = '''Write 1-2 complete Korean sentences, aiming for 100-180 characters
within the existing 240-character maximum. Give the decisive economic reason
for using or declining this method and its most material condition. Keep the
method's evidence and source limits separate from other methods. Do not repeat
the full business analysis or all inputs. Rewrite and shorten whole sentences;
never cut a word or sentence to fill the limit.'''
SCENARIO_REASON_FORMAT = '''Write 2-3 complete Korean sentences, aiming for 160-240 characters
within the existing 320-character maximum. State why the supplied scenario is
selected or declined and the main counterevidence or condition. If there are no
candidates, distinguish unavailable inputs from B's decision not to propose a
method. Do not list every metric or repeat economic_reason. Rewrite and shorten
whole sentences; never cut a word or sentence to fill the limit.'''
ECONOMIC_REASON_FORMAT = '''Write economic_reason as 3-4 complete Korean sentences, aiming for
350-450 characters within its 600-character maximum; shorter is fine. State the
current valuation judgment and NewBuyer stance first. Support them with the most
material operating driver and its effect on earnings, cash or per-share value,
then the strongest evidenced counterpoint and the condition that would change
the economic judgment. Keep issuer attribution and period scope where material.
Put method-by-method assumptions and limitations in the existing method review
fields, not a second inventory in economic_reason. Use only supplied evidence;
do not fill a missing driver or condition with invented facts. Prioritize a
complete conclusion over covering every accounting caveat. Rewrite and shorten
whole sentences before returning; never cut a sentence to meet the limit.'''
PROMPT = '''Judge only the NewBuyer fundamental/valuation attractiveness in this frozen shadow request.
Use only the provided qualified usable valuation facts. SUPPORTIVE, NEUTRAL and
BURDENSOME are economic MODEL_JUDGED interpretations, not source facts.
EVALUABLE requires exactly one of those states: UNRESOLVED is not permitted.
No universal fair-value threshold or target price is required for contextual
judgment; do not invent thresholds, target prices, fair-value ranges or numbers.
Only the backend ALL_RELEVANT_METRICS_UNUSABLE composite proof permits UNRESOLVED.
Qualified PER, PBR and forward PE are actual valuation inputs; none requires a
separate asset-relevance authorization. A low PBR alone does not establish
cheapness or attractiveness. Support from PBR needs supplied business, asset
quality, profitability/ROE or financial context that makes book value meaningful.
Do not invent those observations. A usable multiple with limited economic
inference remains usable: choose NEUTRAL when the supplied context supports
neither a favorable nor an unfavorable valuation judgment, not UNRESOLVED.
Unavailable/blocked metrics must not be reconstructed, even if another metric
is usable. No implied-EPS reverse calculation, ADR/home-security transfer,
invented currency/share conversion or multiple-to-earnings-growth inference.
Legacy confidence/quality prose is intentionally absent. Do not recreate it or
launder generic uncertainty into valuation evidence. Business context is not a
valuation fact. Select exact valuation refs and business-context refs separately.
Current typed blocker states have only their explicit capability role: metric
denials affect those exact metrics; business quality affects only linked business
gate support; only explicit current confidence-veto refs permit that veto.
Active material risk requires AVOID regardless of valuation or timing.
SUPPORTIVE with an eligible business gate and no active risk or authorized veto
requires fundamental ATTRACTIVE. Timing WAIT_FOR_ZONE or UNRESOLVED does not
erase that stance. Carry the exact backend timing unchanged as a separate axis.
An ATTRACTIVE stance is not a buy-now instruction. Never substitute chart zones
for fair value. Core, Pass A, Overall, directional score and Holder are frozen.
US FY1 may be USER_AUTHORIZED_PRODUCT_POLICY, not a Finnhub field definition.
KIS FY1 is dated house research, not consensus or NTM. Preserve source caveats.
Return only the closed schema. No free prose or newly calculated source facts.
This request is default-OFF shadow with no persistence or delivery authority.'''

NATIVE_TECHNICAL_PROMPT = '''Also provide technical_assessment from native_technical_context as an independent
entry-context interpretation. SUPPORTIVE, MIXED, ADVERSE and INSUFFICIENT are model
interpretations, not source facts or changes to fundamental attractiveness.
Use the supplied provider fields, formula semantics, timeframes and bar dates.
Do not recalculate indicators, replace their formulas, invent universal thresholds
or treat unavailable values as zero. Short history alone does not invalidate the
other supplied values. Cite the exact supplied native evidence_refs you actually
used; explain agreement, conflict or limitations in a short Korean qualitative
reason. INSUFFICIENT must describe a material interpretive gap, not boilerplate
scarcity merely because a long-window field is missing. Do not repeat numeric
values or create new numeric facts in the reason; exact indicator names such as
RSI14 and MA144 are permitted. No tools or additional source requests.
Keep timing_context's selected zone, price relation and evidence unchanged.
Technical weakness may require entry confirmation, but cannot overturn fundamental
ATTRACTIVE, business direction, Holder or the valuation judgment. This assessment
is neither fair value nor a standalone buy instruction. Its short reason is the
only additional prose field; return the closed schema.'''


C60_TECHNICAL_PROMPT = """Use a concise Korean synthesis of the useful supplied families and time horizons.
The optional change field describes recent movement (IMPROVING, DETERIORATING, STABLE,
UNCLEAR), independently of the four technical states. Omit it or use UNCLEAR if the
observations do not resolve direction; ADVERSE can be improving and SUPPORTIVE deteriorating.
Recognize early recovery within a mixed or weak longer-term trend; do not require full
bullish alignment. A favorable price/RR alone does not prove recovery or a sound structure.
Explain material conflicting evidence, not a checklist or a majority count. Use qualitative
language and exact source refs; do not invent numeric observations. Technical analysis never
changes the frozen economics, selected candidate, or backend price relation."""


def c60_technical_input(model_input):
    return model_input.get('native_technical_context', {}).get('comparison_version') == 1


def _economic_reason_v2(model_input):
    return (model_input.get('step2_quality_version') == 1
            and ECONOMIC_REASON_SUFFIX in model_input.get('prompt_version', '')
            and ECONOMIC_REASON_SUFFIX in model_input.get('schema_version', ''))


def _complete_method_reason(model_input):
    return (model_input.get('step2_quality_version') == 1
            and METHOD_REVIEW_PROSE_SUFFIX in model_input.get('prompt_version', '')
            and METHOD_REVIEW_PROSE_SUFFIX in model_input.get('schema_version', ''))


def _current_only_prompt(prompt):
    # Exact opt-in substitutions remove old method-stage instructions from
    # the new request only. Unmarked frozen prompts remain byte identical.
    substitutions = {
        ('If historical candidates are selectable but none is chosen, explain the\n'
         'economic reason in economic_reason. If none is selectable, do not repeat\n'
         'backend source-availability or selection-restriction notices.'):
        ('Explain the economic merits and counterevidence of the current price.\n'
         'Keep a supported conditional value range when useful; do not repeat\n'
         'backend source-availability notices.'),
        ('Separate the current price judgment, any adopted historical scenario and the condition that\n'
         'would change the economic action.'):
        ('Separate the current price judgment, any adopted independent value scenario and the condition that\n'
         'would change the economic action.'),
        'current-price comparability or historical coverage is missing.':
        'current-price comparability is missing.',
        'Review valuation_method_catalog independently of historical ranges.':
        'Review the supplied independent valuation_method_catalog.',
        ('counterargument and, where selection is allowed but no historical candidate is chosen,\n'
         'explain the specific representative-earnings, method, or price-basis limitation in\n'
         'economic_reason. No obligation to select a candidate.'):
        ('counterargument and the specific representative-earnings, method, or price-basis\n'
         'limitation in economic_reason. No obligation to select a candidate.'),
    }
    for original, replacement in substitutions.items():
        prompt = prompt.replace(original, replacement)
    return prompt


def prompt_for(model_input):
    prompt = PROMPT
    from app.services.integrated_valuation_policy import history_enabled
    use_history = history_enabled(model_input)
    from app.services.business_quality_guidance import filing_coverage_guidance
    if guidance := filing_coverage_guidance(model_input.get('economic_context')):
        prompt += '\n' + guidance
    if ((model_input.get('provider_reference_context') or {}).get('economic_qualification')
            or model_input.get('provider_valuation_economic_qualification')):
        prompt += '''\nThe provider economic_qualification is a separate economic-use decision over
unchanged original provider numbers. A metric marked REFERENCE_ONLY_UNRESOLVED_CONFLICT
may be described as unresolved source context, but cannot justify cheapness,
fundamental attractiveness, a value scenario or a supportive Holder conclusion.
Do not select one of the conflicting numbers or treat a diagnostic quotient as
a corrected multiple. Independent qualified official multiples retain their own
eligibility; do not transfer a provider restriction to another source or method.
'''
    if 'source_quality_context' in model_input:
        from app.services.source_quality_presentation import PROMPT as source_quality_prompt
        prompt += '\n' + source_quality_prompt
        if model_input['source_quality_context'].get('contract') in (
                'source-quality-presentation-v2', 'source-quality-presentation-v3',
                'source-quality-presentation-v4'):
            prompt += '\nPartial missing indicators are not invalid timeframes. Distinguish MACD line zero crossings, signal crossings, histogram sign and momentum. Use only matching completed observations; do not substitute provisional bars.'
    if '-official-current' in model_input.get('prompt_version', ''):
        prompt += """
An OFFICIAL_CURRENT_MULTIPLE is the bound completed-security close divided by the specified
filing EPS or book value per share. Cite its own valuation fact ref if used. A provider's
snapshot or its denial applies only to that provider ref. Assess the methods independently;
do not substitute denominators, average ratios, or infer a historical range from a current multiple.
"""
    if 'economic_context' in model_input:
        prompt = prompt.replace(
            'SUPPORTIVE with an eligible business gate and no active risk or authorized veto\nrequires fundamental ATTRACTIVE.',
            'SUPPORTIVE permits, but does not require, ATTRACTIVE when the business is assessable.')
        prompt = prompt.replace('Return only the closed schema. No free prose or newly calculated source facts.',
            'Return only the closed schema, including the qualitative economic_reason. No new numeric facts.')
        from scripts.m12ds_r2_schemas import ECONOMIC_BUSINESS_GUIDANCE
        prompt += '\n' + ECONOMIC_BUSINESS_GUIDANCE + """
SUPPORTIVE includes a reasonable price for a good company, not only an obvious discount.
Evaluate the economic merits of the current price with the eligible positive and ordinary
negative business evidence. HOLD/MIXED is not itself a veto. If the allowed stance branches
permit either ATTRACTIVE or WAIT, decide based on the actual business and price. A WAIT
with SUPPORTIVE requires a specific, cited economic uncertainty material at this price,
not generic future uncertainty, routine monitoring, or technical timing. Use economic_reason
to explain both the valuation judgment and the stance, including the actual remaining risk
or why it is economically tolerable. Cite the positive business claim for ATTRACTIVE;
context observations may inform the explanation but cannot create business eligibility.
Absolute context field refs are the original normalized source hashes, not new directional
claims. Use their reported period/role exactly; do not infer a missing prior observation.
The derived margin relationship shares its two original source refs.
Do not independently penalize the same ordinary risk again: business analysis identifies
the risk, valuation evaluates whether it is reflected in the price. Keep active risk AVOID,
SELL restriction, exact quality limits, and frozen Overall/Holder. Low multiples alone
do not prove cheapness, high multiples alone do not prove burden. No implied EPS, target,
new ratio or price range. Use Korean qualitative prose, without unbound numbers.
"""
    if 'business_assessment' in model_input.get('economic_context', {}):
        prompt += """
Evaluate the accepted CORE earnings, growth, cash and per-share assessments in choosing
valuation methods. Cite the original observations underlying the business reasoning.
Weigh ORDINARY_BURDEN against the price; CURRENT_MATERIAL retains the frozen risk decision.
Keep issuer explanations and outlook distinct from realized operating evidence.
"""
    if model_input.get('economic_context', {}).get('filing_scope'):
        prompt += """
When an issuer filing explains your economic judgment, identify the product, segment or
operating change in economic_reason and cite its observation ref in business_evidence_refs.
Keep overlapping segment and product amounts separate. Attribute causes to the issuer and
describe plans as plans. Keep dated reported diluted EPS separate from direct provider TTM EPS.
"""
    if 'provider_reference_context' in model_input and not use_history:
        prompt += '''
Use the provider_reference_context direct EPS/BPS as exact provider observations.
Unknown fiscal periods, split basis and formulas remain unknown. Never reconstruct
EPS from a ratio, force provider and filing values to match, or replace PER/PBR with
a diagnostic quote quotient. A qualified current multiple remains useful with its
named economic and source limitations. Cite actually used provider_reference_refs
separately from business and current-multiple refs. Keep each price, period,
currency and share basis; descriptive fields do not grant new business eligibility.
'''
    if 'provider_reference_context' in model_input and use_history:
        prompt += '''
Use the provider_reference_context as independently owned descriptive valuation
context. Direct EPS/BPS are actual provider fields; unknown exact fiscal periods,
underlying split basis and provider formulas remain unknown. Never reconstruct
EPS from a ratio. Quarterly distributions are not own weekly PIT history.
Compare the current atomic ratio only with its same-provider field family and
only when current_value/current_metric_ref are present. Percentiles are empirical
ranks among observed positive ratios; inspect nonpositive, missing and conflict
counts. Missing dates are not proof of losses. Prefer the common recent five-year
window for current relevance; the whole series is context, not an alternative
chosen for a desired result. Quote quotients are diagnostics with an explicit
price basis, not replacement PER/PBR. If a current multiple and direct field
appear inconsistent, preserve their separate semantics; do not force a match
or assert cheapness. A provider-based price is a conditional arithmetic
scenario; exact numerator/denominator equivalence is not certified. A missing
quote-basis link precludes a precise quote relation/combined technical price,
not a descriptive reference. Never make business claims from these references.
Cite only actually used provider_reference_refs in the separate array and keep
the current valuation and business refs in their existing roles. These optional
references cannot grant current-multiple usability, override risk or change
Overall/Holder/technical timing.'''
    if 'historical_price_context' in model_input and use_history:
        prompt += '''
Historical price candidates are source-owned descriptive arithmetic, not target
prices or established fair value. A's valuation tier is a viewpoint, not proof.
Consider each eligible method independently; explain conflicting results and
whether current earnings/book are representative (cyclicality, unusual gains,
cash conversion, capital allocation). Never average conflicting methods.
In economic_price_review select one supplied candidate only if its assumptions
are economically defensible as a conditional value scenario; otherwise use
UNRESOLVED. An optional LOW/HIGH edge is a PREFERRED review price, not a maximum
permissible price and not an extra veto on current ATTRACTIVE. Use NONE for no
preferred edge. Explain the selection or limitation in economic_reason without
inventing prices, multiples, EPS, or required returns. The reference alone cannot
create business eligibility, waive missing qualified metrics, override a quality
or confidence veto, or offset active material risk or SELL. Neither historical
prices nor technical timing mechanically determine the economic stance.
'''
    if 'economic_price_diagnostics' in model_input and not use_history:
        prompt += '''
Distinguish provider current multiples from official filing denominators and any
directly comparable completed quote. Keep EPS duration, BPS instant, common-share
scope and source currentness. Use only a qualified reported_per_share for a direct
multiple. Cite actual filing occurrences in official_valuation_refs when used.
Current denominator limitations apply to their own source and method; they do not
invalidate a separately qualified PER, PBR, fPER or independent earnings/book scenario.
Judge representative earnings, cash conversion, reinvestment and opposite evidence.
Evaluate only the supplied independent method catalog; do not request an omitted
historical review or turn an absent historical distribution into WAIT or a risk veto.
State the specific earnings, cash, return or price condition that would change the
current economic judgment. Keep the backend's source and numerical boundaries.
'''
    if 'economic_price_diagnostics' in model_input and use_history:
        prompt += """
Distinguish reported current multiples, a directly comparable close divided by a qualified
official per-share amount, and each source's conditional historical ranges. Evaluate each
generated method (PER or PBR) once across its bands. In method_reviews explain in Korean
why the earnings or book basis, cash conversion, business change and opposite evidence make
the method representative or unsuitable and why you used or declined its range. If you use a
reported filing amount, cite its occurrence in official_valuation_refs for that method. A
matched quarter, interim or annual EPS retains its own duration. Same-context components
retain their separate concepts; total profit does not establish common EPS earnings.
Use only a qualified reported_per_share for a direct multiple. Cite the
supplied relevant source, candidate, or business refs in evidence_refs. Consult accepted
business_assessment if supplied. Missing official PIT history does not invalidate a provider
scenario. A noncomparable quote cannot support a distance or technical intersection.
A selected ID with NONE accepts the scenario without choosing a preferred edge. For LOW or
HIGH justify that specific edge in economic_reason. Selection limits apply to every method.
Do not use missing ranges or a preferred edge as a current valuation or stance veto.
"""
    diagnostics = model_input.get('economic_price_diagnostics') or {}
    candidates = (model_input.get('historical_price_context') or {}).get('candidates', ())
    if use_history and (diagnostics.get('archive_history') or any(row.get('official_price_context') for row in candidates)):
        prompt += """
The official close and the technical chart close retain separate values, sessions and
price definitions. Use official_price_context for the filing multiple and its position
in the historical band. Use chart_price_context for technical comparisons only when
quote_basis_comparable is true. Never replace the technical price or RR inputs.
Reconstructed filing history uses data available at each completed week. Consider the
valid-week coverage, distinct fiscal periods, and exclusions. A distribution of positive
ratios with nonpositive weeks excluded is conditional on profitable denominators.
Assess whether business and accounting regimes are comparable. Use UNSUITABLE or
INSUFFICIENT when the accepted earnings, book quality or contrary business evidence
cannot support the method. Do not infer normalized earnings from extreme reported values.
"""
    if model_input.get('step2_quality_version') == 1:
        prompt += """
Use actual business observations, including cash generation, capital allocation,
competitive evidence and growth progress when present. A prior investment thesis
is a hypothesis to assess, not a newly verified success. Headlines are leads,
not confirmed results. Do not infer competitive facts from a financial ratio.
Distinguish ordinary business uncertainty from a concrete economic limitation.
If historical candidates are selectable but none is chosen, explain the
economic reason in economic_reason. If none is selectable, do not repeat
backend source-availability or selection-restriction notices.
Finish complete, concise Korean sentences well below the character limit.
"""
        if _economic_reason_v2(model_input):
            prompt = prompt.replace('Finish complete, concise Korean sentences well below the character limit.',
                                    ECONOMIC_REASON_FORMAT)
        if _complete_method_reason(model_input):
            prompt += (('\nFor economic_price_review.method_reviews.*.reason:\n' + METHOD_REASON_FORMAT)
                       if use_history else '')
            prompt += '\nFor method_scenario_review.rationale:\n' + SCENARIO_REASON_FORMAT
    if BUSINESS_METHOD_PROMPT_SUFFIX in model_input.get('prompt_version', ''):
        prompt += '''
Start economic_reason with a concrete operating driver and any evidenced counterpoint.
Trace its supported implications for recurring earnings, cash, reinvestment or dilution,
then explain why the earnings or common book basis fits or limits the method. If a method
review uses that driver, cite the original observation in the review and, when the schema
allows it, in the economic judgment. Keep issuer attribution, subject and comparison period.
Separate realized price, volume or mix from contract consideration, milestones, recognized
sales and cash received. Use imprecise amounts or ranges only as qualitative context.
Base suitability on actual capital, return, regulatory, cyclical or development evidence.
Do not normalize from a sector label. If the evidence cannot establish recurrence or value,
explain that limit without inventing a basis or repeating backend availability notices.
Separate the current price judgment, any adopted historical scenario and the condition that
would change the economic action. Keep Holder and technical timing independent.
'''
        if _economic_reason_v2(model_input):
            prompt = prompt.replace('Start economic_reason with a concrete operating driver and any evidenced counterpoint.',
                'Support economic_reason with a concrete operating driver and any evidenced counterpoint.')
    if QUALITY_CONTEXT_PROMPT_SUFFIX in model_input.get('prompt_version', ''):
        from app.services.business_quality_guidance import BUSINESS_QUALITY_GUIDANCE
        prompt += '\n' + BUSINESS_QUALITY_GUIDANCE + '''
A qualified filing per-share denominator remains a reported source observation when
current-price comparability or historical coverage is missing. Keep its filing date,
period and common-share basis; never manufacture a current multiple from a conflicted
quote. Cite the supplied occurrence IDs if you use the denominator in your judgment.
A denominator display alone neither selects a value scenario nor proves cheapness.
'''
    if 'valuation_method_owner' in model_input:
        from app.services.valuation_method_owner import B2_PROMPT
        prompt += '\n' + B2_PROMPT
        if 'method_review_audit' in model_input.get('valuation_method_catalog', {}):
            from app.services.valuation_method_owner import B2_REVIEW_PROMPT
            prompt += '\n' + B2_REVIEW_PROMPT
        from app.services.economic_review_context import VERSION, B2_GUIDANCE
        if model_input['valuation_method_owner'].get('inputs', {}).get(
                'economic_review_context', {}).get('version') == VERSION:
            prompt += '\n' + B2_GUIDANCE
        from app.services.economic_review_context import (
            SCENARIO_GUIDANCE_VERSION, B2_CONDITIONAL_GUIDANCE,
        )
        if model_input['valuation_method_owner'].get('inputs', {}).get(
                'economic_review_context', {}).get('scenario_guidance_version') == SCENARIO_GUIDANCE_VERSION:
            prompt += '\n' + B2_CONDITIONAL_GUIDANCE
    if (PRICE_EXPECTATION_BUSINESS_CONTEXT_PROMPT_SUFFIX in model_input.get('prompt_version', '')
            and model_input.get('economic_context', {}).get(PRICE_EXPECTATION_BUSINESS_CONTEXT_FIELD, {}).get('version')
            == PRICE_EXPECTATION_BUSINESS_CONTEXT_VERSION):
        prompt += """
For price-expectation review, use economic_context.price_expectation_business_context
as a compact index to existing matched reported pairs and accepted facet refs.
The groups describe actual reported changes, not independent votes, risk flags,
normalized forecasts, or new direction/valuation authority. Correlated sales,
profits and margins are one mechanism. Compare exact scopes, currencies, and
reported periods; do not annualize a quarter or treat a cash improvement from
a negative base as proof of sustained funding. For evidenced financial issuers,
respect bank net revenue and insurance-specific reporting; do not treat bank net
revenue as industrial sales or free cash flow as an industrial residual. Use the matched current/prior
reported operating, earnings, per-share and applicable cash evidence to explain
the current price's earnings expectations, strongest evidenced opposing aspect
and a concrete resolution condition. Distinguish realized adverse economic
burden from uncertainty and from a frozen active material risk. Do not infer
lack of burden from an empty directional contradiction set, or invent a
negative claim to balance it. For a case without matched adverse evidence,
state the real remaining uncertainty only if relevant. Cite the actual original
business observations in the existing business-reason evidence fields.
The code-owned valuation_method_catalog.economic_review_diagnostics.price_implications
rows show fixed qualified quote arithmetic under labelled illustrative denominator
changes, not predicted EPS, fair multiple thresholds, or target prices. A following_estimate
is the linked next fiscal estimate from the same KIS house and vintage, not
consensus, corroboration, or an independent valuation denominator. provider_rows
show relative arithmetic on the qualified Finnhub FY1 provider ratio itself,
not reconstructed EPS, a same-session quote calculation, or FY2. Keep the
horizon/receipt restrictions and cite the actual original metric/denominator ref
only in the appropriate existing reference field. Do not repeat or invent new
numeric amounts in prose. These diagnostics grant no new valuation, action,
active risk, veto, risk-complement, technical-price or ENTRY authority. Missing
diagnostics or an absent independent conditional value range do not alone veto
an otherwise qualified price interpretation or require a model proposal.
"""
    if 'entry_execution_context' in model_input:
        prompt += '''
The backend entry_execution_context uses the same selected candidate, target, stop,
obstacles and current-price RR as final presentation. timing_context.relation is
price location only. INSIDE with WAIT_FOR_CONFIRMATION is not a favorable entry:
explain the supplied concrete execution limitation without changing economics.
Historical reclaim observations and a current fixed-line recovery are different
observations. Never use a hypothetical support-entry RR as current-price RR.
'''
    if 'personal_holder_context' in model_input:
        prompt += '\n' + model_input['personal_holder_context']['instructions']
    if 'native_technical_context' not in model_input:
        # New economic explanations do not require a Native chart context.
        # Preserve the v1/marker-less early-return prompt bytes.
        from app.services.decision_comparison_guidance import MARKER, VERSION, b2_guidance_for
        if model_input.get(MARKER) == VERSION:
            prompt += '\n' + b2_guidance_for(model_input)
        return prompt if use_history else _current_only_prompt(prompt)
    prompt = ('Judge NewBuyer fundamental/valuation attractiveness and, separately, the supplied native technical evidence.'
            + prompt[prompt.index('\n'):] + '\n' + NATIVE_TECHNICAL_PROMPT)
    if c60_technical_input(model_input):
        from app.services.canonical_monitoring_input import C60_NATIVE_GUIDANCE
        prompt += '\n' + C60_NATIVE_GUIDANCE + '\n' + C60_TECHNICAL_PROMPT
    if 'technical_structure_context' in model_input:
        prompt += '''\nAlso interpret the existing technical_structure_context observations and
selected_entry_scenario, if provided. Their supplied ref_id/evidence_ref values are valid
technical citations. Use actual support/resistance roles, confirmation dates, ATR, Fibonacci
anchors, and observed price/volume as relevant; do not duplicate the native facts or transfer
risk from another candidate. General chart state is context, not the selected scenario.
Current and hypothetical target/RR are different; a role-unconfirmed barrier is uncertainty,
not a confirmed target. Use state to express the material *current* entry risk: ADVERSE for
decisive adverse evidence, MIXED for genuinely competing evidence without a decisive veto.
SUPPORTIVE can be deteriorating, and MIXED need not be fully recovered. Change is descriptive,
never another approval requirement. Missing native fields alone are not adverse. RR is not
expected return or probability. Consider actual upside and downside, including a near target.
Use qualitative prose; numeric values are rendered separately by the backend.'''
    if model_input.get('step2_quality_version') == 1:
        prompt = prompt.replace(
            'Use state to express the material *current* entry risk: ADVERSE for\n'
            'decisive adverse evidence, MIXED for genuinely competing evidence without a decisive veto.',
            'Use state to express observed trend, momentum and structural evidence: ADVERSE for '
            'decisive observed deterioration, MIXED for genuinely competing technical observations.')
        prompt += """
STEP 2: Separate observed technical state from deterministic entry quality.
Monthly bars describe long-term structure, weekly bars the medium-term trend and
daily bars actual entry momentum. Explain material disagreements and emerging recovery.
The recent_path arrays are chronological, at the exact supplied completed dates;
use the available close, volume, RSI14, MACD, MACD_HIST and VOLUME_RATIO_20
path to distinguish sustained recovery from intermittent rebounds. Null is unknown.
Do not penalize missing long windows. Low RR, price distance or nearby resistance
overlap alone do not establish ADVERSE technical state. Actual observed structural
breakdown, persistent weakness or decisive adverse evidence can establish ADVERSE.
Backend entry quality retains all current RR, overlap and invalidation restrictions.
If technical_flow_context is supplied, interpret the exact KR share quantities in
their own overlapping windows with matching dated price/volume; do not sum the windows
or infer intent, future direction, or business value. A path of twenty closes spans
nineteen close-to-close changes: use an existing native RETURN_20D for a twenty-bar
return if supplied, and never invent an earlier close. NOT_APPLICABLE is not missing evidence.
Cite its supplied ref_id only in technical_assessment. A single current observation
does not establish a trend. Finish concise Korean sentences well below the maximum.
Do not repeat numeric facts or generic source caveats. Explain the actual economic
counterargument and, where selection is allowed but no historical candidate is chosen,
explain the specific representative-earnings, method, or price-basis limitation in
economic_reason. No obligation to select a candidate. Prefer the actual supplied
business and cash-generation evidence over generic statements about uncertainty.
"""
    from app.services.decision_comparison_guidance import b2_guidance_for
    if guidance := b2_guidance_for(model_input):
        prompt += '\n' + guidance
    from app.services.entry_structure_comparison import VERSION as comparison_version, GUIDANCE
    if model_input.get('entry_structure_comparison', {}).get('version') == comparison_version:
        prompt += '\n' + GUIDANCE
    return prompt if use_history else _current_only_prompt(prompt)


def technical_refs(model_input):
    native = model_input.get('native_technical_context', {})
    refs = {ref for period in native.get('periods', {}).values()
            for field, ref in period.get('evidence_refs', {}).items()
            if period.get('indicators', {}).get(field) is not None
            and period.get('indicator_quality', {}).get(field) == 'PROVIDER_NATIVE'}
    if 'technical_structure_context' in model_input:
        refs.update(row['ref_id'] for row in model_input['technical_structure_context']
                    if row.get('observation'))
        scenario = model_input.get('selected_entry_scenario') or {}
        if scenario.get('evidence_ref') in model_input.get('timing_refs', ()):
            refs.add(scenario['evidence_ref'])
    from app.services.entry_structure_comparison import VERSION as comparison_version
    comparison = model_input.get('entry_structure_comparison') or {}
    if comparison.get('version') == comparison_version:
        refs.update(ref for row in comparison['candidates'] for ref in row['evidence_refs'])
    flow = model_input.get('technical_flow_context') or {}
    if flow.get('status') == 'AVAILABLE' and flow.get('windows'):
        refs.add(flow['ref_id'])
    return sorted(refs)


def technical_assessment_schema(model_input):
    available = technical_refs(model_input)
    current = c60_technical_input(model_input)
    fields = dict(
        state=dict(type='string', enum=['SUPPORTIVE', 'MIXED', 'ADVERSE', 'INSUFFICIENT'])
              if available else dict(const='INSUFFICIENT'),
        evidence_refs=v1.refs(available, 1) if available else
                      dict(const=[], items=dict(type='string')),
        reason=dict(type='string', minLength=1, maxLength=600 if model_input.get('step2_quality_version') == 1
                    else 400 if current else 240) if available else
                dict(const='활용 가능한 원본 지표가 없어 기술 해석을 보류합니다.'))
    original = v1.obj(fields)
    if not current:
        return original
    change = (dict(type='string', enum=['IMPROVING', 'DETERIORATING', 'STABLE', 'UNCLEAR'])
              if available else dict(const='UNCLEAR'))
    # Provider strict objects require all their declared properties. Two closed
    # shapes keep absence genuinely valid without an optional-property wire error.
    return dict(anyOf=[v1.obj(dict(fields, change=change)), original])


def technical_reason(text, refs):
    """Keep exact indicator names and qualitative line breaks, never new values."""
    from app.services.detailed_stock_message_service import _safe_prose
    from app.services.provider_native_technical import INDICATORS

    names = '|'.join(re.escape(name) for name in sorted(INDICATORS, key=len, reverse=True))
    prose = re.sub(r'(?<![A-Za-z0-9_])(?:' + names + r')(?![A-Za-z0-9_])', '', text,
                   flags=re.IGNORECASE)
    _safe_prose(prose, refs)
    if re.search(r'\d', prose):
        raise ValueError('native_technical_unbound_number_reason')
    return text


def states(model_input):
    state = model_input['valuation_evaluability']['evaluability_state']
    if state == 'EVALUABLE':
        if not model_input['qualified_usable_valuation_facts']:
            raise ValueError('v2_evaluable_without_facts')
        return ['SUPPORTIVE','NEUTRAL','BURDENSOME']
    if (state == 'ALL_RELEVANT_METRICS_UNUSABLE'
            and model_input['valuation_evaluability']['all_metrics_unusable_proof']
            and model_input['all_metrics_unusable_proof_ref']
            and not model_input['qualified_usable_valuation_facts']):
        return ['UNRESOLVED']
    raise ValueError('v2_invalid_evaluability_not_model_resolvable')


def economic_refs(model_input):
    return sorted({r['claim_ref'] for r in model_input['business_context']}
                  | {r['ref_id'] for r in model_input.get('economic_context', {}).get('observations', ())
                     if not (isinstance(r.get('observation'), dict)
                             and r['observation'].get('classification') == 'SOURCE_SELECTION_DIAGNOSTIC')})


def capabilities(model_input):
    rows = []
    for state in states(model_input):
        stance, reason, evidence = policy.choices(model_input, state)
        rows.append(dict(valuation_state=state, stance=stance, reason=reason,
                         reason_evidence_refs=evidence))
        if 'economic_context' in model_input and state == 'SUPPORTIVE' and stance == 'ATTRACTIVE':
            rows.append(dict(valuation_state=state, stance='WAIT', reason='ECONOMIC_UNCERTAINTY',
                             reason_evidence_refs=None))
    return rows


def provider_reference_refs(model_input):
    context = model_input.get('provider_reference_context', {})
    return {row['ref_id'] for key in ('direct','history') for row in context.get(key, ())}


def historical_price_refs(model_input):
    # These identifiers are not business capability refs or qualified multiples.
    return {ref for row in model_input.get('historical_price_context', {}).get('candidates', ())
            for ref in [row['candidate_id'], *row['evidence_refs']]} | provider_reference_refs(model_input)


def price_method(candidate):
    return {'HISTORICAL_TRAILING_PE_QUANTILE': 'PER',
            'HISTORICAL_PB_QUANTILE': 'PBR'}[candidate['method_family']]


def price_selection_limits(model_input):
    limits = []
    if model_input['active_risk_refs']:
        limits.append('ACTIVE_RISK')
    if not model_input['business_gate']['v2_business_gate_pass']:
        limits.append('BUSINESS_GATE')
    if model_input['confidence_veto_refs']:
        limits.append('CONFIDENCE_VETO')
    if model_input['valuation_evaluability']['evaluability_state'] != 'EVALUABLE':
        limits.append('VALUATION_UNRESOLVED')
    return limits


def selectable_candidate_ids(model_input):
    if price_selection_limits(model_input):
        return []
    return [row['candidate_id'] for row in
            model_input.get('historical_price_context', {}).get('candidates', ())]


def official_valuation_refs(model_input):
    result = {}
    for method, proof in model_input.get('economic_price_diagnostics', {}).get('official', {}).items():
        refs = set(proof.get('reported_per_share', {}).get('occurrence_ids') or ())
        refs.update(row['occurrence_id'] for row in proof.get('filing_observations', ()))
        if refs:
            result[method] = refs
    return result


def _method_refs(model_input, method):
    refs = set(economic_refs(model_input)) | set(model_input['active_risk_refs'])
    refs.update(model_input['qualified_usable_valuation_facts'])
    official = model_input['economic_price_diagnostics']['official'][method]
    refs.update(official.get('reported_per_share', {}).get('evidence_refs') or ())
    refs.update(official_valuation_refs(model_input).get(method, ()))
    for row in model_input['historical_price_context']['candidates']:
        if price_method(row) == method:
            refs.update([row['candidate_id'], *row['evidence_refs']])
    return refs


def _method_reviews_schema(model_input):
    rows = model_input['historical_price_context']['candidates']
    methods = {}
    for method in sorted({price_method(row) for row in rows}):
        refs = v1.refs(_method_refs(model_input, method), 1)
        refs['maxItems'] = min(4, refs['maxItems'])
        methods[method] = v1.obj(dict(
            suitability=dict(type='string', enum=['PRIMARY', 'SUPPORTING', 'UNSUITABLE', 'INSUFFICIENT']),
            reason=dict(type='string', minLength=1, maxLength=240), evidence_refs=refs))
        if _complete_method_reason(model_input):
            methods[method]['properties']['reason']['description'] = METHOD_REASON_FORMAT
    return v1.obj(methods)


def economic_reason(text, refs):
    from app.services.detailed_stock_message_service import _safe_prose
    return _safe_prose(text, refs)


def output_schema(model_input):
    facts = model_input['qualified_usable_valuation_facts']
    current = 'economic_context' in model_input
    business = economic_refs(model_input) if current else [r['claim_ref'] for r in model_input['business_context']]
    branches = []
    for row in capabilities(model_input):
        state, evidence = row['valuation_state'], row['reason_evidence_refs']
        unresolved = state == 'UNRESOLVED'
        valuation = v1.obj(dict(
            state=dict(const=state),
            authority=dict(const='BACKEND_COMPOSITE_UNUSABLE' if unresolved else 'MODEL_JUDGED'),
            valuation_evidence_refs=dict(const=[]) if unresolved else v1.refs(facts,1),
            business_evidence_refs=dict(const=[]) if unresolved else v1.refs(business,
                1 if current and row['stance'] == 'ATTRACTIVE' else 0),
            all_metrics_unusable_proof_ref=dict(const=model_input['all_metrics_unusable_proof_ref']),
        ))
        fields = dict(contract=dict(const=CONTRACT),input_sha256=dict(const=digest(model_input)),
            valuation_context=valuation, timing_context=dict(const=model_input['timing_context']),
            new_buyer=dict(const=row['stance']),reason_class=dict(const=row['reason']),
            reason_evidence_refs=(v1.refs(business,1) if row['reason']=='ECONOMIC_UNCERTAINTY'
                                  else v1.refs(facts,1) if evidence is None else dict(const=evidence)),
            active_risk_refs=dict(const=model_input['active_risk_refs']))
        if current:
            fields['economic_reason'] = dict(type='string', minLength=1,
                maxLength=600 if model_input.get('step2_quality_version') == 1 else 360)
            if _economic_reason_v2(model_input):
                fields['economic_reason']['description'] = ECONOMIC_REASON_FORMAT
        if official_refs := official_valuation_refs(model_input):
            fields['official_valuation_refs'] = v1.obj(
                {method: v1.refs(refs, 0) for method, refs in sorted(official_refs.items())})
        if 'provider_reference_context' in model_input:
            fields['provider_reference_refs'] = v1.refs(sorted(provider_reference_refs(model_input)),0)
        if 'historical_price_context' in model_input:
            ids = selectable_candidate_ids(model_input)
            review = dict(candidate_id=dict(type='string', enum=['UNRESOLVED', *ids]),
                preferred_boundary=dict(type='string', enum=['NONE','LOW','HIGH'] if ids else ['NONE']))
            if 'economic_price_diagnostics' in model_input:
                review['method_reviews'] = _method_reviews_schema(model_input)
            fields['economic_price_review'] = v1.obj(review)
        if 'native_technical_context' in model_input:
            fields['technical_assessment'] = technical_assessment_schema(model_input)
        if 'valuation_method_owner' in model_input:
            from app.services.valuation_method_owner import verify_semantic
            from app.services.valuation_method_scenarios import selection_schema
            verify_semantic(model_input)
            fields['method_scenario_review'] = selection_schema(model_input['valuation_method_catalog'])
            if _complete_method_reason(model_input):
                for branch in fields['method_scenario_review']['anyOf']:
                    branch['properties']['rationale']['description'] = SCENARIO_REASON_FORMAT
        if 'personal_holder_context' in model_input:
            from app.services.exact_research_holder_review import schema, validate_context
            validate_context(model_input['personal_holder_context'])
            fields['personal_holder_review'] = schema(model_input['personal_holder_context'])
        branches.append(v1.obj(fields))
    return dict(anyOf=branches)


def validate_output(output, model_input):
    errors = v1.validate_json_schema(output, output_schema(model_input))
    if errors:
        return dict(status='FAIL',errors=['V2_CLOSED_SHAPE_OR_BRANCH_PREDICATE']+errors)
    val = output['valuation_context']
    for values in (output['reason_evidence_refs'],output['active_risk_refs'],
                   val['valuation_evidence_refs'],val['business_evidence_refs']):
        if len(values) != len(set(values)):
            errors.append('DUPLICATE_EXACT_REF')
    if output['reason_class'] in ('VALUATION_NEUTRAL','VALUATION_BURDENSOME'):
        if set(output['reason_evidence_refs']) != set(val['valuation_evidence_refs']):
            errors.append('V2_REASON_VALUATION_REF_MISMATCH')
    if 'economic_context' in model_input:
        if (output['new_buyer'] == 'ATTRACTIVE' and not
                set(val['business_evidence_refs'] + output['reason_evidence_refs'])
                    & set(model_input['business_gate']['eligible_positive_core_refs_after_quality'])):
            errors.append('ECONOMIC_ATTRACTIVE_POSITIVE_REF_REQUIRED')
        if (output['reason_class'] == 'ECONOMIC_UNCERTAINTY'
                and (not output['reason_evidence_refs']
                     or not set(output['reason_evidence_refs']) <= set(economic_refs(model_input)))):
            errors.append('ECONOMIC_WAIT_REF_SCOPE')
        try:
            filing_refs = {ref for refs in official_valuation_refs(model_input).values() for ref in refs}
            economic_reason(output['economic_reason'], sorted(filing_refs | set(economic_refs(model_input))
                | set(model_input['qualified_usable_valuation_facts']) | set(model_input['active_risk_refs'])
                | historical_price_refs(model_input)))
        except ValueError:
            errors.append('ECONOMIC_REASON_UNBOUND')
    for refs in output.get('official_valuation_refs', {}).values():
        if len(refs) != len(set(refs)):
            errors.append('DUPLICATE_OFFICIAL_VALUATION_REF')
    if 'provider_reference_context' in model_input:
        selected = output['provider_reference_refs']
        if len(selected)!=len(set(selected)) or not set(selected)<=provider_reference_refs(model_input):
            errors.append('PROVIDER_REFERENCE_REF_SCOPE')
    if 'historical_price_context' in model_input:
        price_review = output['economic_price_review']
        if price_review['candidate_id'] == 'UNRESOLVED' and price_review['preferred_boundary'] != 'NONE':
            errors.append('HISTORICAL_PREFERRED_PRICE_REQUIRES_SELECTED_CANDIDATE')
        if 'economic_price_diagnostics' in model_input:
            selected = next((r for r in model_input['historical_price_context']['candidates']
                             if r['candidate_id'] == price_review['candidate_id']), None)
            for method, review in price_review['method_reviews'].items():
                refs = review['evidence_refs']
                allowed = _method_refs(model_input, method)
                if len(set(refs)) != len(refs) or not set(refs) <= allowed:
                    errors.append('PRICE_METHOD_EVIDENCE_SCOPE')
                try:
                    economic_reason(review['reason'], allowed)
                except ValueError:
                    errors.append('PRICE_METHOD_REASON_UNBOUND')
                if (selected and price_method(selected) == method
                        and review['suitability'] in ('UNSUITABLE', 'INSUFFICIENT')):
                    errors.append('PRICE_METHOD_SELECTION_CONTRADICTS_REVIEW')
    if 'native_technical_context' in model_input:
        technical = output['technical_assessment']
        refs = technical['evidence_refs']
        if len(refs) != len(set(refs)):
            errors.append('DUPLICATE_EXACT_TECHNICAL_REF')
        try:
            technical_reason(technical['reason'], refs)
        except ValueError:
            errors.append('NATIVE_TECHNICAL_REASON_UNBOUND')
    if 'valuation_method_owner' in model_input:
        from app.services.valuation_method_owner import accept_selection
        try:
            accept_selection(output['method_scenario_review'], model_input)
        except (KeyError, TypeError, ValueError) as exc:
            errors.append('VALUATION_METHOD_SELECTION_REJECTED:' + str(exc))
    if 'personal_holder_context' in model_input:
        from app.services.exact_research_holder_review import validate_output as validate_holder
        try:
            validate_holder(output['personal_holder_review'], model_input['personal_holder_context'])
        except (KeyError, TypeError, ValueError) as exc:
            errors.append('PERSONAL_HOLDER_REVIEW_REJECTED:' + str(exc))
    return dict(status='FAIL' if errors else 'PASS',errors=errors,
        model_judgment_observed=False,economic_correctness_proven=False,
        new_source_facts=False,scope='NEWBUYER_V2_OFFLINE_SHADOW_ONLY')


def presentation_plan(output, model_input):
    if validate_output(output,model_input)['status'] != 'PASS':
        raise ValueError('v2_invalid_presentation_input')
    plan = dict(contract=CONTRACT,fundamental_attractiveness=output['new_buyer'],
        entry_timing=deepcopy(output['timing_context']),
        valuation_judgment=output['valuation_context']['state'],
        independent_axes=True,bare_buy_label_allowed=False,production_delivery_allowed=False,
        numeric_owner='EXISTING_BACKEND_VALUATION_RENDERER')
    if 'economic_reason' in output:
        plan['economic_reason'] = output['economic_reason']
    if 'technical_assessment' in output:
        plan['technical_assessment'] = deepcopy(output['technical_assessment'])
    if 'economic_price_review' in output:
        plan['economic_price_review'] = deepcopy(output['economic_price_review'])
    if 'method_scenario_review' in output:
        from app.services.valuation_method_owner import projection
        plan['valuation_method'] = projection(model_input, output)
    return plan
