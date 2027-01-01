"""One price-blind model response for business evidence and its classification.

Classification references point to the response's own ordered claim slots.  The
existing CORE owner first creates the actual atomic identities, then the existing
Pass A owners validate the exact slot-to-claim projection.  Neither an old model
response nor an independently executed A response is fabricated by this adapter.
"""
from copy import deepcopy
import json
from pathlib import Path

from app.services import canonical_monitoring_domain as domain
from app.services import canonical_monitoring_input as pre
from app.services import canonical_monitoring_owner as owner
from app.services.model_subject_partition import (
    A_MATERIALIZATION_OUTPUT_ERRORS, B_METHOD_REVIEW_OUTPUT_ERRORS, CORE_OUTPUT_ERRORS, ResponseValidationError,
    response_errors, response_receipt_is_subject_error,
)
from app.services.provider_valuation_calibration_context import require_direction_isolation
from app.services.unified_run_artifacts import durable_json
from app.services.unified_snapshot_contract import digest
from scripts.m12cn_policy_contract import Confidence
from scripts.m12cp_valuation_policy_contract import Archetype, ValuationRegimeTier
from scripts.m12cq_two_pass_contract import build_pass_a_subject_context, pass_a_leakage_scan
from scripts.m12cr_r1_typed_quality_contract import build_r1_pass_a_context
from scripts.m12cr_shadow_contract import _quality_judgment_schema


CONTRACT = 'integrated-business-core-v1'
SLOT_BINDING = 'integrated-business-core-claim-slots-v1'
SLOT_FIELDS = {
    'archetype_supporting_claim_slots': 'archetype_supporting_claim_refs',
    'tier_supporting_claim_slots': 'tier_supporting_claim_refs',
}
_PRICE_INPUT_FIELDS = frozenset({
    'current_price', 'last_price', 'price_as_of', 'valuation_context',
    'provider_reference_context', 'chart_context', 'native_technical_context',
    'technical_context', 'tactical_candidates', 'selected_entry_scenario',
    'entry_range', 'personal_holder_context', 'personal_context', 'stock_context',
})

PROMPT = '''Produce the business evidence and classification together in ONE response.
First assess the business in cores; then classify that same business in classifications.
The *_claim_slots arrays contain zero-based indices into this ticker's cores.claims array.
Only reference a claim that you actually returned, whose original parents have the
corresponding classification_source_permissions. A claim from another ticker, a
confidence warning, or a missing datum cannot be promoted into tier support.
The backend will bind each slot to the exact accepted atomic claim and run the
existing source-use, classification, risk and language checks. Do not invent claim IDs.
Use UNRESOLVED with no tier slots when there is no qualified tier evidence; this
does not prevent an evidenced business classification. Archetype context refs cite
original observations, and do not grant tier or directional authority.
For archetype_context_refs, cite only original filing context or sources also
used by the business_assessment facets that you returned in this same response.
Preserve the strongest supporting and opposing business facts in the same answer.
Explain the business mechanism, cash or capital consequences and what would change
the assessment, rather than repeating a prior conclusion or a catalogue of limits.
Write archetype_rationale in complete Korean sentences, aiming for 350–500 characters
within its existing 600-character limit. Finish the conclusion before adding detail.
Do not reproduce every facet there: give the classification driver, the material
counterargument and a concrete business reassessment condition. Never cut a sentence
at the character limit. The shorter tier rationale explains only the eligible tier.
Do not use trading prices, charts, entry/exit actions or an investor's position to
form the business classification. No financial data collection or tools are allowed.'''


# Fresh INTEGRATED guidance. Older shared/legacy prompts are not edited.
CORE_S1_PREFIX = 'BUSINESS_CORE — source-bound investment research before market price.'
CORE_S1_POLICY = CORE_S1_PREFIX + '''
Use the frozen packet as the sole source of issuer, market, security and personal
facts. No external factual additions, tools, earlier outputs or facts from other
subjects. General accounting, economics and corporate-finance methods may guide
interpretation of supplied evidence; they cannot supply absent issuer facts,
observed benchmarks, prices, instruments, distributions or forecasts.
Separate observed facts and owner arithmetic from attributed estimates,
qualitative inference and conditional analyst assumptions. Unknown is not zero,
deterioration, safety or neutrality. Preserve subject, source permissions, document
scope, compatible periods, share basis and currency. Return the requested JSON
only, with complete concise Korean prose and exact eligible refs. Keep exact
amounts, assumption values, internal labels and opaque reference IDs out of
qualitative reasons; use existing typed fields and registered numeric
rendering for exact numbers. Preserve each existing field-specific prose rule.
CORE is price-blind business evidence, classification and assumption review,
not an overall, new-buyer or holder vote or an entry/exit or price decision.
All following business/valuation instructions apply only to EVIDENCE_BASED
subjects and existing fields in their schema. Never fill a missing subject field.'''

