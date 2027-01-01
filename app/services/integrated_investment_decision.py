"""One source-bound investment decision after price-blind business analysis.

BUSINESS_CORE supplies assumptions, the existing numeric owners calculate all
eligible scenarios, and one INVESTMENT_DECISION response selects and explains
company, holder and new-buyer views.  Schema templates are never accepted model
results and never grant dispatch authority.  The final B2-compatible view is
derived from that same response, using the actual company/structure selection.
"""
from copy import deepcopy
from itertools import product
from types import SimpleNamespace

from app.services import canonical_monitoring_domain as domain
from app.services import canonical_monitoring_input as pre
from app.services import new_buyer_input_owner as b1
from app.services import new_buyer_request_owner as b2
from app.services import new_buyer_compact_output as compact
from app.services import valuation_method_owner as methods
from app.services.integrated_valuation_policy import CURRENT_ONLY, current_only_projection
from app.services.integrated_decision_guidance import PREFERENCE_REVIEW, prompt_guidance, with_reason_descriptions
from app.services.integrated_tactical_comparison import project_unselected_comparison
from app.services.unified_snapshot_contract import digest, encoded
from app.services.valuation_method_scenarios import BOOK, FY1, Evidence, Subject
from app.services.unavailable_price_valuation import shadow_request_context
from app.services.model_subject_partition import (
    B_CALIBRATION_OUTPUT_ERRORS, B_DECISION_OUTPUT_ERRORS, B_METHOD_REVIEW_OUTPUT_ERRORS,
    B_TACTICAL_OUTPUT_ERRORS, ResponseValidationError, response_receipt_is_subject_error,
)
from scripts.m12ds_r2_ranges import materialize_ranges, valuation_policy
from scripts.m12cs_r1_provider_schema import project_provider_wire_schema

CONTRACT = 'integrated-investment-decision-v1'
BUSINESS_VALUATION = 'integrated-business-valuation-v1'
SOURCE_EVIDENCE_VERSION = 'business-source-observations-v1'
HOLDER_OPTIONS = 'integrated-holder-quantitative-options-v1'
FOLLOWING_EPS_GUIDANCE = '''following_eps is the next fiscal estimate from the SAME single KIS
house and vintage. Compare its implied direction with reported margins and cash
conversion: it may support or challenge the persistence assumed in FY1, but is
not independent corroboration or a precondition for using FY1. Consider what
operating result would reconcile that direction with the actual business record.
It supplies no evidence ID, consensus, normalized earnings, price, independent
corroboration, direction vote or alternative denominator. Do not quote new numbers.'''

ASSUMPTION_PROMPT = '''Review the eligible denominator families in valuation_assumptions.
Use only the original business observation references supplied there. Assess
representative earnings, cash conversion, reinvestment, funding and book quality.
For each eligible family provide either economically explained low/base/high
assumptions or a specific not_proposed reason. Assumptions are not observed facts.
Do not choose an investment action or introduce a quote, target or calculated
scenario value. The code will calculate the results and the later integrated
decision will assess them. A missing independent method does not disqualify
other methods. Keep the stated fiscal period and traded-share basis unchanged.
Provide concise complete Korean explanations and concrete opposing evidence.'''
ASSUMPTION_PROMPT += '''
For each family, distinguish the method registry's denominator availability from
the evidence needed to justify its assumptions. PROPOSAL_REVIEW_REQUIRED means
an owned denominator is available for review; it does not establish a value range.
When the supplied business observations support an economic mechanism, explain
how representative earnings or book quality, cash conversion and reinvestment
support the existing low/base/high assumption fields, and propose that method
with its exact denominator, drivers, opposing evidence and invalidators. Explain
the relevant payout or sustainable ROE, growth and required-return assumptions
as MODEL_ASSUMPTION, with their evidence limits. Do not treat an unrelated missing
field, absent historical ranges or the intentionally absent quote as a universal
reason to decline a separately supported method. No proposal quota applies.
When the material assumptions cannot be supported, use the existing not_proposed
branch and name the decisive gap in its rationale: earnings normalization,
economic support for the multiple or mechanism, or period/share-basis comparison.
State the available denominator honestly instead of calling it missing. Explain
the most relevant supplied supporting and opposing facts and what evidence would
resolve that specific gap; do not repeat a full checklist of unknowns. Use
INSUFFICIENT_EVIDENCE for a material unresolved gap, and NOT_SUITABLE when supplied
evidence establishes that the method is unsuitable. Source-unavailable families
are reported by the backend and have no invented model review branch.
Use COMPARABLE_MULTIPLES only with supplied owned comparable evidence of the
matching role. Do not invent peers, benchmark multiples, observed rates or
normal earnings from memory. A required return is a labelled, evidence-grounded
model assumption, not an observed market rate; explain its magnitude and limits.
Do not fill missing support with an arbitrary
sensitivity merely to create a candidate. Existing permission for a labelled
sensitivity does not make it a supported value range. Preserve the denominator,
period, units, reference ownership and all existing method-selection boundaries.'''
PROMPT = '''Make one coherent investment assessment from the supplied original
business evidence, accepted price-blind classification and code-calculated
valuation and technical scenarios. Return the company/holder decision and the
new_buyer_shadow review together; no subsequent model will reconcile them.
The decision.new_buyer_axis is the retained narrow legacy range-policy view.
The new_buyer_shadow field is the final economic new-buyer assessment under its
explicit source-qualified policy. A legacy WAIT caused only by absent historical
ranges must not veto a supported final economic assessment. Explain any real
economic disagreement; do not manufacture historical ranges.
Choose tactical_choice by economic purpose, actual anchors, horizon and obstacle
role, not maximum RR. All tactical options were calculated before this call.
Use only the option with that ID for final timing. Keep a first obstacle distinct
from an extended target and retain gap/confirmation risk; no implied stop order.
Review the supplied independently calculated method catalog. The assumptions
were produced in BUSINESS_CORE without a quote. You now see their numerical
results and current-price comparability, and may adopt or reject them.
Compare hold, proactive partial reduction and defensive reduction when relevant;
business deterioration is not the only reason for a general exposure review.
Unknown personal purpose, horizon and holdings remain unknown. Stock V1 may supply dated observations only. Ignore outside grades, priorities,
screening decisions and hypothetical trades. Form your own view from TM evidence.
Never fabricate quantities or rewrite Stock originals.
Carry material counterevidence and ordinary investment burdens forward, without
counting the same risk twice. Missing support for a current price differs from
proved overvaluation. State what earnings, cash or price condition would change
WAIT. Use current PER/PBR and explicitly labelled forward estimates; historical
PER/PBR distributions are not requested in this topology.
Schema-template placeholders are not previous accepted investment judgments.
Return only the requested JSON with complete Korean sentences.'''


