"""Role-specific generation guidance for fresh integrated DECISION requests.

The provider schema and all acceptance/derivation semantics remain owned by the
existing runtime. Do not use this module to reconstruct historical requests,
long-form standalone B, or standalone B2 prompts.
"""
from copy import deepcopy

from app.services.provider_native_technical import INDICATORS
from app.services.new_buyer_v2_contract import ECONOMIC_REASON_FORMAT, SCENARIO_REASON_FORMAT

VERSION = 'integrated-decision-explanation-v7'

NATIVE_REASON = '''Use qualitative Korean prose and the exact supplied indicator keys.
If an indicator name contains digits, copy its full key, including the period,
multiplier and line suffix. BB50, BB50_MID, BB_50_MID and a bare numeric period
are not supported names. BB_50_2.25_MID, BB_50_2.25_UPPER and
BB_50_2.25_LOWER name different lines; never infer one from a shortened alias.
Alternatively use a numberless family/line description such as 볼린저밴드 중심선,
with the exact evidence_refs for the observation actually used. Do not echo
indicator values, dates or new numeric claims in this reason. An exact name is
not evidence by itself: use only available, non-null values and their supplied
refs at the matching timeframe/completed date. Keep all useful supplied lines;
this naming rule does not select only MID or require every indicator to agree.'''

NATIVE_INTERPRETATION = '''Explain the technical structure, not an inventory of indicators.
Across the relevant available daily, weekly and monthly frames, compare price
with the moving-average ordering and the useful long/short average separation.
Discuss a slope or a narrowing/widening gap only when supplied observations or
owned prior values actually support that comparison; a single current value
cannot establish a slope. Do not require every MA or fill an unavailable one.
Distinguish the MACD line's position relative to zero, its relation to
MACD_SIGNAL, and MACD_HIST as their gap. A positive histogram is not by itself a
positive MACD line; a crossover or an improving/deteriorating histogram needs
the corresponding supplied temporal evidence. Explain an elevated RSI14 as
both momentum and possible extension when relevant, alongside actual volume
confirmation or non-confirmation. No RSI level, MA ordering or single indicator
is an automatic BUY/SELL rule. Explain conflicts with available volume and
stock-specific flow evidence without inventing causation or market attribution.
For a MIXED result, state which frame or component is recovering, weakening or
unconfirmed and what opposing evidence keeps the result mixed. Use the existing
change field and its enums only when the existing schema provides them and the
observations support the choice; introduce no required field or new state.
Distinguish completed observations from provisional weekly/monthly references;
a bar label is not a completion timestamp and a partial bar cannot prove a
completed trend. When technical_review is present, compare the past episode, its last event
and current counterevidence. Use the named Native fields' existing evidence_refs
and the matching frame or candidate refs. Dates are completed bar labels.
A rising upper line may reflect widening despite a falling middle. Separate
line crossings and falling-band effects from actual price progress. Compare
initial, crossing-day and current ranges, dispersion, failures and retests.
A base hold alone is not an early turn. Weigh close, MACD line and gap, RSI,
volume and candle together. Distinguish a fresh daily attempt from a damaged
weekly or monthly structure and its box. Never add overlapping frame sightings
as independent votes. Keep this reason qualitative, with exact available refs and
the existing numeric-display owner.'''

TACTICAL_REASON = '''The tactical_options are unselected alternatives for THIS
integrated response. No earlier Pass B choice or list order establishes a
preferred option. entry_structure_comparison describes the same owned candidates;
follow scenario_path and price_context_path to their exact supplied values.
When the schema provides technical_assessment.reason, explain the purpose and timeframe of the option
you select and its decisive tradeoff against a materially different eligible
alternative when one is available. Use one or two concise comparison sentences
within the existing reason limit, alongside the material Native interpretation.
Identify the options by their supplied timeframe and support/retest role, not
an invented label. Compare a nearer or deeper structure using its actual
retest evidence, price position, invalidation and intervening obstacle or
resistance. Explain what supplied observation or confirmation would favor the
alternative. If the evidence does not distinguish them, say that instead of
inventing superiority. With no alternative, do not fabricate one. A scenario's
observation horizon does not establish the user's unknown investment horizon.
Read technical_review.paths by tactical_choice. route indexes routes, goal and
level ids index levels (all zero based). Read arrays in their supplied column
order. A null zone high equals low. Use matching frame refs for horizontal
observations and exact Native line refs for dynamic levels. Cite only permitted
refs, never an index or hash.
via are intermediate observations, at_target are overlapping observations. Count a
zone once. Only the supplied first eligible target and official RR govern ENTRY.
Contrast the most relevant recent independent low and the official stop. Compare
current versus anticipatory, pullback and confirmation costs where supported.
If economic evidence is strong, consider an early approach on its merits. A high
conditional RR can coexist with narrow ATR risk and intervening barriers. A lost
line requires a fresh case. Dynamic bands must be rechecked, obstacles are not a
mandatory checklist. A distant goal does not prove current appeal. Confirmation
requires repricing. Do not mix the valuation quote and adjusted chart price.
Explain the main barrier on the chosen route and what confirmation would cost
or resolve. A fresh wave low is provisional until independently confirmed.
Keep each option's anchors, price basis, invalidation, target and RR together;
neither the nearest support nor the highest RR is an automatic selection rule.
An old confirmation date alone does not negate a supplied later reclaim. Missing
reaction history or undefined monthly invalidation remains unknown. Distinguish
the first eligible resistance from an intervening role-unconfirmed barrier and
a conditional extension; never remove an obstacle or mix candidates to improve
RR. State whether the chosen structure is a current entry opportunity or a
conditional observation zone. Current overlap, poor RR or a distant support
can require entry waiting while the economic new-buyer assessment remains
independent. Explain economic attractiveness in economic_reason, without using
this technical comparison to force its stance. Do not add numeric claims here:
the backend renders the existing prices and RR. Completed-close confirmation
and gaps remain execution risks, not guaranteed stop execution.'''