CORE_S1_BUSINESS = '''BUSINESS EVIDENCE
Select meaningful observed propositions and distinguish confidence, reevaluation
conditions and facts. No positive/negative claim quotas or manufactured sell
drivers. Each directional claim chooses one exact observation_id and matching
source ref/effect. The backend owns canonical observation text; model text is a
short interpretation. Absolute current amounts are context only, not direction by
sign. Financial direction requires the supplied eligible compatible comparison.
Only a provided comparable dated observation may support
DIRECTIONAL_NEGATIVE_DETERIORATION; only source-owned realized impairment may
support THESIS_IMPAIRMENT. Single-period recurrence not proven, insufficient
trend evidence and valuation-basis uncertainty are CONFIDENCE_ONLY. Configured
future weakening/invalidation is REEVALUATION_CONDITION, not a realized event.
DATA_QUALITY_ONLY may reduce confidence, not independently create bearish claims.
Positive facts use CONTEXT_ONLY materiality. Preserve actual adverse evidence;
for EVERY selected adverse observation assess CURRENT_MATERIAL (claim
ACTIVE_MATERIAL_RISK), ORDINARY_BURDEN or UNRESOLVED (claim CONTEXT_ONLY).
Cite its parent and important supporting/opposing refs. Assess its size,
duration and remaining cash/financing burden; an observed operating loss or
material deterioration may be active risk when materially holding-relevant,
not because any small fluctuation or single-period stress proves persistence.
A management claim or forecast alone cannot establish recovery.

Explain the current profit engine, competitive position, evidenced growth
drivers and a concrete reassessment condition. Trace price, volume, mix, costs,
scale, margins, capital intensity, financing, capital allocation and per-share
economics where evidenced. Integrate operating driver and decisive counterpoint;
related revenue, profit and margin observations are not independent votes.
No mechanical polarity from capex, debt, cash, inventory, FCF or buybacks; no
inferred missing figures, cause, persistence, ROIC, full FCF or per-share results.
Actual filing facts differ from plans, guidance, estimates, headlines and
inference. RSS headlines are triage only, not contracts or actual economic
effects. Retain ordinary burdens without double counting or overriding frozen
risk. Unknown or generic future uncertainty is not itself a bearish claim.
Where business_assessment is requested, provide one supported assessment per
facet, preserving important distinct subtopic scopes and counterevidence in the
same reason and exact original refs within existing reason/ref and field-specific
prose rules.

Use only sector-relevant mechanisms actually evidenced: durable franchises'
cash generation and capital efficiency, cyclicals' earnings normalization and
actual demand/supply, growth businesses' monetization, funding, investment returns
and dilution, and financials' own capital and profitability basis. For insurance,
distinguish insurance service results, investment results, capital/solvency and
reserve or claims development where supplied; industrial operating cash less
equipment purchases is not insurer earnings or distributable cash. For project/
contract businesses, distinguish orders, backlog, delivery, recognized revenue,
customer advances, contract assets and cash received; no inferred backlog or
conversion by subtracting orders and deliveries. For capital-intensive businesses,
reconcile operating cash, investment and financing burdens over supplied periods;
cash flow less selected capex is not automatically FCF. For cyclical/product
businesses, distinguish price, volume and mix from persistent earning power.
A sector label never supplies missing facts; a strong period alone establishes
neither normalized earnings, recurrence nor valuation. Keep separate/consolidated
scopes and quarterly/cumulative durations separate; no cumulative cash flow to
quarterly income as a direct ratio. Filing_context_only supports qualitative
interpretation; these refs do not independently grant recurring-profit,
directional, tier, denominator or trade authority.'''

CORE_S1_CLASSIFICATION = '''CLASSIFICATION
Assess the business's current economic characteristics, not its ticker or
a permanent sector template: mature cash generators can have capital-intensive
projects, and cyclicals may have structural product advantages. Use permitted
non-price evidence of durability, actual execution, capital intensity, funding
and per-share value. Missing facts limit confidence; they are not adverse.
First assess cores, then classify that same business in classifications. Each
*_claim_slots array contains zero-based indices into this ticker's cores.claims
array. Only cite actual returned claims whose original parents have the matching
classification_source_permissions (archetype versus tier). No cross-ticker
claims, missing facts or confidence warnings as tier support. The backend binds
the actual atomic IDs; do not invent claim IDs or output legacy claim-ref fields.
If no qualified tier evidence, return UNRESOLVED with no tier slots; this does
not prevent evidenced business classification. Cite original filing context or
original sources used by this response's business_assessment facets for
archetype_context_refs; these refs do not grant tier or directional authority.
Keep independent of pricing, technical timing and individual holdings.
Write archetype_rationale in complete Korean sentences, aiming for 350–500
characters within the existing 600 limit: classification driver, material
counterargument and concrete reassessment condition, rather than repeating all
facets. Finish the conclusion before adding detail; never truncate a sentence.
The shorter tier rationale explains only eligible tier.'''