def _sealed(value):
    return dict(value, receipt_sha256=digest(value))


def _verify(value, code):
    if value.get('receipt_sha256') != digest({k: v for k, v in value.items() if k != 'receipt_sha256'}):
        raise ValueError(code)


def _alias_business_denominators(inputs):
    """Expose only denominator meaning to CORE; keep original owner refs backend.

    The forward owner deliberately uses a quote-family namespace. Its qualified
    EPS value is useful for price-blind assumptions, but that namespace cannot
    enter business direction. A derived alias is exact and reversible; no source
    fact, owner receipt or evidence restriction is replaced.
    """
    result = {key: deepcopy(value) for key, value in inputs.items() if key != 'receipt_sha256'}
    result['source_input_receipt_sha256'] = inputs['receipt_sha256']
    aliases = {'business-denominator:' + digest(row): deepcopy(row) for row in inputs['denominators']}
    by_ref = {row['ref_id']: alias for alias, row in aliases.items()}
    if len(by_ref) != len(inputs['denominators']):
        raise ValueError('integrated_business_denominator_identity')
    result['denominators'] = [dict(deepcopy(row), ref_id=by_ref[row['ref_id']])
                              for row in inputs['denominators']]
    result['current_prices'] = {by_ref[ref]: deepcopy(value)
                                for ref, value in inputs['current_prices'].items()}
    for method in result['methods']:
        if 'denominator_refs' in method:
            method['denominator_refs'] = [by_ref[ref] for ref in method['denominator_refs']]
    result['business_denominator_aliases'] = aliases
    return result


def _verify_business_denominators(inputs):
    aliases = inputs.get('business_denominator_aliases', {})
    rows = {row['ref_id']: row for row in inputs['denominators']}
    if set(aliases) != set(rows) or len(rows) != len(inputs['denominators']):
        raise ValueError('integrated_business_denominator_alias_scope')
    for alias, original in aliases.items():
        if (alias != 'business-denominator:' + digest(original)
                or rows[alias] != dict(original, ref_id=alias)):
            raise ValueError('integrated_business_denominator_alias_changed')
    if set(inputs['current_prices']) != set(rows):
        raise ValueError('integrated_business_denominator_price_binding')