COMMON = '''Make one coherent investment assessment from accepted, price-blind BUSINESS_CORE
facts/classification, the code-calculated valuation catalog, actual qualified
current valuation and the supplied market/technical observations. Template
placeholders are not earlier accepted judgments; all company, holder, economic
and tactical choices belong to this SAME response. No later model reconciles them.
Use this frozen packet as the sole source of issuer-, market-, security- and
personal-specific facts. General accounting, finance and investment analysis may
guide interpretation: it supplies no missing issuer facts, observed benchmarks,
estimates, quotes or instrument identities. No tools, additional facts from
memory, old outputs, target labels, ticker-specific rules or desired distribution.
Distinguish observed facts and owned arithmetic, attributed estimates, qualitative
inference and conditional model assumptions. An assumption need not be an
observed future event, but it cannot replace a missing source fact or denominator.
Match subject, source permission, period, date, statement scope, share basis,
currency and units. A same_integrated_input_path points to the EXACT value at
that JSON Pointer; read it rather than treating it as missing. Grouped permissions
apply to each original ref; same_native_field denotes the unchanged Native value.
Use only eligible original refs for each output axis. Stock V1 and private
interpretations are observational hypotheses, not TM grades, priorities, trades,
canonical prices or registration authority; never rewrite Stock originals.
Return only the compact closed schema JSON with complete concise Korean reasons.
Use the existing typed fields and renderer for exact numbers; do not add numeric
claims, opaque IDs, internal labels, calculations or order commands in prose.
Backend constants are filled after selection; do not echo contract, input_sha256,
timing_context, active_risk_refs, valuation authority or composite proof identifier.
Provide every model-owned choice, reference and explanation required by the chosen
branch. No minimum length, proposal/action quota or new numeric target.'''

BUSINESS = '''Interpret accepted business evidence as an economic mechanism, not a row count.
Explain the decisive profit engine and competitive position, evidenced growth,
earnings/cash conversion, reinvestment/funding, allocation and per-share value
where actual compatible evidence permits. Treat correlated revenue, profit and
margin movements as one development. CAPEX, cash, debt, inventory, FCF and
buybacks have no mechanical polarity. Distinguish ordinary burdens, actual
material risks, and unresolved evidence; an empty eligible-negative set is not
proof of no adverse economic burden. Explain material counterevidence, its weight
and a concrete reassessment condition even if the thesis remains positive. Do not
turn uncertainty into realized loss or proof of safety, duplicate an existing
risk, or use chart/market scores to establish business direction. Cite original
context in each axis's business_reason_refs where provided; business context
does not create a new directional claim, risk flag or valuation denominator.
Archetypes are lenses, never ticker rules: durable cash generation and capital
efficiency; cyclical demand/supply and earnings normalization; growth and
capital-intensive monetization, funding, reinvestment returns and dilution;
financials their own profitability and capital basis.
Use relevant evidenced mechanisms only. For insurance distinguish service and
investment results, claims/reserves and capital/solvency; industrial CFO less
equipment purchases is not insurers' earnings/distributable cash. Bank net
revenue is not industrial sales; use its own capital and profitability evidence.
For contract/project business distinguish orders, backlog, delivery, recognition,
advances, contract assets and collection; do not infer backlog/conversion by
subtracting orders and deliveries. Compare same-scope operating cash, investment
and funding; selected purchases subtracted from CFO are not full FCF. Separate
product price, volume and mix from persistent earnings. A strong period alone
does not establish normalization. No invented cause, missing figure, persistence,
FCF yield, per-share FCF, CCC, ROIC, runway or unavailable per-share result.
Management plans, targets, milestones and guidance remain attributed statements;
headlines are triage leads, not verified contracts/results. A prior thesis is a
hypothesis to test, not verified success. No competitive fact follows from a ratio.
Use each document's explicit document_evidence_class. AUDITOR_REVIEWED_INTERIM_STATEMENT
is neither a preliminary release nor an audited annual statement, regardless
of storage label. If no class is proven, use neutral filed-statement language;
presentation labels change no evidence authority or direction.'''