CORE_S1_VALUATION = '''VALUATION ASSUMPTION REVIEW
For each subject review every family actually opened in its
valuation_method_reviews schema. PROPOSAL_REVIEW_REQUIRED means the original
denominator is available for review, not an established value range. Source-
unavailable families are handled by code and have no model review branch;
if the subject's review object has no eligible keys, leave it empty.
Keep the supplied denominator, subject, fiscal/publication dates, period, share
basis, scope, currency and units. FY1 is a dated estimate, reported EPS and BPS
are distinct; unknown-period provider input is sensitivity-only. Do not derive
EPS from a multiple, turn book into tangible book or treat ordinary-share
figures as traded-share denominators without owner eligibility.
Use exact source-business aliases for valuation driver/counterevidence, original
IDs for business facets. Follow reference_guide where present. Business context
anchors interpretation and scenario reasoning; it does not establish a new fact,
direction, denominator, observed comparable or valuation authority.

Start with representative earning power or recoverability of attributable book,
cash conversion, reinvestment and funding. Identify the material adverse driver
and favorable counterpoint. Test whether the owned denominator is a meaningful
conditional starting point, what might bound plausible downside and what would
invalidate the scenario. A forecast's future realization, exact normalized EPS,
independent peers, an unrelated missing field, payout formula, historical price
multiples or intentionally absent quote are not universal prerequisites.
When the supplied evidence supports an economic mechanism, explain the
low/base/high assumptions as conditional analyst judgments, not observations.
The cited source must support the mechanism; it need not independently report
or prove the hypothetical parameter's exact value. Explain why the relative
magnitudes follow from compatible economics and which risk enters an earnings
level versus durability/required compensation. A directional explanation with
an arbitrary discount is insufficient. Do not count the same risk twice.
Put exact assumptions only in the existing typed fields, not prose. Give each
boundary's economic rationale, original driver_refs and counterevidence_refs
and invalidation as permitted by the schema; each boundary rationale and
invalidator stays within 160 characters where those fields exist. A missing
nested subject inherits the catalog subject. No numeric value or candidate
price in qualitative prose.

For BOOK, assess returns, recovery, reinvestment, asset quality and funding on
attributable capital. Asset downside stress is not automatically ongoing business
value. Par book is not a neutral default; explain the economics of its discount
or premium. Compare supported earnings/book mechanisms when both are available.
Do not substitute book merely because a forecast is uncertain or force earnings
where the original is unrepresentative. For ECONOMIC_MECHANISM, use only the
schema-authorized FY1 or BOOK formula, not REPORTED_EPS. Explain conditional
payout or sustainable ROE, growth, required return and their support, opposing
evidence and invalidators; keep the schema/owner units and validity constraints,
including positive required return, required-return minus growth spread and
formula numerator; growth may be negative within existing bounds. Actual
distribution, borrowing and market rates need supplied facts; conditional parameters are not observed rates. A forecast
or mechanism is not a promise. COMPARABLE_MULTIPLES requires supplied comparable
evidence of the exact matching role/range. Never invent peers, benchmark
multiples, default sector factors, normal earnings or rates from memory.
Use basis_refs only for owned COMPARABLE_MULTIPLES; otherwise empty.
ARBITRARY_SENSITIVITY represents unexplained inputs only, never a supported
range; do not use arbitrary sensitivity just to create a candidate.

After considering the allowed alternatives, if no defensible conditional range
can be bounded, use the existing not_proposed branch: NOT_SUITABLE if supplied
evidence establishes unsuitability, or INSUFFICIENT_EVIDENCE for a material
unresolved gap. Name the decisive unresolved assumption, relevant supplied
support/opposition and evidence that could resolve it, not a generic checklist.
A denominator that exists is not missing. No proposal quota or penalty for a
justified decline. Failure of one method does not disqualify another. The backend
computes conditional values; INVESTMENT_DECISION evaluates those results.'''

CORE_S1_MULTI = '''MULTI_SOURCE (only subject with this valuation_source_policy)
Use listed provider-reported denominators as labelled inputs; missing official
reconstruction is not a universal veto. Use denominator_review where present
to compare eligible sources and justify the chosen basis. Filing limits apply to
that filing method. Provider TTM and verified filing EPS differ; preserve source
disagreement. An owned weighted trailing EPS derivation is not four directly
reported quarterly EPS values. No direct FY1 does not preclude reported EPS.
Never infer a fourth-quarter EPS by subtraction, annualize quarterly EPS, turn
a later year into FY1 or use incompatible depositary-share basis.
BUSINESS_JUDGMENT is permitted only where schema-authorized. First test fixed
original EPS with an economically grounded low/base/high multiple. Where
uncertainty primarily affects earnings and the schema offers eps_factors for
BUSINESS_JUDGMENT on FY1 or reported annual/TTM EPS, a positive factor at each
boundary expresses conditional earnings relative to the SAME original EPS
(1 means unchanged). Do not change supplied EPS; the backend computes original
EPS times factor times PER. Explain the mechanism in eps_factors.rationale,
and the factor and multiple magnitude in boundary_rationales with eligible
driver_refs and counterevidence_refs. Separate temporary margin/unusual-income
effects on earnings from durability/capital costs affecting PER. If a factor
cannot be defended, consider fixed-EPS multiples or another eligible method;
decline if still unsupported. Growth assumptions must account for reinvestment.
Absent numerical normalization from Source or payout formula does not itself
prevent BUSINESS_JUDGMENT. No industry-wide multiplier, default factor, method
hierarchy or backsolving a desired price.'''

CORE_S1_BASIS = '''BASIS_REVIEW (only subject with valuation_assumptions.basis_review)
Use its same-scope reported ratios and owned denominator to test the economic
starting point and material downside. Ratios are context-only arithmetic, not
forecast, normalized profit, sustainable ROE or new evidence IDs. Explain which
observed ratio helps bound earnings versus separate persistence, funding or
return compensation. Cite original source-business refs; a missing ratio is
not itself a prerequisite or a reason to decline.'''

CORE_S1_REPORTED_TTM = '''REPORTED TTM REVIEW (only subject with an eligible reported TTM EPS denominator)
Separate temporary margin benefit and working-capital timing from recurring
cash conversion. Explain which mechanism affects the range or prevents even a
conditional downside and which concrete operating evidence could resolve a
decline. Do not extrapolate one quarter or require a forecast.'''

CORE_S1_REPORTED_BRIDGE = '''REPORTED ECONOMIC REVIEW (only subject with reported_review_index)
For material improvement/deterioration use a supplied matched period/value/unit
pair where relevant, attribute a stated cause to its filing, and explain the
strongest contrary fact and durability check. Use pertinent evidence, not an
inventory of figures; no support means unresolved. Context-only refs have no
independent directional, valuation-denominator or comparable authority; the
exact source-business alias may anchor conditional assumption reasoning only.
For mergers separate completion, actual consolidation, pro forma, explicitly
reported organic basis, realized vs expected synergies, and incurred vs estimated
integration costs; do not quantify an unproven effect.'''