def prepare_business_valuation(session, ticker):
    """Return price-blind assumption input and its backend-only source binding."""
    source = session.fresh_stocks[ticker]
    security = source.get('preopen_source', {}).get('security')
    valuation = session.valuation_context(ticker)
    if security is None or source.get('valuation_view') is None or valuation is None:
        return None
    original = session.prepared[ticker]['core_input'].get('economic_context') or {}
    context = dict(ticker=ticker, valuation_context=valuation,
        source_evidence_binding=dict(ticker=ticker, source_generation_id=session.source_gen,
            core_input_sha256=digest(session.prepared[ticker]['core_input'])))
    multi_source = getattr(session, 'multi_source_valuation', False)
    blocked_refs = set()
    if multi_source:
        # Reuse the same exact subject/metric scope that B2 later applies.
        # Denominator aliases must not hide a source restriction from CORE.
        for row in session.source.get('census', {}).get('rows', ()):
            if row['ticker'] != ticker:
                continue
            if (row['canonical_security_id'] != security['canonical_security_id']
                    or row['source_generation'] != session.source_gen):
                raise ValueError('v2_blocker_subject_binding')
            if not (row['scope_level'] == 'METRIC_SCOPED' or
                    row['scope_level'] == 'BUSINESS_GLOBAL' and row['category'] == ['BUSINESS_SOURCE_QUALITY']):
                raise ValueError('v2_unreviewed_blocker_role')
            blocked_refs.update(row['affected_metric_refs'])
    inputs = methods.build_inputs(context=context, valuation_view=source['valuation_view'],
        security=security, assessment_date=session.projected[session.market]['packet']['assessment_date'],
        forward_view=session.source.get('forward_views', {}).get(ticker),
        include_reported_eps=multi_source, completed_price_state=source.get('current_price_state'),
        source_use_exclusions=blocked_refs)
    subject = Subject.model_validate(inputs['subject'])
    evidence, descriptions = [], []
    for observation in original.get('observations', ()):
        ref = observation.get('ref_id')
        if not ref:
            continue
        # The parent CORE input has already enforced business-only source use.
        # Context observations support assumptions but never become directional
        # claims or a denominator simply by appearing here.
        owned_ref = 'source-business:' + digest(observation)
        evidence.append(Evidence(subject=subject, ref_id=owned_ref, as_of=subject.assessment_date,
            role='BUSINESS_CONTEXT', owner_receipt_sha256=digest(observation)).model_dump(mode='json'))
        descriptions.append(dict(ref_id=owned_ref, role='BUSINESS_CONTEXT',
            source_refs=[ref], observation=deepcopy(observation)))
    inputs = _alias_business_denominators(inputs)
    inputs.update(evidence=evidence, business_descriptions=descriptions,
        assumption_stage='BUSINESS_CORE', source_business_evidence_version=SOURCE_EVIDENCE_VERSION)
    if methods.multi_source(inputs):
        inputs['multiple_stress_review'] = True
        # Fresh integrated runs opt into pre-decision arithmetic; retained
        # method bundles keep their original marker and replay semantics.
        from app.services.valuation_price_implications import EXPECTATION_VERSION
        inputs['price_implication_review'] = EXPECTATION_VERSION
        inputs['eps_factor_version'] = methods.EPS_FACTOR_VERSION
        from app.services.economic_review_context import trailing_eps_period
        if any(trailing_eps_period(row) for row in inputs['denominators']):
            inputs['reported_yield_review'] = True
        from app.services.business_valuation_basis import capital_cost_context
        # Only fresh valuation reviews with actual denominators; no market
        # direction input or independent rate acquisition.
        if inputs['denominators']:
            capital_cost = capital_cost_context(
                session.projected[session.market].get('context'),
                assessment_date=inputs['subject']['assessment_date'], market=session.market)
            if capital_cost is not None:
                inputs['capital_cost_context'] = capital_cost
    inputs = _sealed(inputs)
    visible = dict(subject=deepcopy(inputs['subject']),
        denominators=[methods.denominator_projection(row, business_only=True) for row in inputs['denominators']],
        methods=[{key: deepcopy(value) for key, value in row.items() if key != 'history_gate'}
                 for row in inputs['methods'] if row['method_id'] in methods.method_ids(inputs)],
        evidence=deepcopy(descriptions), scope='BUSINESS_ASSUMPTIONS_WITHOUT_MARKET_PRICE')
    if inputs.get('following_eps'):
        visible['following_eps'] = deepcopy(inputs['following_eps'])
    prompt = ASSUMPTION_PROMPT
    if methods.multi_source(inputs):
        visible['valuation_source_policy'] = methods.MULTI_SOURCE_POLICY
        if 'denominator_review' in inputs:
            visible['denominator_review'] = methods.denominator_review(
                inputs, inputs['denominators'], business_only=True)
        from app.services.business_valuation_basis import PROMPT as basis_prompt, build_basis_review
        if review := build_basis_review(descriptions, visible):
            visible['basis_review'] = review
        if inputs.get('capital_cost_context'):
            visible['capital_cost_context'] = deepcopy(inputs['capital_cost_context'])
        prompt += '\n' + basis_prompt
        prompt += '\n' + methods.MULTI_SOURCE_PROMPT + '''
Use denominator_review to compare eligible sources. Filing limits apply only to
that filing method. A provider TTM is distinct from verified filing EPS. When
both exist, explain which period and basis better represent earnings. No direct
FY1 does not preclude reported EPS. Never infer a fourth quarter by EPS subtraction,
annualize one quarter, turn a later year into FY1, or use issuer ordinary shares
for a depositary instrument without an eligible traded-share denominator.
Test whether uncertainty changes the defensible multiple or destroys the
denominator's usefulness. Keep the supplied EPS intact. Use fixed EPS when the
uncertainty is in the multiple. Where the schema offers eps_factors for a
BUSINESS_JUDGMENT on FY1 or reported annual/TTM EPS, you may instead model a
conditional earnings level at each boundary. Each positive factor is a ratio to
that same original EPS (1 means unchanged). The backend computes owned EPS times
factor times PER. Explain the mechanism in eps_factors.rationale and the size of
each factor and multiple in boundary_rationales using driver_refs and
counterevidence_refs. Separate margin or unusual-income effects on earnings from
durability and capital costs affecting PER. Do not discount the same risk twice,
invent a new EPS fact or extrapolate a quarterly gain. Use the fixed alternative
or decline when a factor cannot be supported. For growth, test reinvestment.
For each eligible earnings family, first test whether its owned EPS is
representative, identify actual temporary versus persistent profit/cash drivers,
then test an adverse earnings level or fixed-EPS multiple against those drivers. An estimate
is a conditional starting point, not a promise; future realization itself is not
a prerequisite. Where a plausible downside can be bounded, explain its economic
magnitude from the supplied evidence, not a generic precautionary discount, and
consider a conditional range. Where it cannot, identify which factor or multiple
cannot be bounded and why the supplied observations do not support its scale.
Do not require a numerical normalization from Source before considering judgement
on an eligible original EPS. A favorable or adverse decision is reserved for the
later investment review.
For book value, ask what shareholders can earn on or realize from the attributable
capital, accounting for reinvestment, asset quality, recovery and financing costs.
A book stress case may show asset downside without representing the value of an
ongoing profitable business. Explain which role the method serves and why the
boundary's discount or premium is economically sized: par book is not a neutral
fair-value assumption without support for returns relative to required return.
Compare supported earnings and book mechanisms when both are available. Do not
substitute book merely because a forecast is uncertain; do not force earnings
where it is unrepresentative. A missing exact normalized EPS, peer or payout
formula alone need not prevent BUSINESS_JUDGMENT. No industry-wide multiplier,
default factor or method hierarchy is imposed. Never backsolve a forecast or
force a price.'''
    if visible.get('following_eps'):
        prompt += '\n' + FOLLOWING_EPS_GUIDANCE
    return dict(inputs=inputs, model_context=visible, schema=methods.review_schema(inputs),
                prompt=prompt)


def validate_business_valuation(session, ticker, raw_reviews, *, core_output_sha256):
    """Calculate before DECISION; do not manufacture an accepted B judgment."""
    inputs = session.integrated_valuation_inputs[ticker]
    _verify(inputs, 'integrated_assumption_inputs_changed')
    _verify_business_denominators(inputs)
    if inputs.get('assumption_stage') != 'BUSINESS_CORE':
        raise ValueError('integrated_assumption_stage_required')
    if domain.owner.validate_json_schema(raw_reviews, methods.review_schema(inputs)):
        raise ResponseValidationError(['integrated_business_valuation_output_shape'])
    computed = domain._model_output_call(methods.compile_review_bundle,
        B_METHOD_REVIEW_OUTPUT_ERRORS, inputs, raw_reviews, accepted_b=None, context=None)
    return _sealed(dict(contract=BUSINESS_VALUATION, ticker=ticker,
        source_generation=session.source_gen, inputs=deepcopy(inputs), raw_reviews=deepcopy(raw_reviews),
        catalog=deepcopy(computed['catalog']), method_review_audit=deepcopy(computed['method_review_audit']),
        business_core_output_sha256=core_output_sha256, model_stage='BUSINESS_CORE',
        accepted_b_present=False, calculation_owner='valuation_method_scenarios.compile_method_catalog'))