OVERALL_REASON = '''COMPANY OVERALL — long-horizon thesis direction
Use the accepted business_assessment and exact deterministic capability in
company_decision_context. Observed positives can support BUY even with LOW/MEDIUM
confidence; uncertainty is a confidence caution, not adverse directional evidence.
HOLD may be positive-but-confidence-capped, balanced observed evidence, or
insufficient directional support. SELL requires eligible observed deterioration,
persistence or realized financing/thesis impairment/failure, not uncertainty alone.
For DURABLE_FRANCHISE, STRUCTURAL_CYCLICAL_LEADER, PROFITABLE_PREMIUM_GROWTH and
established profitable-core businesses, positive observed direction with intact
thesis and no realized material negative may remain BUY despite persistence
caution. Revenue alone is not proof of positive direction. EXECUTION_DEPENDENT_GROWTH
needs actual direction-eligible execution evidence; pre-profit loss alone is
financial context, not an action. Unexpected mature-business loss needs observed
comparable baseline, not archetype alone. Keep positive, negative, confidence
and quality/caution references separate; preserve frozen active risk.
Choose direction first; use its canonical directional_buy_score:
BUY (6.0, 6.5, 7.0, 7.5, 8.0, 8.5, 9.0, 9.5, 10.0);
HOLD (4.5, 5.0, 5.5); SELL (0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0).
Sell complement is backend 10 minus buy; evidence balance is not probability.
No different direction to fit a score, other precision or post-output rounding.
Explain the decisive operating driver, sustainable earnings/cash/per-share
effect, strongest material counterpoint and reassessment condition. Generic
improvement or uncertainty cannot substitute for an explanation.'''

LEGACY_BUYER = '''LEGACY RANGE BUYER — decision.new_buyer_axis only
ATTRACTIVE requires the existing valid non-conflicted fundamental discount.
WAIT covers valuation incompleteness, confidence uncertainty, price or no clean
entry. Existing R3 precedence: active material adverse evidence without
established compensating fundamental discount requires AVOID; unresolved
valuation is not compensation. Holder REVIEW alone does not mechanically force
AVOID. Select an available tactical watch zone including WAIT/AVOID when supplied;
TACTICAL_WATCH_ZONE is not fair value. Use backend ranges, conflicts and prices.
Do not manufacture history or use a narrow legacy WAIT as a veto on a separately
supported final economic new_buyer_shadow. Explain actual economic disagreement.
Legacy AVOID cannot be relaxed in the final shadow and legacy ATTRACTIVE cannot
become shadow AVOID.'''

HOLDER_REASON = '''HOLDER — independent evidence-based company holding assessment
HOLDABLE requires existing eligible support and no active material trigger;
REVIEW uses actual material business risk; REDUCE requires verified persistence
or realized impairment, not one weak quarter, price/technical weakness alone
or new-entry ineligibility. Do not merely copy Overall or the new-buyer labels.
Lead with the present holding rationale and why it is preferable. Compare
maintaining exposure, conditional addition and proactive partial reduction when
material: forward reward, risk and opportunity cost from actual business/cash
and eligible valuation evidence. Explain the strongest counterpoint and the
condition favoring the alternative, not a vague "if you think reward is small".
Proactive exposure review differs from defensive reduction after thesis failure;
HOLDABLE can explain conditional reduction. Do not assume long-term holding,
personal horizon/purpose, exposures, costs, taxes or quantities. Their unknown
status prevents a personal suitability/quantity recommendation, not general
company-level comparison. If needed evidence is unavailable, identify the
limitation; do not invent a price judgment. Personal additions belong only to
the eligible personal_holder_review.'''