# Revision 1.1 calibrates valuation reasoning without changing any authority,
# data, schema, owner, or output field. The complete S1 blocks above stay
# byte-identical for retained requests. The fresh header has its own marker.
CORE_FRESH_PROMPT_REVISION = 's1.2'
CORE_S11_PREFIX = CORE_S1_PREFIX + ' (Assumption calibration revision 1.1.)'
CORE_S11_POLICY = CORE_S1_POLICY.replace(CORE_S1_PREFIX, CORE_S11_PREFIX, 1)
CORE_S11_VALUATION = CORE_S1_VALUATION.replace(
    """The cited source must support the mechanism; it need not independently report
or prove the hypothetical parameter's exact value. Explain why the relative
magnitudes follow from compatible economics and which risk enters an earnings
level versus durability/required compensation. A directional explanation with
an arbitrary discount is insufficient. Do not count the same risk twice.""",
    """The cited source must support the mechanism, not prove its hypothetical value.
Explain why the chosen base level fits the earning power or attributable book
economics, not just why the downside is lower than the upside. Explain why the
width fits the scale of the evidenced risks and recovery potential. An earnings
multiple can imply an earnings yield (not required equity return); a book
multiple can express a premium or discount tied to returns and recoverability.
Use defensible conditional judgment, not a mandated formula or exact benchmark.
Separate risk to the earnings level from durability/required compensation; do
not count the same risk twice. Compatible methods of the same multiple type
may share a multiple framework when economically justified. Explain what each
denominator tests; shared assumptions are not independent corroboration.
No forced diversity.""", 1)
CORE_S11_MULTI = CORE_S1_MULTI.replace(
    """EPS times factor times PER. Explain the mechanism in eps_factors.rationale,
and the factor and multiple magnitude in boundary_rationales with eligible
driver_refs and counterevidence_refs. Separate temporary margin/unusual-income
effects on earnings from durability/capital costs affecting PER.""",
    """EPS times factor times PER. Explain why the adjustment mechanism AND its scale
fit the supplied earnings evidence in eps_factors.rationale. Where available,
use compatible reported profit/component sizes or same-scope ratios to judge
whether the conditional change is small or material. Do not extrapolate a
quarter to annual EPS or present an incomplete bridge as normalized earnings.
Explain factor and multiple magnitudes in boundary_rationales with eligible
driver_refs and counterevidence_refs. Separate temporary margin/unusual-income
effects on earnings from durability/capital costs affecting PER.""", 1)


# S1.2 adds only a bounded, source-derived prompt appendix when admissible.
# S1.1 and prior prompt revisions remain exact retained assembly paths.
CORE_S12_PREFIX = CORE_S1_PREFIX + ' (Assumption calibration revision 1.2.)'
CORE_S12_POLICY = CORE_S11_POLICY.replace(CORE_S11_PREFIX, CORE_S12_PREFIX, 1)

def _slots(*, minimum=0, maximum=6, claim_count=8):
    return dict(type='array', items=dict(type='integer', enum=list(range(claim_count))),
                minItems=minimum, maxItems=maximum, uniqueItems=True)


def require_business_input_isolation(value):
    """Refuse accidentally copied quote, chart or personal-context subtrees."""
    require_direction_isolation(value)

    def visit(node):
        if isinstance(node, dict):
            if {str(key).lower() for key in node} & _PRICE_INPUT_FIELDS:
                raise ValueError('business_core_price_technical_personal_input_leak')
            for child in node.values():
                visit(child)
        elif isinstance(node, (list, tuple)):
            for child in node:
                visit(child)
        elif isinstance(node, str) and node.lstrip().startswith(('{', '[')):
            try:
                decoded = json.loads(node)
            except (ValueError, TypeError):
                return
            if isinstance(decoded, (dict, list)):
                visit(decoded)

    visit(value)


def classification_row_schema(context, *, claim_count=8):
    """A new wire representation; permissions are checked again after CORE binds."""
    if type(claim_count) is not int or not 1 <= claim_count <= 8:
        raise ValueError('business_core_claim_slot_schema_bound')
    obj, enum, string = domain.c.schemas.obj, domain.c.schemas.enum, domain.c.schemas.string
    common = dict(
        archetype=enum([item.value for item in Archetype]),
        archetype_confidence=enum([item.value for item in Confidence]),
        archetype_supporting_claim_slots=_slots(minimum=1, claim_count=claim_count),
        archetype_rationale=string(maximum=600),
        tier_rationale=string(maximum=600),
        directional_data_quality_judgment=_quality_judgment_schema(context),
        classification_summary=string(maximum=700),
        archetype_context_refs=domain.c.schemas.refs(context.get('archetype_context_refs', ()), 0, 4),
    )
    permissions = context.get('classification_source_permissions', {})
    tiers = ([ValuationRegimeTier.CONSERVATIVE, ValuationRegimeTier.BASE,
              ValuationRegimeTier.PREMIUM] if permissions.get('tier_source_refs') else [])
    branches = []
    for tier in (*tiers, ValuationRegimeTier.UNRESOLVED):
        unresolved = tier == ValuationRegimeTier.UNRESOLVED
        properties = dict(common, valuation_regime_tier=enum([tier.value]),
            tier_supporting_claim_slots=_slots(minimum=0 if unresolved else 1,
                maximum=0 if unresolved else 6, claim_count=claim_count))
        branches.append(obj(properties))
    return {'anyOf': branches}