def _bind_method_bundle(session, ticker, accepted, context):
    staged = getattr(session, 'integrated_valuation_reviews', {}).get(ticker)
    if staged is None:
        return None
    _verify(staged, 'integrated_business_valuation_changed')
    _verify_business_denominators(staged['inputs'])
    if (staged.get('contract') != BUSINESS_VALUATION or staged['ticker'] != ticker
            or staged['source_generation'] != session.source_gen or staged.get('accepted_b_present') is not False):
        raise ValueError('integrated_business_valuation_scope')
    result = methods.compile_review_bundle(staged['inputs'], staged['raw_reviews'],
        accepted_b=accepted, context=context)
    if (result['catalog'] != staged['catalog']
            or result['method_review_audit'] != staged['method_review_audit']):
        raise ValueError('integrated_predecision_calculation_drift')
    return result


def prepare_decision_context(session, ticker):
    """Reuse canonical source transforms, then select current-multiple policy."""
    cap = domain.c.policy.axis_capability(session.cores[ticker], session.chains[ticker],
        session.catalogs[ticker], session.subjects[ticker]['decision_evidence'])
    ctx, entries, _ = pre.b_input(session.prepared[ticker]['view'], session.catalogs[ticker],
        session.subjects[ticker], session.chains[ticker], session.arows[ticker], cap,
        business_assessment=session.cores[ticker].get('business_assessment'),
        current_diagnostic_details=True, include_reported_per_share=True)
    ctx = current_only_projection(ctx)
    if review := pre.reported_economic_review(ctx.get('economic_context', {})):
        ctx['economic_context']['reported_review_index'] = review
    # Source transformations are verified against original catalogs first.
    # Policy selection then operates on a copied, explicitly reduced catalog.
    eligible_subject, _, exclusions = pre.eligible_range_inputs(session.subjects[ticker],
        session.catalogs[ticker]['entry_catalog'], session.chains[ticker])
    subject = current_only_projection(eligible_subject)
    entries = current_only_projection(entries)
    ranges = valuation_policy(subject, session.arows[ticker],
        session.subjects[ticker]['security_valuation_basis_state'], historical_context_only=True)
    ranges['source_use_exclusions'] = exclusions
    ctx.update(r2_core_effects=session.cores[ticker]['effects'], r2_valuation=ranges,
               r2_eligible_range_catalog=entries, valuation_history_policy=CURRENT_ONLY,
               deterministic_fundamental_option=deepcopy(ranges['option']))
    schema = domain.c.decision_schema('EVIDENCE_BASED', cap, ranges, entries, {})
    assessment = ctx.get('economic_context', {}).get('business_assessment')
    if assessment is not None:
        schema = domain.c.schemas.with_business_reason_refs(schema, assessment)
    valuation = session.valuation_context(ticker)
    if valuation is not None:
        from app.services.provider_valuation_calibration_context import with_axis_refs
        ctx['valuation_context'] = valuation
        schema = with_axis_refs(schema, valuation)
    return dict(context=ctx, schema=schema, capability=cap, ranges=ranges, entries=entries)


def _pointer(parent, key):
    return parent + '/' + str(key).replace('~', '~0').replace('/', '~1')


def _restore_shared_context(value, shared):
    if isinstance(value, dict):
        if set(value) == {'same_integrated_input_path'}:
            pointer = value['same_integrated_input_path']
            if not isinstance(pointer, str) or not pointer.startswith('/'):
                raise ValueError('integrated_context_shared_pointer')
            selected = shared
            for token in pointer[1:].split('/'):
                token = token.replace('~1', '/').replace('~0', '~')
                selected = selected[int(token)] if isinstance(selected, list) else selected[token]
            return deepcopy(selected)
        return {key: _restore_shared_context(child, shared) for key, child in value.items()}
    if isinstance(value, list):
        return [_restore_shared_context(child, shared) for child in value]
    return deepcopy(value)


def _shared_company_context(context, shared):
    """Keep every semantic B input while representing exact copies once.

    The existing B projection removes only its audited backend details. Large
    exact repeats in that projection can point to already visible integrated
    input objects; a round trip proves that no value or reference was replaced.
    """
    from app.services.model_input_projection import project_context
    ticker = context['ticker']
    projected, audit = project_context('B', {ticker: context})
    original = projected[ticker]
    index, references = {}, {}

    def collect(node, path=''):
        if isinstance(node, (dict, list)):
            data = encoded(node)
            if path and len(data) >= 256:
                key = digest(node)
                if key not in index or len(path) < len(index[key]):
                    index[key] = path
            for key, child in (node.items() if isinstance(node, dict) else enumerate(node)):
                collect(child, _pointer(path, key))

    def substitute(node, path=''):
        if isinstance(node, (dict, list)):
            target = index.get(digest(node))
            if target:
                references[path or '/'] = dict(shared_path=target, value_sha256=digest(node))
                return {'same_integrated_input_path': target}
            if isinstance(node, dict):
                return {key: substitute(child, _pointer(path, key)) for key, child in node.items()}
            return [substitute(child, _pointer(path, key)) for key, child in enumerate(node)]
        return deepcopy(node)

    collect(shared)
    result = substitute(original)
    if _restore_shared_context(result, shared) != original:
        raise ValueError('integrated_context_exact_share_roundtrip')
    return result, dict(contract='integrated-exact-context-sharing-v1',
        projected_b_context_sha256=digest(original), shared_b_context_sha256=digest(result),
        exact_references=references, existing_projection=audit)