ECONOMIC_REASON = '''FINAL ECONOMIC NEW BUYER — new_buyer_shadow only
Assess current price burden using qualified valuation facts, representative
earnings/cash, durability, funding, reinvestment and opposing evidence. Weigh
the strongest favorable case against the material adverse case at this price;
SUPPORTIVE includes a reasonable price for a good company, not just a large
discount. Low or high multiples alone do not prove cheapness or burden.
A book discount or premium needs interpretation against actual book quality,
profitability/ROE or financial context, but no separate asset-relevance
authorization. Do not invent it.
SUPPORTIVE, NEUTRAL and BURDENSOME are MODEL_JUDGED economic interpretations,
not source facts. EVALUABLE requires one of these, never UNRESOLVED; only backend
ALL_RELEVANT_METRICS_UNUSABLE composite proof permits UNRESOLVED. Use NEUTRAL
if a usable multiple has neither supported favorable nor unfavorable implication.
Current blockers apply to their exact roles: metric denial affects its own
metric; business quality affects its linked gate support; only explicit
current confidence-veto refs authorize that veto. Company-only confidence or
quality has no global NewBuyer veto. Active material risk requires AVOID even
with favorable valuation/timing; Overall SELL cannot coexist with ATTRACTIVE.
Under a supplied economic context, SUPPORTIVE permits but does not require
ATTRACTIVE when business assessability and branch capability allow it.
HOLD/MIXED alone is not a veto. A SUPPORTIVE WAIT needs specific cited material
economic uncertainty at this price, not routine monitoring, generic uncertainty
or technical timing. Cite an eligible positive core claim for ATTRACTIVE;
context refs cannot create business eligibility. Without economic_context,
observe the existing SUPPORTIVE + eligible business gate/no authorized veto
ATTRACTIVE predicate. Keep the exact typed branch permissions.
Missing independent range assumptions or omitted historical distributions do
not alone force WAIT or prove overvaluation. Compare quote and conditional range
where comparable, to test what the price requires rather than establish a fair
price cutoff. A quote above a tentative base is not by itself BURDENSOME, nor
below SUPPORTIVE. Weigh actual earnings, cash, returns and funding at this price,
including the favorable case; make the price judgment as strong as the evidence
supports. Lack of support that price is justified differs from positive evidence
it is expensive. A qualified price burden or attraction can still be supported
without a preferred boundary. Do not force neutrality where that evidence exists.
For economic WAIT, name a supported price condition or observable
operating/cash/funding condition for reassessment, with no invented threshold
or guaranteed future BUY.
Prefer actual business and cash evidence to generic uncertainties or checklists.
Do not penalize the same economic burden twice: analyze the business risk then
whether the current price reflects it. Timing WAIT_FOR_ZONE or UNRESOLVED does
not erase the independent economic assessment; ATTRACTIVE is not buy-now.
Current price interpretation, conditional value scenario and today's entry are
distinct. Use the closed schema branch and the existing economic_reason field
when supplied; put detailed method evaluation in its own review field.
The model response itself grants no persistence, delivery or dispatch authority.'''

SOURCE_VALUATION = '''VALUATION SOURCE AND BASIS
Use only qualified usable current PER, PBR, and explicitly period-labelled
forward PE. Keep source, period, currency and traded-share basis; missing
historical range or official reconstruction is not a universal veto. A KIS
FY1 is dated single-house research, not consensus or NTM; US FY1 may be
USER_AUTHORIZED_PRODUCT_POLICY, not a Finnhub field definition. A forecast
before a filing is not post-filing by inference. Do not relabel unknown periods,
substitute later years, annualize quarter EPS, reconstruct EPS from multiples,
infer earnings growth by division, perform ADR/share/currency conversions or
substitute another close. EPS duration and BPS as-of instant are distinct.
Unavailable or blocked metrics stay unavailable even when others are qualified.
An OFFICIAL_CURRENT_MULTIPLE uses the bound completed-security close and its
specified qualified filing EPS or BPS; cite its own valuation ref. A direct
reported/official weighted trailing EPS is not four directly reported quarterly
EPS amounts. A filing per-share denominator remains a source observation if
current comparability is unavailable. Do not substitute denominators, average
ratios or force provider and filing amounts to agree. Provider direct EPS/BPS
retain actual source meanings; unknown periods, split basis and formulas remain
unknown. Retrieval time is not fiscal/publication date. Unknown-period inputs
are sensitivity only in the value catalog. Keep dated reported diluted EPS
distinct from direct provider TTM EPS. Cite used provider_reference_refs and
actual filing occurrence IDs in official_valuation_refs when those fields apply;
do not substitute either for business or current-multiple refs. No descriptive
field or denominator display establishes direction, scenario selection or cheapness.
If provider economic_qualification marks REFERENCE_ONLY_UNRESOLVED_CONFLICT,
describe its source context but never use it for cheapness, attractiveness,
value or a supportive Holder conclusion. No choice between conflicting numbers
or corrected multiple from a diagnostic quotient. Independently qualified
official/current/provider metrics and methods retain their own eligibility.
An economic quote and an adjusted technical close need owned comparability;
never substitute one for the other.'''