def classification_input(session, ticker, *, include_reported_per_share=False):
    """Expose original non-price evidence before model-selected claims exist.

The ordinary A preflight requires already accepted claims. Its source-only
builder/filter are used here without claiming a completed A admission. The full
preflight still runs on the model's actual claims during acceptance.
"""
    chain, catalog, subject = session.chains[ticker], session.catalogs[ticker], session.subjects[ticker]
    data = session.prepared[ticker]
    base = build_pass_a_subject_context(
        context={'evidence_packets': [{'ticker': ticker, 'evidence': subject['decision_evidence']}]},
        ticker=ticker, catalog=catalog, source_use_view=chain['projection'],
        source_use_binding=chain['binding'], source_use_expectation=chain['expectation'],
        source_generation_id=session.source_gen, execution_generation_id=session.gen,
        require_source_use=True,
    )
    filtered = build_r1_pass_a_context(base, source_packet=subject)
    prohibited = set(data['source_authority']['pass_a_visibility_exclusions'])
    visible = {row['ref_id'] for row in filtered['eligible_non_price_evidence']}
    if visible & prohibited or pass_a_leakage_scan([filtered])['status'] != 'PASS':
        raise ValueError('business_core_classification_input_price_or_visibility_leak')
    exclusions = {}
    filings = pre.pass_a_filing_context(data['view'], filtered, exclusions=exclusions,
                                       prohibited_refs=prohibited,
                                       include_reported_per_share=include_reported_per_share)
    permissions = chain['projection'].get('source_permissions', ())
    # The full owner projection keeps authoritative records in source_records;
    # the model projection exposes source_permissions as a list.
    if not permissions:
        permissions = filtered.get('source_use_projection', {}).get('source_permissions', ())

    def permitted(use):
        return sorted(row['ref_id'] for row in permissions
            if row.get('ref_id') in visible
            and use in set(row.get('allowed_uses', ())) - set(row.get('prohibited_uses', ())))

    refs = visible | {row['ref_id'] for row in filings if not (
        isinstance(row.get('observation'), dict)
        and row['observation'].get('classification') == 'SOURCE_SELECTION_DIAGNOSTIC')}
    result = dict(ticker=ticker,
        eligible_non_price_evidence=deepcopy(filtered['eligible_non_price_evidence']),
        filing_context_only=deepcopy(filings),
        data_quality_catalog=deepcopy(filtered['data_quality_catalog']),
        business_evidence_quality_state=deepcopy(filtered['business_evidence_quality_state']),
        classification_source_permissions=dict(
            archetype_source_refs=permitted('PASS_A_ARCHETYPE'),
            tier_source_refs=permitted('PASS_A_VALUATION_TIER')),
        archetype_context_refs=sorted(refs),
        claim_reference_rule='ZERO_BASED_SLOTS_IN_SAME_SUBJECT_CORES_CLAIMS',
    )
    require_direction_isolation(result)
    return result


def _reference_valuation_copies(context):
    """Keep one economic observation per alias in a fresh, expanded filing request.

    Full evidence stays in the backend bundle. Only omit a duplicate payload
    if the same ticker's visible economic observations resolve it exactly.
    """
    from app.services.reported_earnings_context import DART_VERSION, has_sec_earnings
    economic = context.get('economic_context') or {}
    if not (has_sec_earnings(economic) or any(
            row.get('kind') == 'REPORTED_OPERATING_CONTEXT_ONLY'
            and (row.get('observation') or {}).get('selection_version') == DART_VERSION
            for row in economic.get('observations', ()))):
        return
    observations = economic['observations']
    by_ref = {r['ref_id']: r for r in observations}
    if len(by_ref) != len(observations):
        return
    valuation = context['valuation_assumptions']
    for item in valuation['evidence']:
        refs = item['source_refs']
        if (len(refs) == 1 and refs[0] in by_ref and by_ref[refs[0]] == item['observation']
                and item['ref_id'] == 'source-business:' + digest(item['observation'])):
            del item['observation']
    valuation['reference_guide'] = (
        'Look up each source_refs ID in this ticker’s economic_context.observations. '
        'Use the matching source-business ref_id for valuation evidence, and original IDs for business facets.')


def _classification_guidance_once(core_prompt, classification_guidance, shared_guidance):
    """Keep the exact shared business-quality block once in fresh CORE guidance."""
    suffix = '\n' + shared_guidance
    if shared_guidance and core_prompt.endswith(suffix) and classification_guidance.endswith(suffix):
        return classification_guidance[:-len(suffix)]
    return classification_guidance


def retained_core_prompt_revision(prompt):
    """Recognize known prompt revisions from a verified retained request.

    This identifies a possible rebuild path only. The resume owner still verifies
    parent provenance and requires exact full payload equality before replay.
    """
    from app.services.business_quality_guidance import BUSINESS_QUALITY_GUIDANCE
    header, delimiter, _ = prompt.rpartition('\nFROZEN_CONTEXT:\n')
    if not delimiter:
        raise ValueError('unknown_retained_core_prompt_revision')
    if header.startswith(CORE_S12_PREFIX + '\n'):
        return CORE_FRESH_PROMPT_REVISION
    if header.startswith(CORE_S11_PREFIX + '\n'):
        return 's1.1'
    if header.startswith(CORE_S1_PREFIX + '\n'):
        return 's1'
    if header.startswith(domain.c.schemas.CORE_PROMPT + '\n'):
        count = header.count(BUSINESS_QUALITY_GUIDANCE)
        if count in (1, 2):
            return 's0' if count == 1 else 'pre-s0'
    raise ValueError('unknown_retained_core_prompt_revision')