def _schema_sample(schema):
    """Deterministic nonaccepted template, solely to discover legal B2 branches."""
    if 'const' in schema:
        return deepcopy(schema['const'])
    if 'enum' in schema:
        return deepcopy(schema['enum'][0])
    if 'anyOf' in schema:
        return _schema_sample(schema['anyOf'][0])
    if schema.get('type') == 'object':
        return {key: _schema_sample(schema['properties'][key]) for key in schema.get('required', ())}
    if schema.get('type') == 'array':
        count = schema.get('minItems', 0)
        values = schema.get('items', {}).get('enum')
        return deepcopy(values[:count]) if values is not None else [_schema_sample(schema['items']) for _ in range(count)]
    if schema.get('type') in ('number', 'integer'):
        return schema.get('minimum', 0)
    if schema.get('type') == 'boolean':
        return False
    if schema.get('type') == 'null':
        return None
    return '미수락 스키마 표본이며 투자 판단이 아닙니다.'


def _buyer_request(session, ticker, accepted, context, bundle, *, observation_cache=None):
    from app.services.detailed_stock_message_service import kr_flow_model_context
    source = session.fresh_stocks[ticker]
    first = b1.build_request(settings=SimpleNamespace(newbuyer_qualified_valuation_shadow=True),
        context=shadow_request_context(context, source), accepted=accepted,
        core=session.cores[ticker], pass_a=session.arows[ticker], source_generation_id=session.source_gen,
        valuation_view=source['valuation_view'],
        forward_view=session.source.get('forward_views', {}).get(ticker),
        valuation_method_bundle=bundle,
        technical_flow_context=kr_flow_model_context(source, ticker=ticker, market=session.market,
            security_id=context['valuation_context']['security_id'], source_context=context))
    subject, legacy = first['subject'], []
    if observation_cache is not None and 'review' not in observation_cache:
        from app.services.technical_paths import build_review
        observation_cache['review'] = build_review(source, context, subject)
    for ref in subject['capability']['confidence'] + subject['capability']['quality']:
        claim = next(row for row in subject['frozen_business_claims'] if row['claim_ref'] == ref)
        effect = session.cores[ticker]['effects'][ref]
        legacy.append(dict(ticker=ticker, claim_ref=ref, effect=effect['effect'],
            existing_materiality=effect['materiality'], legacy_claim_sha256=digest(claim)))
    coverage, census = session.source['coverage'], session.source['census']
    return b2.build_request(enabled=True, v1_request=first, coverage=coverage, census=census,
        coverage_sha=coverage['receipt_sha256'], census_sha=census['receipt_sha256'],
        legacy_records=legacy, step2_quality=True, compact_wire=True,
        personal_holder_context=session.personal_holder_context,
        technical_review=(observation_cache or {}).get('review'),
        valuation_history_policy=CURRENT_ONLY)


def _require_buyer_scope(session, ticker, decision, context, request):
    semantic = b2.semantic_input(request)
    authority = semantic['authority_digests']
    expected = dict(core=digest(session.cores[ticker]), pass_a=digest(session.arows[ticker]),
                    accepted_b=digest(decision))
    if (semantic['ticker'] != ticker or semantic['source_generation'] != session.source_gen
            or context.get('valuation_context', {}).get('security_id', semantic['security_id'])
               != semantic['security_id'] or any(authority.get(key) != value for key, value in expected.items())):
        raise ValueError('integrated_decision_buyer_subject_binding')
    # The context hash may be the existing typed unavailable-price projection;
    # b1 owns and binds that exact adapter. Its economic meaning is not widened.
    return semantic


def _integrated_prompt(buyer_prompt):
    """Reuse axis rules with truthful scope for one simultaneous response."""
    from app.services.entry_structure_comparison import GUIDANCE as frozen_entry_guidance

    # This combined call chooses its own tactical option.  The legacy B2 text
    # describes a previously accepted Pass B and remains unchanged in B2 itself.
    buyer_prompt = buyer_prompt.replace(frozen_entry_guidance, '')
    buyer_prompt = buyer_prompt.replace(
        'Judge only the NewBuyer fundamental/valuation attractiveness in this frozen shadow request.',
        'For new_buyer_shadow, judge the NewBuyer fundamental/valuation attractiveness.')
    buyer_prompt = buyer_prompt.replace(
        'Legacy confidence/quality prose is intentionally absent. Do not recreate it or\n'
        'launder generic uncertainty into valuation evidence.',
        'Company-only confidence/quality context is visible in company_decision_context for its\n'
        'explicit company/Holder role. It supplies no NewBuyer global veto and must not be\n'
        'laundered into valuation evidence. Only the supplied typed NewBuyer blocker roles apply.')
    buyer_prompt = buyer_prompt.replace(
        'Core, Pass A, Overall, directional score and Holder are frozen.',
        'BUSINESS_CORE evidence and classification are fixed. Overall, directional score and\n'
        'Holder are the company fields you submit consistently in this same response.')
    return (PROMPT + '\nCOMPANY DECISION FIELDS — apply these rules to decision:\n'
        + domain.c.schemas.B_PROMPT + '\nNEW BUYER FIELDS — apply these rules only to new_buyer_shadow:\n'
        + buyer_prompt + '\nIn this reused axis guidance, frozen Overall/Holder means the decision '
        'you submit in this SAME response, not an earlier model judgment. Choose a tactical option, '
        'then evaluate the matching timing and scenario without changing its numbers. A '
        'same_integrated_input_path object refers to the EXACT value already present at that JSON Pointer '
        'in this input; read the referenced evidence and do not treat it as missing. Grouped source permissions '
        'apply to each original ref; same_native_field points to the unchanged provider indicator value.')