AXIS_VALUATION_REFS = '''REFERENCES — each axis has its own valuation evidence
If new_buyer_reason mentions an eligible PER/PBR/fPER/EPS, select its matching
new_buyer_valuation_refs. For holder_reason select holder_valuation_refs
independently. A PER ref cannot support PBR; EPS denominator is distinct from
fPER ratio. Korean CURRENT_FY1_FPER at current price differs from research date
RESEARCH_FY1_PER and FY1_EPS. Use each metric's actual period and limitations.
Same valid ref can support both axes when each independently uses it. Leave
arrays empty where no eligible metric is used, explain real limitations rather
than invent a ref. Keep valuation refs out of Overall, directional scores, CORE
and business-risk refs. Business context refs are not valuation facts; source
hashes identify their original observations, not new directional IDs. Derived
margin relationships share their two source refs; do not invent prior observations.
When a filing supplies an economic driver, name the actual segment/product/change
and cite its observation in business_evidence_refs; separate overlapping segment
and product amounts and attribute issuer explanations. A reason that uses an
observation for a method cites its original evidence in the permitted fields.
No opaque references in user-facing reasons; check each reason and list against
its own permitted refs, not another axis.'''

SHADOW_VALUATION_REFS = '''Select only actual used eligible valuation refs in
new_buyer_shadow.valuation_context.valuation_evidence_refs; this selection
does not populate other axes. For VALUATION_NEUTRAL or VALUATION_BURDENSOME,
select these refs once: backend links the exact validated refs, so do not emit
reason_evidence_refs for those branches. Other reasons retain their own evidence
selection as specified in the schema.'''

METHOD_REASON = '''METHOD EVALUATION — only the existing calculated catalog
BUSINESS_CORE produced source-bound assumptions without a quote. DECISION
evaluates their results, not new EPS factors, multiples, payout/growth/return
assumptions, candidate IDs, prices, boundaries or ranges. Original denominator,
source, fiscal period, traded-share basis and evidence scope stay unchanged.
An omitted nested catalog subject inherits the catalog subject. Review only
registered methods with their existing assumptions. BUSINESS_JUDGMENT multiples
are MODEL_ASSUMPTION, not observed peers or market statistics. Describe why the
adverse/base/high mechanism and assumed earnings or common book quality fit or
limit the business: persistence, profitability, cash conversion, reinvestment,
funding and dilution. Consider the risk already reflected in earnings or the
multiple; do not double discount. Assess the absolute level and spread of the
assumptions, not just the direction of the business mechanism or valid arithmetic.
Use observed business scale and cost context where supplied to judge a plausible
magnitude; do not equate an earnings yield or bond yield with required equity
return. Conditional assumptions must have a defensible economic mechanism and
adverse evidence, not proof of their exact values or future realization.
Closely related earnings inputs or shared assumptions give linked sensitivity,
not independent corroboration; explain what another denominator adds without requiring different
multiples. Preserve source disagreements, no invented peers or known-market
assumptions.
The backend owns candidate prices and classifications. Choose one eligible
registered candidate ID and a boundary only for CONDITIONAL_PREFERRED, using
its own applicable refs. No interpolated edge, default lowest number, arbitrary
sensitivity upgrade, universal fair multiple, or backsolving today's quote.
A supported range without preference is VALUE_RANGE_ONLY; assess relevant other
evidence without requiring every method or complete financial data.
When method_review_audit exists, distinguish absent denominator, eligible CORE
nonproposal, calculator/backend exclusion, and DECISION declining an available
but unsuitable method. Name the actual decisive economic gap and reassessment
condition, not a generic full checklist or a claim all financial data is missing.
A reasoned no-method choice is valid; SENSITIVITY_ONLY is not a value range.
An independently useful conditional range may exist without a comparable quote;
that does not confer current-price comparison, ENTRY, holder/action authority,
new business evidence, valuation eligibility or exception to active risk.
At fixed multiple the supplied per-share change diagnostic measures relative change
from original EPS/BPS needed to match the qualified quote, not a forecast or chart
level. Interpret only when present.'''

PREFERENCE_REVIEW = '''Review the usefulness of the range, a preferred economic ceiling, and
entry separately. Compare low/base/high mechanisms and residual invalidators;
does the adverse case represent ongoing business or only book stress or a
numerically distant case? Compare registered boundaries with the qualified quote
only where actually comparable. Distinguish a lower price compensating a bounded
adverse outcome from a required operating recovery. Consider CONDITIONAL_PREFERRED
if a specific registered boundary compensates residual risk, even with technical
WAIT or unavailable quote; cite the selected candidate's own counterevidence_refs
and explain why that boundary, and what invalidates it, in method_scenario_review.rationale.
For VALUE_RANGE_ONLY, identify what prevents a preference and what evidence could
change it. Do not use its tentative base or other boundary as an established
economic cutoff. A range can be useful despite that limitation; reject an
economically unsound method, not simply pick its low case.
Geography, absence of peers or incomplete technical evidence are not economic
vetoes. Do not require exact certainty. If valuation_observation_refs is supplied,
use it as a link to original observations for cited source-business IDs; it grants
no independent evidence or decision authority and no field-scope expansion.'''