def _historical_core_prompt(contexts, regular, method_prompts, valuation_inputs, revision):
    """Exact pre-S0/S0 text for verified retained-prefix revalidation only."""
    from app.services.business_quality_guidance import BUSINESS_QUALITY_GUIDANCE
    core_prompt = domain.c.schemas.CORE_PROMPT
    classification_guidance = domain.c.schemas.A_BUSINESS_GUIDANCE
    if revision == 's0':
        classification_guidance = _classification_guidance_once(
            core_prompt, classification_guidance, BUSINESS_QUALITY_GUIDANCE)
    prompt = '\n'.join((core_prompt, classification_guidance,
                        domain.c.LIMIT_PROMPT, PROMPT, *method_prompts))
    if any(row.get('valuation_assumptions', {}).get('capital_cost_context') for row in regular.values()):
        from app.services.business_valuation_basis import CAPITAL_COST_GUIDANCE
        prompt += '\n' + CAPITAL_COST_GUIDANCE
    from app.services.business_quality_guidance import filing_coverage_guidance, operating_bridge_guidance
    if any(valuation_inputs.get(t, {}).get('reported_yield_review')
           for t in regular):
        prompt += '\n' + (
            'For reported TTM EPS, distinguish temporary margin benefits and working-capital timing '
            'from recurring cash conversion. Explain which mechanism changes the range or prevents '
            'even a downside assumption. Identify a concrete operating observation that would resolve '
            'a decline. Do not extrapolate one quarter or require a forecast for this method.')
    if regular:
        prompt += '\n' + operating_bridge_guidance(regular)
    if guidance := filing_coverage_guidance(contexts):
        prompt += '\n' + guidance
    from app.services.reported_earnings_context import guidance_for as earnings_guidance
    if guidance := earnings_guidance(contexts):
        prompt += '\n' + guidance
    if any(row.get('economic_context', {}).get('reported_review_index') for row in regular.values()):
        prompt += '\n' + pre.REPORTED_ECONOMIC_REVIEW_PROMPT
    return prompt


def _fresh_core_prompt(contexts, regular, method_schemas, valuation_inputs,
                       *, revision=CORE_FRESH_PROMPT_REVISION):
    """Assemble one role-scoped block per applicable feature; never alter inputs.

    S1 and S1.1 are exact retained guidance; S1.2 is the fresh policy.
    """
    from app.services.business_quality_guidance import filing_coverage_guidance, operating_bridge_guidance
    from app.services.reported_earnings_context import guidance_for as earnings_guidance
    from app.services.valuation_method_owner import MULTI_SOURCE_POLICY
    from app.services.business_valuation_basis import CAPITAL_COST_GUIDANCE
    from app.services.integrated_investment_decision import FOLLOWING_EPS_GUIDANCE

    if revision == 's1':
        policy, valuation, multi = CORE_S1_POLICY, CORE_S1_VALUATION, CORE_S1_MULTI
    elif revision == 's1.1':
        policy, valuation, multi = CORE_S11_POLICY, CORE_S11_VALUATION, CORE_S11_MULTI
    elif revision == CORE_FRESH_PROMPT_REVISION:
        policy, valuation, multi = CORE_S12_POLICY, CORE_S11_VALUATION, CORE_S11_MULTI
    else:
        raise ValueError('unknown_retained_core_prompt_revision')
    blocks = [policy]
    if regular:
        blocks.extend((CORE_S1_BUSINESS, domain.c.schemas.DOCUMENT_LABEL_RULE,
                       CORE_S1_CLASSIFICATION))
    if len(regular) != len(contexts):
        blocks.append('LIMITATIONS (only subjects with decision_mode UNKNOWN_LIMIT; '
                      'these rules do not apply to EVIDENCE_BASED subjects or unavailable '
                      'individual valuation families).\n' + domain.c.LIMIT_PROMPT)
    if method_schemas:
        if any(row.get('properties') for row in method_schemas.values()):
            blocks.append(valuation)
        else:
            blocks.append('All requested valuation_method_reviews rows have no eligible keys. '
                          'Return the empty review objects specified by the schema; the backend '
                          'reports unavailable families. Do not invent a review or denominator.')
        eligible_valuation = [row['valuation_assumptions'] for ticker, row in regular.items()
                              if method_schemas.get(ticker, {}).get('properties')]
        if any(row.get('valuation_source_policy') == MULTI_SOURCE_POLICY for row in eligible_valuation):
            blocks.append(multi)
        if any(row.get('basis_review') for row in eligible_valuation):
            blocks.append(CORE_S1_BASIS)
        if any(row.get('following_eps') for row in eligible_valuation):
            blocks.append('FOLLOWING_EPS (only subject with valuation_assumptions.following_eps).\n'
                          + FOLLOWING_EPS_GUIDANCE)
        if any(row.get('capital_cost_context') for row in eligible_valuation):
            blocks.append('CAPITAL_COST (only subject with valuation_assumptions.capital_cost_context).\n'
                          + CAPITAL_COST_GUIDANCE)
        if any(valuation_inputs.get(t, {}).get('reported_yield_review')
               and method_schemas.get(t, {}).get('properties') for t in regular):
            blocks.append(CORE_S1_REPORTED_TTM)
    if regular:
        blocks.append('OPERATING BRIDGE (applicable admitted evidence only).\n'
                      + operating_bridge_guidance(regular))
    # The shared helper recurses for marker checks, but its bank_net_revenue
    # branch reads only a top-level economic_context. Pass the first actual
    # admitted bank comparative additionally to that read-only prompt helper;
    # leave the serialized ticker-keyed context and all shared helpers intact.
    bank_economic = next((row['economic_context'] for row in regular.values()
        if any(r.get('kind') == 'REPORTED_COMPARISON'
               and r.get('observation', {}).get('metric') == 'bank_net_revenue'
               for r in row.get('economic_context', {}).get('observations', ()))), None)
    filing_context = dict(regular, economic_context=bank_economic) if bank_economic else regular
    if guidance := filing_coverage_guidance(filing_context):
        blocks.append('FILING COVERAGE (only subjects with the matching admitted observations).\n'
                      + guidance)
    if guidance := earnings_guidance(regular):
        blocks.append('REPORTED EARNINGS (only subjects with the matching admitted index/observations).\n'
                      + guidance)
    if any(row.get('economic_context', {}).get('reported_review_index') for row in regular.values()):
        blocks.append(CORE_S1_REPORTED_BRIDGE)
    return '\n'.join(blocks)