def _neutral_holder_wire(request):
    """Project holder arithmetic with no tactical alternative chosen yet."""
    private = deepcopy(b2.semantic_input(request).get('personal_holder_context'))
    if private is None or 'quantitative_context' not in private:
        return deepcopy(request['provider_request']['input'].get('personal_holder_context'))
    from app.services.exact_research_holder_quantitative import build_quantitative_context
    from app.services.model_input_projection import project_context

    private['quantitative_context'] = build_quantitative_context(private['projection'],
        private['quantitative_context']['reference_price'],
        completed_session=private['canonical_completed_session'])
    projected, _ = project_context('B2', {'personal_holder_context': private})
    return projected['personal_holder_context']


def _verify_holder_option(context, request, tactical_choice):
    """Prove selected holder arithmetic was present in the actual DECISION input.

    Historical inputs have no version marker. Their original bytes and existing
    derivation checks remain unchanged; this new guarantee is never backfilled.
    """
    version = context.get('holder_quantitative_input_version')
    if version is None:
        return
    wire = request['provider_request']['input'].get('personal_holder_context')
    if (version != HOLDER_OPTIONS or not isinstance(wire, dict)
            or 'quantitative_context' not in wire
            or context.get('personal_holder_context') != _neutral_holder_wire(request)):
        raise ValueError('integrated_holder_neutral_input_changed')
    options = context.get('tactical_options')
    if not isinstance(options, list):
        raise ValueError('integrated_holder_option_input_changed')
    choices = [row.get('tactical_choice') for row in options]
    selected = [row for row in options if row.get('tactical_choice') == tactical_choice]
    if (len(set(choices)) != len(choices) or len(selected) != 1
            or selected[0].get('personal_holder_quantitative_context') != wire['quantitative_context']
            or selected[0].get('selected_entry_scenario')
               != b2.semantic_input(request).get('selected_entry_scenario')):
        raise ValueError('integrated_holder_option_input_changed')


def _valuation_observation_refs(model_input):
    """Resolve cited aliases from this wire view alone, after all B2 restrictions."""
    catalog = model_input.get('valuation_method_catalog') or {}
    used = {fact['ref_id'] for c in catalog.get('candidates', ()) for fact in c.get('evidence', ())}
    used.update(ref for item in catalog.get('method_review_audit', ()) for ref in item.get('evidence_refs', ()))
    return {alias: ref for alias, ref in methods.visible_observation_aliases(model_input).items()
            if alias in used}


def _price_expectation_wire(context):
    """Compare the same non-authoritative evidence across template/selected wires."""
    economic = context.get('economic_context') or {}
    diagnostics = (context.get('valuation_method_catalog') or {}).get('economic_review_diagnostics') or {}
    # Do not include template-dependent candidate selection or tactical state.
    # Only the V2 diagnostic and source-owned paired economic context are common.
    from app.services.valuation_price_implications import EXPECTATION_VERSION
    price = diagnostics.get('price_implications') or {}
    price = price if price.get('version') == EXPECTATION_VERSION else None
    paired = economic.get('price_expectation_business_context')
    return price, paired


def _verify_price_expectation_wire(before, after):
    expected, actual = _price_expectation_wire(before), _price_expectation_wire(after)
    if expected != actual:
        raise ValueError('integrated_price_expectation_wire_changed')