METHOD_DIAGNOSTICS = '''Use economic_review_diagnostics only as source-bound arithmetic and labelled
assumption sensitivity. Where an implied payout exceeds estimated earnings under
the chosen base return/growth, discuss the limitation; assumed required ROE
is not observed ROE. Positive growth with full payout needs a separate funding
explanation. These observations do not create a veto, price or action change.'''

EPS_FACTOR_REVIEW = '''Where present, eps_factors and conditional_eps are scenario assumptions and
their derived values. Check earnings persistence apart from the multiple; no
scenario EPS as reported EPS, estimate, current multiple or technical input.'''

ECONOMIC_FORMAT = '''For economic_reason, aim for 3-4 complete Korean sentences, about 350-450
characters within the existing 600-character maximum; shorter is fine. Start
with the price judgment and stance, then the decisive operating driver and
economic effect, strongest evidenced counterpoint and reassessment condition.
Keep issuer attribution and period scope where material. Use method review
fields for the evaluation of existing assumptions and their limitations rather
than a duplicate inventory. Prioritize the complete conclusion; rewrite whole
sentences rather than cutting a sentence to meet a limit.'''

SCENARIO_FORMAT = '''For method_scenario_review.rationale, aim for 2-3 complete Korean sentences,
about 160-240 characters within the existing 320-character maximum. Explain
the selected or declined existing scenario and main opposing evidence or
condition. When there is no candidate, distinguish unavailable denominator,
actual BUSINESS_CORE nonproposal and backend exclusion. Do not list every
metric or repeat economic_reason; shorten whole sentences, never truncate words.'''

PRICE_EXPECTATION = '''Where supplied, economic_context.price_expectation_business_context indexes
the actual matched reported pairs and accepted facet refs, not separate votes,
risk flags, normalized forecasts, or new authority. Compare compatible reported
operating, earnings, per-share and applicable cash observations; preserve bank
net revenue and insurance-specific concepts. A cash improvement from a negative
base is not proof of sustained funding. Use the matched business mechanism to
explain the price burden, strongest real opposing evidence and resolution condition;
an empty adverse directional set does not erase ordinary burdens. A case without
matched adverse evidence needs only relevant actual uncertainty, not invented
negative claims. Cite original business observations using exact permitted fields.
valuation_method_catalog.economic_review_diagnostics.price_implications provides
fixed qualified quote arithmetic under illustrative denominator changes,
not predicted EPS, fair multiple thresholds or target prices. Explain qualitatively
how weakened earnings or book value changes burden. following_estimate is next
fiscal estimate from same KIS house/vintage, not corroboration or new denominator.
provider_rows show relative arithmetic on the qualified Finnhub FY1 provider ratio,
not reconstructed EPS, same-session quote or FY2. Preserve horizon and receipt;
cite the actual original metric or denominator in the correct existing field.
These diagnostics confer no direction, veto, risk-complement, valuation, technical,
ENTRY or action authority. Missing diagnostic or conditional value range alone
does not veto qualified price interpretation.'''

TECHNICAL_STATE = '''TECHNICAL STATE AND DETERMINISTIC ENTRY QUALITY
If native_technical_context and the schema provide technical_assessment, choose
SUPPORTIVE, MIXED, ADVERSE or INSUFFICIENT as independent model interpretations,
not observed facts or changes to economic stance. ADVERSE requires decisive
observed deterioration; MIXED reflects competing observations. INSUFFICIENT
requires material interpretive gap, not mere absent long windows. Short history
is not by itself adverse evidence. Partial missing indicators are not invalid
timeframes; distinguish an unavailable subset from an otherwise completed frame.
Unavailable values are not zero. Do not recompute providers' fields, change formula semantics, fabricate
thresholds or substitute provisional bars. Explain meaningful evidence families
using matching supplied refs: MA separation, BB position/width and Envelope,
RSI, MACD line/gap, volume and actual return/drawdown. No perfect bullish
alignment requirement; favor genuine evidenced early recovery over unsupported
bounce. A favorable price/RR does not prove recovery or sound structure.
Optional change (IMPROVING, DETERIORATING, STABLE, UNCLEAR) is descriptive,
independent of state; SUPPORTIVE can deteriorate and ADVERSE improve. Omit it
or choose UNCLEAR when unresolved. No separate approval threshold.
Technical state differs from deterministic entry quality; low RR, price distance
or nearby overlap alone does not establish ADVERSE. Backend retains all current
entry-quality, overlap, RR and invalidation limits. Daily, weekly, monthly
completed bars describe entry, medium and long-term structure respectively.
Use recent_path chronologically at exact completed dates; compare close, volume,
RSI14, MACD, MACD_HIST and VOLUME_RATIO_20 where available. Null is unknown.'''