def bind_magnitude_appendix(prompt, projected, schema):
    """Bind optional source arithmetic to the actual CORE wire context only."""
    if not prompt.startswith(CORE_S12_PREFIX + '\n'):
        return prompt
    from app.services.business_valuation_basis import magnitude_prompt
    methods = schema.get('properties', {}).get('valuation_method_reviews', {}).get('properties', {})
    if appendix := magnitude_prompt(projected, methods):
        return prompt + '\n' + appendix
    return prompt


def build_request_parts(session, spec):
    """Build the shared batch context/schema; the session owns capture/dispatch."""
    contexts, regular, classifications, method_schemas, method_prompts = {}, {}, {}, {}, []
    for ticker in spec['subjects']:
        if ticker in session.limitation_subjects:
            contexts[ticker] = session.limit_context(ticker)
            continue
        session.chain(ticker)
        context = deepcopy(session.prepared[ticker]['core_input'])
        context['authority'] = deepcopy(session.chains[ticker]['authority'])
        if context.get('economic_context'):
            context['economic_context'] = pre.with_reported_per_share_context(
                context['economic_context'], session.prepared[ticker]['view'])
            from app.services.reported_earnings_context import with_earnings_reference_index
            context['economic_context'] = with_earnings_reference_index(context['economic_context'])
            if review := pre.reported_economic_review(context['economic_context']):
                context['economic_context']['reported_review_index'] = review
            from app.services.decision_comparison_guidance import MARKER, VERSION
            context[MARKER] = VERSION
        context['classification_input'] = classification_input(session, ticker,
            include_reported_per_share=context.get('economic_context', {}).get(
                'reported_per_share_context_version') == pre.REPORTED_PER_SHARE_CONTEXT)
        from app.services.model_input_projection import FILING_OVERLAY_MARKER, FILING_OVERLAY_VERSION
        context[FILING_OVERLAY_MARKER] = FILING_OVERLAY_VERSION
        contexts[ticker] = regular[ticker] = context
        classifications[ticker] = classification_row_schema(context['classification_input'])
        from app.services.integrated_investment_decision import prepare_business_valuation
        valuation = prepare_business_valuation(session, ticker)
        if valuation is not None:
            if not hasattr(session, 'integrated_valuation_inputs'):
                session.integrated_valuation_inputs = {}
            session.integrated_valuation_inputs[ticker] = valuation['inputs']
            context['valuation_assumptions'] = valuation['model_context']
            _reference_valuation_copies(context)
            method_schemas[ticker] = valuation['schema']
            if valuation['prompt'] not in method_prompts:
                method_prompts.append(valuation['prompt'])
    schema = domain.c.schemas.core_schema(regular)
    schema['properties']['classifications'] = domain.c.schemas.obj(classifications)
    schema['required'].append('classifications')
    if method_schemas:
        schema['properties']['valuation_method_reviews'] = domain.c.schemas.obj(method_schemas)
        schema['required'].append('valuation_method_reviews')
    schema = domain.add_limits(schema, session.prepared, spec['subjects'])
    require_business_input_isolation(contexts)
    require_direction_isolation(schema)
    # Only the verified resume owner sets a retained revision; absent means new request.
    revision = getattr(session, 'retained_core_prompt_revision', CORE_FRESH_PROMPT_REVISION)
    valuation_inputs = getattr(session, 'integrated_valuation_inputs', {})
    if revision in ('pre-s0', 's0'):
        prompt = _historical_core_prompt(contexts, regular, method_prompts, valuation_inputs, revision)
    elif revision in ('s1', 's1.1', CORE_FRESH_PROMPT_REVISION):
        prompt = _fresh_core_prompt(contexts, regular, method_schemas, valuation_inputs,
                                    revision=revision)
    else:
        raise ValueError('unknown_retained_core_prompt_revision')
    return contexts, schema, prompt