def build(session, ticker):
    """Build one per-subject request with all calculated alternatives visible."""
    prepared = prepare_decision_context(session, ticker)
    ctx, b_schema = prepared['context'], prepared['schema']
    choices = b_schema['properties']['tactical_choice']['enum']
    overall_branches = list({branch['properties']['overall_direction']['enum'][0]: branch
        for branch in b_schema['properties']['overall']['anyOf']}.values())
    templates, branches, profiles = [], {}, {}
    # One shared set per stock, independent of the template/selected support.
    extra = dict(observation_cache={}) if ctx.get('native_technical_context') else {}
    for overall, choice in product(overall_branches, choices):
        raw = _schema_sample(b_schema)
        raw['overall'] = _schema_sample(overall)
        raw['tactical_choice'] = choice
        template_row = domain.c.schemas.normalize_decision(raw)
        bundle = _bind_method_bundle(session, ticker, template_row, ctx)
        request = _buyer_request(session, ticker, template_row, ctx, bundle, **extra)
        semantic = _require_buyer_scope(session, ticker, template_row, ctx, request)
        for branch in request['output_schema']['anyOf']:
            reduced, _ = compact.split_branch(branch)
            branches[digest(reduced)] = reduced
        profile = dict(tactical_choice=choice, timing=deepcopy(semantic['timing_context']),
            selected_entry_scenario=deepcopy(semantic.get('selected_entry_scenario')),
            entry_execution_context=deepcopy(semantic.get('entry_execution_context')),
            technical_structure_context=deepcopy(semantic.get('technical_structure_context')))
        private = request['provider_request']['input'].get('personal_holder_context') or {}
        if 'quantitative_context' in private:
            profile['personal_holder_quantitative_context'] = deepcopy(private['quantitative_context'])
            previous = profiles.get(choice)
            if previous is not None and (previous.get('personal_holder_quantitative_context')
                                         != profile['personal_holder_quantitative_context']):
                raise ValueError('integrated_holder_option_depends_on_company_template')
        profiles[choice] = profile
        templates.append(request)
    if not templates:
        raise ValueError('integrated_decision_has_no_legal_templates')
    first = templates[0]
    for template in templates[1:]:
        _verify_price_expectation_wire(first['provider_request']['input'],
                                       template['provider_request']['input'])
    model_input = deepcopy(first['provider_request']['input'])
    # None of these template-dependent labels is an upstream accepted judgment.
    for key in ('timing_context', 'timing_state', 'timing_refs', 'selected_entry_scenario',
                'entry_execution_context', 'technical_structure_context', 'authority_digests',
                'allowed_stances', 'allowed_wait_reasons', 'stance_capability'):
        model_input.pop(key, None)
    gate = model_input.get('business_gate') or {}
    for key in ('frozen_overall', 'base_business_gate_pass', 'v2_business_gate_pass',
                'quality_invalidates_required_support', 'receipt_sha256'):
        gate.pop(key, None)
    if 'economic_context' in model_input:
        model_input['economic_context'].pop('overall_reason_class', None)
        model_input['economic_context'].pop('business_reason_refs', None)
    holder = model_input.get('personal_holder_context') or {}
    if isinstance(holder.get('quantitative_context'), dict):
        # All selected-scenario arithmetic lives in its corresponding option.
        # Merely deleting selected_entry_scenario leaves that option's risk/P&L
        # calculations behind and falsely presents the first template as common.
        neutral = _neutral_holder_wire(first)
        if any(_neutral_holder_wire(template) != neutral for template in templates):
            raise ValueError('integrated_holder_neutral_context_depends_on_template')
        model_input['personal_holder_context'] = neutral
        model_input['holder_quantitative_input_version'] = HOLDER_OPTIONS
    model_input['tactical_options'] = list(profiles.values())
    project_unselected_comparison(model_input)
    if model_input.get('technical_review'):
        options = model_input['tactical_options']
        shared = options[0].get('technical_structure_context')
        if len(options)>1 and shared and all(o.get('technical_structure_context')==shared for o in options):
            model_input['shared_technical_structure_context'] = shared
            for option in options:
                option['technical_structure_context'] = {
                    'same_integrated_input_path':'/shared_technical_structure_context'}
    company, company_projection = _shared_company_context(ctx, model_input)
    model_input.update(integrated_contract=CONTRACT,
        company_decision_context=company,
        input_role='UNSELECTED_ALTERNATIVES_FOR_ONE_INTEGRATED_DECISION',
        company_decision_rules='Overall SELL cannot yield economic ATTRACTIVE; active risk keeps AVOID.')
    schema = domain.c.schemas.obj(dict(decision=b_schema,
        new_buyer_shadow={'anyOf': list(branches.values())}))
    schema = with_reason_descriptions(schema)
    wire, projection = project_provider_wire_schema(schema)
    # Full canonical schemas remain backend audit; the provider sees the single
    # closed combined response schema. Constants are filled only after selection.
    prompt = _integrated_prompt(first['provider_request']['prompt']) + prompt_guidance()
    method_inputs = b2.semantic_input(first).get('valuation_method_owner', {}).get('inputs', {})
    if methods.multi_source(method_inputs):
        prompt += '\n' + methods.MULTI_SOURCE_PROMPT
    if method_inputs.get('eps_factor_version') == methods.EPS_FACTOR_VERSION:
        if links := _valuation_observation_refs(model_input):
            model_input['valuation_observation_refs'] = links
        prompt += '\n' + PREFERENCE_REVIEW
        if model_input.get('valuation_method_catalog', {}).get(
                'economic_review_diagnostics', {}).get('denominator_review'):
            prompt += ('\nUse denominator_review to distinguish filing coverage, alternative reported '
                       'inputs, missing direct forecasts and completed-bar rejection. Explain the '
                       'binding limitation for the method in question. Do not invert a forward multiple, '
                       'substitute a different close or manufacture an ADS conversion.')
        prompt += ('\nWhere present, eps_factors and conditional_eps are scenario assumptions and their '
                   'derived values. Check earnings persistence separately from the multiple. Reject a '
                   'double discount of the same risk. Fixed-multiple change is relative to the original EPS. '
                   'Never use a scenario EPS as a reported EPS, estimate, current multiple or technical input.')
    if any('reported_yield_pct' in diag for diag in model_input.get('valuation_method_catalog', {}).get(
            'economic_review_diagnostics', {}).get('quote_diagnostics', ())):
        prompt += ('\nUse reported_yield_pct only as trailing EPS divided by a qualified economic quote. '
                   'Explain what may impair its persistence and what evidence could change the assessment. '
                   'It is neither a forecast nor a distribution. Do not quote new numbers, infer FY1 EPS, '
                   'or use it to invent a fair multiple, entry, or change in action.')
    if model_input.get('valuation_method_catalog', {}).get('economic_review_diagnostics', {}).get('following_eps'):
        prompt += '\n' + FOLLOWING_EPS_GUIDANCE
    if ctx.get('economic_context', {}).get('reported_review_index'):
        prompt += '\n' + pre.REPORTED_ECONOMIC_REVIEW_PROMPT
    if 'holder_quantitative_input_version' in model_input:
        prompt += ('\nThe root personal_holder_context contains arithmetic with no technical option selected. '
            'Each tactical_options item contains its own personal_holder_quantitative_context, calculated '
            'from that exact option. Compare the alternatives and use the arithmetic of your selected '
            'tactical_choice for personal_holder_review. Never mix one option\'s invalidation, target or '
            'position-risk calculations with another option. No option is a previous accepted choice.')
    return dict(context=model_input, schema=schema, provider_schema=wire,
        provider_schema_projection=projection, prompt=prompt,
        backend=_sealed(dict(contract=CONTRACT, ticker=ticker, source_generation=session.source_gen,
            prepared=prepared, company_context_projection=company_projection,
            template_schema_hashes=sorted(branches),
            model_input_sha256=digest(model_input), schema_sha256=digest(schema))))