NATIVE_COMPARISON = '''In recent_comparison, dates/close/volume are [current, previous, lag5];
lag5 means five bars, not five calendar days. previous, lag5 and close_relations
use the shared comparison_fields order. Relation strings follow chronological
relation_dates: A=above, B=below, E=equal, ?=missing. They are observed closes,
not intraday touches or proof of an older crossing. Sparse observations do not
establish continuous movement. The Native evidence ref covers its supplied
comparison, not an invented latest-date value. BB expansion and upper-band
progress or lower-band breach/recovery may support actual observed trend, not
an automatic signal. Keep negative MACD or incomplete alignment non-veto by itself.'''

FLOW = '''For supplied technical_flow_context, interpret exact KR share quantities in
their overlapping windows with matching dated price/volume; do not sum windows,
infer intent, business value or future direction. Twenty closes span nineteen
close-to-close changes; use native RETURN_20D if supplied for twenty-bar return,
never invent an earlier close. NOT_APPLICABLE is not missing evidence.
Cite its ref_id only in technical_assessment.'''

ENTRY = '''TACTICAL CHOICE — backend timing and scenario
Choose one available tactical_choice (the schema may allow only UNRESOLVED)
and evaluate its exact matching timing, structure, scenario and execution context. Use actual support/resistance role,
confirmation dates, ATR, Fibonacci anchors and price/volume where supplied; the
scenario's ref_id/evidence_ref is valid when eligible. General chart state is not
the selected scenario. Keep current and hypothetical support-entry RR distinct.
timing_context.relation describes price location only; INSIDE plus
WAIT_FOR_CONFIRMATION is not a favorable ENTRY. Explain its actual limitation
without changing economics. Historical reclaim and current fixed-line recovery
are distinct. RR is not expected return or probability. A role-unconfirmed
barrier is uncertainty rather than confirmed target. Explain a farther eligible
target and intermediate path when relevant, not automatically the nearest
observed barrier. Backend owns intermediate sensitivities and all prices. Use
only provided matching timing refs, no cross-candidate transfer of stop/target/
ATR/RR, quote/session or chart adjustments. Current versus hypothetical entry
must not change the company or economic stance; no standalone buy instruction.'''

HOLDER_OPTIONS = '''The root personal_holder_context contains neutral arithmetic with no technical
option selected. Each tactical_options item has its own
personal_holder_quantitative_context calculated from that exact option. Compare
alternatives and use only the selected tactical_choice arithmetic for
personal_holder_review. Do not mix option invalidation, target or position-risk
calculations. No option is an earlier accepted choice.'''