def bind_classification(ticker, raw, core, context):
    """Resolve exact same-response indices; never repair, invent or deduplicate."""
    result, mapping = deepcopy(raw), {}
    claims = core['atomic_claims']
    for slot_field, ref_field in SLOT_FIELDS.items():
        if ref_field in raw:
            raise ResponseValidationError(['business_core_legacy_claim_refs_on_wire'])
        slots = raw.get(slot_field)
        if (not isinstance(slots, list) or len(slots) > 6
                or any(type(slot) is not int or not 0 <= slot < len(claims) for slot in slots)
                or len(set(slots)) != len(slots)):
            raise ResponseValidationError(['business_core_claim_slot_invalid'])
        refs = []
        for slot in slots:
            claim = claims[slot]
            if claim.get('ticker') != ticker:
                raise ValueError('business_core_atomic_subject_drift')
            ref = claim['claim_ref']
            refs.append(ref)
            mapping[str(slot)] = ref
        result[ref_field] = refs
        del result[slot_field]
    # Legacy A includes this field only when its owned context has facets or
    # filing context. An empty new-wire list has no decision to omit.
    if 'business_assessment' not in context:
        if result.get('archetype_context_refs'):
            raise ResponseValidationError(['business_core_context_refs_without_owned_context'])
        result.pop('archetype_context_refs', None)
    proof = dict(contract=SLOT_BINDING, ticker=ticker,
        derived_from_stage='BUSINESS_CORE', model_calls=0,
        original_classification_sha256=digest(raw), core_binding_sha256=core['binding_sha256'],
        slot_to_claim_ref=mapping, classification_sha256=digest(result))
    return result, proof


def _response_receipt(path, receipt, *, stage='pass-a'):
    durable_json(path, receipt, exclusive=True)
    if receipt.get('status') != 'PASS':
        errors = response_errors(receipt)
        if response_receipt_is_subject_error(receipt, stage=stage):
            raise ResponseValidationError(errors)
        raise ValueError('; '.join(errors) or 'business_core_owner_validation_failed')


def materialize_subject(session, ticker, core_raw, classification_raw, context, destination,
                        *, valuation_reviews=None):
    """Return both accepted views atomically; caller stores them only on success.

Source projection refreshes are local derivations of the same Source. All model
prose, adverse-materiality semantics, A language and source-use validators remain
owned by their existing functions.
"""
    destination = Path(destination)
    core = domain._model_output_call(domain.c.policy.materialize_core, CORE_OUTPUT_ERRORS,
        ticker, core_raw, context['metadata'], context['authority'], context.get('frozen_fact_fields'),
        economic_context=context.get('economic_context')
        if context.get('business_assessment_version') == 1 else None)
    session.chain(ticker, core['atomic_claims'])
    data = session.prepared[ticker]
    gate = pre.a_input(data['view'], session.catalogs[ticker], session.subjects[ticker],
        session.chains[ticker], data['source_authority'],
        business_assessment=core.get('business_assessment'),
        include_reported_per_share=context.get('economic_context', {}).get(
            'reported_per_share_context_version') == pre.REPORTED_PER_SHARE_CONTEXT)
    durable_json(destination/'classification-input-validation.json', gate['receipt'], exclusive=True)
    if gate['receipt'].get('status') != 'PASS':
        reasons = set(gate['receipt'].get('denial_reason_counts', {}))
        if reasons and reasons <= {'no_authorized_builder_eligible_claims',
                                   'typed_quality_filter_removed_all_claims',
                                   'parent_permission_intersection_has_no_decisive_a_use'}:
            raise ResponseValidationError(['business_core_no_eligible_classification_claim'])
        raise ValueError('business_core_classification_source_admission_failed')
    actual = gate['model_context']
    output, proof = bind_classification(ticker, classification_raw, core, actual)
    durable_json(destination/'classification-slot-binding.json', proof, exclusive=True)
    source_inputs = dict(catalog=session.catalogs[ticker], chain=session.chains[ticker],
        source_metadata=session.subjects[ticker]['decision_evidence'],
        source_generation_id=session.source_gen, execution_generation_id=session.gen)
    schema = owner.future_pass_a_batch_schema(subjects=[ticker], subject_contexts={ticker: actual},
                                             source_use_inputs={ticker: source_inputs})
    full = {'classifications': {ticker: output}}
    if owner.validate_json_schema(full, schema):
        raise ResponseValidationError(['business_core_classification_legacy_schema_reject'])
    rows, receipt = domain._model_output_call(owner.materialize_future_pass_a,
        A_MATERIALIZATION_OUTPUT_ERRORS, full, subjects=[ticker], subject_contexts={ticker: actual})
    _response_receipt(destination/'classification-materialization.json', receipt)
    identity = dict(generation_id=session.gen, packet_id='integrated-business-core-'+ticker,
        market=session.market, assessment_date=session.projected[session.market]['packet']['assessment_date'])
    envelope = owner.PassABatchOutput.model_validate(dict(
        contract='m12cq-pass-a-archetype-regime-v1', **identity, classifications=rows))
    args = session.args([ticker])
    args['source_catalogs'] = args.pop('catalogs')
    receipt = owner.validate_pass_a_batch(envelope, expected_identity=identity,
        subject_contexts={ticker: actual}, **args)
    _response_receipt(destination/'classification-semantic.json', receipt)
    _response_receipt(destination/'classification-language.json', owner.pass_a_output_leak_scan(full))
    result = dict(core=core, classification=rows[0], classification_context=actual,
                  slot_binding=proof, derived_from_stage='BUSINESS_CORE', model_calls=0)
    if ticker in getattr(session, 'integrated_valuation_inputs', {}):
        from app.services.integrated_investment_decision import validate_business_valuation
        result['valuation_review'] = domain._model_output_call(validate_business_valuation,
            B_METHOD_REVIEW_OUTPUT_ERRORS, session, ticker, valuation_reviews,
            core_output_sha256=digest(core_raw))
    elif valuation_reviews is not None:
        raise ResponseValidationError(['business_core_valuation_without_source_inputs'])
    return result