def accept(session, ticker, raw, request, destination=None):
    """Validate one response and derive compatibility views without more calls."""
    backend = request['backend']
    _verify(backend, 'integrated_decision_request_changed')
    if (backend['ticker'] != ticker or backend['source_generation'] != session.source_gen
            or backend['model_input_sha256'] != digest(request['context'])
            or backend['schema_sha256'] != digest(request['schema'])):
        raise ValueError('integrated_decision_request_scope')
    errors = domain.owner.validate_json_schema(raw, request['schema'])
    if errors:
        raise ResponseValidationError(['integrated_decision_output_shape'])
    prepared = backend['prepared']
    ctx, cap = prepared['context'], prepared['capability']
    actual_cap = domain.c.policy.axis_capability(session.cores[ticker], session.chains[ticker],
        session.catalogs[ticker], session.subjects[ticker]['decision_evidence'])
    if cap != actual_cap:
        raise ValueError('integrated_decision_capability_drift')
    decision = raw['decision']
    from app.services.provider_valuation_calibration_context import validate_calibration_output
    calibration_context = session.valuation_context(ticker)
    calibration = (domain._model_output_call(validate_calibration_output, B_CALIBRATION_OUTPUT_ERRORS,
        decision, calibration_context) if calibration_context is not None
        else dict(status='NOT_APPLICABLE', reason='NO_PROVIDER_CALIBRATION_CONTEXT'))
    if calibration.get('status') not in ('PASS', 'NOT_APPLICABLE'):
        raise ValueError('integrated_calibration_validator_receipt')
    row, policy = domain._model_output_call(domain.c.validate_decision, B_DECISION_OUTPUT_ERRORS,
        decision, mode='EVIDENCE_BASED', cap=cap, valuation=prepared['ranges'], recovery={})
    if policy.get('status') != 'PASS':
        if response_receipt_is_subject_error(policy, stage='pass-b'):
            raise ResponseValidationError(policy['errors'])
        raise ValueError('integrated_decision_policy_receipt')
    entries = domain._model_output_call(materialize_ranges, B_TACTICAL_OUTPUT_ERRORS,
        prepared['ranges'], prepared['entries'], row['tactical_choice'])
    bundle = _bind_method_bundle(session, ticker, row, ctx)
    extra = dict(observation_cache={}) if ctx.get('native_technical_context') else {}
    buyer_request = _buyer_request(session, ticker, row, ctx, bundle, **extra)
    # Compare the same wire projection. Custody hashes intentionally remain
    # backend-only under the existing compact B2 projection.
    actual = buyer_request['provider_request']['input'].get('technical_review')
    if actual != request['context'].get('technical_review'):
        raise ValueError('integrated_technical_review_changed')
    _verify_price_expectation_wire(request['context'], buyer_request['provider_request']['input'])
    if actual:
        selected = row['tactical_choice']
        option = next((o for o in request['context']['tactical_options']
                       if o['tactical_choice']==selected), None)
        if not option or option['selected_entry_scenario'] != b2.semantic_input(buyer_request).get('selected_entry_scenario'):
            raise ValueError('integrated_review_scenario_changed')
    _require_buyer_scope(session, ticker, row, ctx, buyer_request)
    _verify_holder_option(request['context'], buyer_request, row['tactical_choice'])
    wire_output = {'new_buyer_shadow': deepcopy(raw['new_buyer_shadow'])}
    verdict, expanded, expansion = b2.evaluate_wire_output(wire_output, buyer_request,
        expected_request_sha256=buyer_request['request_sha256'])
    if verdict['status'] != 'PASS':
        raise ResponseValidationError(['integrated_decision_selected_branch_invalid', *verdict['errors']])
    # Existing B2 policy already prevents SELL->ATTRACTIVE and active-risk
    # relaxation. A narrow legacy WAIT may coexist with final ATTRACTIVE.
    final = expanded['new_buyer_shadow']['new_buyer']
    if ((row['new_buyer'] == 'AVOID' and final != 'AVOID')
            or (row['new_buyer'] == 'ATTRACTIVE' and final == 'AVOID')):
        raise ResponseValidationError(['integrated_decision_cross_axis_conflict'])
    receipt = _sealed(dict(contract='integrated-decision-derivation-v1', ticker=ticker,
        model_stage='INVESTMENT_DECISION', source_generation=session.source_gen,
        integrated_input_sha256=digest(request['context']), integrated_schema_sha256=digest(request['schema']),
        integrated_response_sha256=digest(raw), b_decision_sha256=digest(row),
        derived_b2_request_sha256=buyer_request['request_sha256'],
        derived_b2_output_sha256=digest(expanded), separate_b2_model_call=False,
        compatibility_view_only=True, calibration=calibration, policy=policy))
    accepted = dict(contract='production-b2-accepted-result-v2', status='PASS',
        ticker=ticker, request_sha256=buyer_request['request_sha256'], output=expanded,
        output_sha256=digest(expanded), wire_output=wire_output, wire_output_sha256=digest(wire_output),
        expansion_receipt=expansion, execution_origin='INTEGRATED_ANALYSIS_V1',
        separate_b2_model_call=False, integrated_derivation=receipt)
    b2.verify_accepted_output(accepted, buyer_request)
    return dict(b_row=row, b2_request=buyer_request, b2_accepted=accepted, receipt=receipt,
        b_context=ctx, capability=cap, ranges=prepared['ranges'], entries=entries,
        valuation_method_bundle=bundle)


def verify_derivation(raw, request, result):
    """Readback guard for a derived B2 view; no transport authorization is issued."""
    receipt = result['receipt']
    _verify(receipt, 'integrated_decision_derivation_changed')
    if (receipt['model_stage'] != 'INVESTMENT_DECISION' or receipt['separate_b2_model_call'] is not False
            or receipt['integrated_input_sha256'] != digest(request['context'])
            or receipt['integrated_schema_sha256'] != digest(request['schema'])
            or receipt['integrated_response_sha256'] != digest(raw)
            or receipt['b_decision_sha256'] != digest(result['b_row'])
            or receipt['derived_b2_request_sha256'] != result['b2_request']['request_sha256']
            or receipt['derived_b2_output_sha256'] != digest(result['b2_accepted']['output'])
            or result['b2_accepted']['integrated_derivation'] != receipt):
        raise ValueError('integrated_decision_derivation_mismatch')
    wire = result['b2_request'].get('provider_request', {}).get('input', {})
    if wire.get('technical_review') != request['context'].get('technical_review'):
        raise ValueError('integrated_technical_review_changed')
    _verify_price_expectation_wire(request['context'], wire)
    _verify_holder_option(request['context'], result['b2_request'], raw['decision']['tactical_choice'])
    return b2.verify_accepted_output(result['b2_accepted'], result['b2_request'])