def prompt_guidance(model_input, semantic_input, *, following_eps_guidance, reported_review):
    """Build only integrated generation prose; semantic input supplies owned flags.

    Do not reuse or reparse the legacy B/B2 assembled prompt. All evidence and
    schema construction remain with the existing preparation/selection owners.
    Context-specific owner guidance is included only where the old fresh B2
    semantic input admitted that condition.
    """
    from app.services.business_quality_guidance import filing_coverage_guidance
    from app.services.source_quality_presentation import PROMPT as source_quality_prompt
    from app.services import valuation_method_owner as methods
    from app.services.economic_review_context import VERSION as ECONOMIC_REVIEW_VERSION
    from app.services.canonical_monitoring_input import REPORTED_ECONOMIC_REVIEW_PROMPT

    blocks = [VERSION, COMMON, BUSINESS, OVERALL_REASON, HOLDER_REASON,
              LEGACY_BUYER, ECONOMIC_REASON, SOURCE_VALUATION,
              AXIS_VALUATION_REFS, SHADOW_VALUATION_REFS,
              METHOD_REASON, ENTRY]
    if 'economic_context' in semantic_input:
        blocks.append(ECONOMIC_FORMAT)
    if 'valuation_method_catalog' in model_input:
        blocks.append(SCENARIO_FORMAT)
        owner = semantic_input.get('valuation_method_owner', {}).get('inputs', {})
        diag = model_input['valuation_method_catalog'].get('economic_review_diagnostics') or {}
        if owner.get('economic_review_context', {}).get('version') == ECONOMIC_REVIEW_VERSION:
            blocks.append(METHOD_DIAGNOSTICS)
        if owner.get('eps_factor_version') == methods.EPS_FACTOR_VERSION:
            blocks.extend([PREFERENCE_REVIEW, EPS_FACTOR_REVIEW])
            if diag.get('denominator_review'):
                blocks.append('Use denominator_review to distinguish filing coverage, '
                    'alternative reported inputs, missing direct forecasts and completed-bar '
                    'rejection; name the method-specific binding limitation.')
        if any('reported_yield_pct' in row for row in diag.get('quote_diagnostics', ())):
            blocks.append('Use reported_yield_pct only as trailing EPS divided by a '
                'qualified economic quote. Explain its persistence limitation and evidence '
                'that could change it; it is neither a forecast nor distribution. '
                'It supplies no FY1 EPS, fair multiple, entry or action change.')
        if diag.get('following_eps'):
            # This owner text applies equally to CORE and DECISION. It describes
            # an attributed comparator, not authority to generate a proposal.
            blocks.append(following_eps_guidance)
    if semantic_input.get('economic_context', {}).get('price_expectation_business_context'):
        blocks.append(PRICE_EXPECTATION)
    if guidance := filing_coverage_guidance(semantic_input.get('economic_context')):
        blocks.append(guidance)
    if reported_review:
        blocks.append(REPORTED_ECONOMIC_REVIEW_PROMPT)
    if 'source_quality_context' in semantic_input:
        blocks.append(source_quality_prompt)
    if 'native_technical_context' in semantic_input:
        blocks.extend([TECHNICAL_STATE, NATIVE_REASON,
            'Native indicator registry (availability is determined by this input):\n'
            + ', '.join(INDICATORS), NATIVE_INTERPRETATION])
        if semantic_input['native_technical_context'].get('comparison_version') == 1:
            blocks.append(NATIVE_COMPARISON)
        if 'technical_flow_context' in semantic_input:
            blocks.append(FLOW)
    if model_input.get('tactical_options') and 'native_technical_context' in semantic_input:
        blocks.append(TACTICAL_REASON)
    if 'personal_holder_context' in semantic_input:
        # _buyer_request has already validated the owned context/instructions.
        # Private evidence is never executed as a new prompt. Preserve the exact
        # owner-specific qualitative and quantitative instruction variant.
        blocks.extend(['PERSONAL HOLDER — evaluate separately from company Holder '
            'using the accepted CORE and decisions in this SAME response, not a '
            'prior template choice.', semantic_input['personal_holder_context']['instructions']])
        if 'holder_quantitative_input_version' in model_input:
            blocks.append(HOLDER_OPTIONS)
    return '\n\n'.join(blocks)


def with_reason_descriptions(schema):
    """Annotate a newly-built integrated schema with short field-local summaries.

    Long guidance belongs to the prompt. Legacy B2 formatting descriptions have
    explicitly moved there. Preserve any unrelated upstream descriptions and
    every validation keyword; this is alias-safe and idempotent. Retained
    schemas must be passed to their original readback path, not annotated again.
    """
    result = deepcopy(schema)

    def annotate(node, field, guidance, moved=()):
        if not isinstance(node, dict):
            return
        for branch in node.get('anyOf', ()):
            annotate(branch, field, guidance, moved)
        spec = node.get('properties', {}).get(field)
        if isinstance(spec, dict) and spec.get('type') in {'string', 'array'}:
            existing = spec.get('description', '')
            for prior in moved:
                existing = existing.replace(prior, '').strip()
            if guidance not in existing:
                spec['description'] = (existing + '\n' + guidance).strip()

    company = result['properties']['decision']['properties']
    annotate(company.get('overall'), 'overall_reason',
        'Korean thesis direction rationale: operating driver, effect, material counterpoint.')
    annotate(company.get('holder_axis'), 'holder_reason',
        'Korean holding rationale, evidenced alternatives, own valuation refs and condition.')
    annotate(company.get('holder_axis'), 'holder_valuation_refs',
        'Exact eligible valuation refs actually used by holder_reason.')
    annotate(company.get('new_buyer_axis'), 'new_buyer_reason',
        'Korean legacy range-policy rationale with its own eligible valuation evidence.')
    annotate(company.get('new_buyer_axis'), 'new_buyer_valuation_refs',
        'Exact eligible valuation refs actually used by new_buyer_reason.')
    for branch in result['properties']['new_buyer_shadow']['anyOf']:
        props = branch.get('properties', {})
        annotate(branch, 'economic_reason',
            'Korean economic price/stance, decisive business evidence, counterpoint and condition.',
            (ECONOMIC_REASON_FORMAT,))
        annotate(props.get('technical_assessment'), 'reason',
            'Korean technical synthesis with exact Native keys and selected-option tradeoff if available.')
        annotate(props.get('method_scenario_review'), 'rationale',
            'Korean existing-method selection or decline, decisive counterevidence and condition.',
            (SCENARIO_REASON_FORMAT,))
        annotate(props.get('valuation_context'), 'valuation_evidence_refs',
            'Exact eligible valuation refs used by the economic shadow only.')
    return result
