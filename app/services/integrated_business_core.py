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
    prompt = '\n'.join((domain.c.schemas.CORE_PROMPT, domain.c.schemas.A_BUSINESS_GUIDANCE,
                        domain.c.LIMIT_PROMPT, PROMPT, *method_prompts))
    if any(row.get('valuation_assumptions', {}).get('capital_cost_context') for row in regular.values()):
        from app.services.business_valuation_basis import CAPITAL_COST_GUIDANCE
        prompt += '\n' + CAPITAL_COST_GUIDANCE
    from app.services.business_quality_guidance import filing_coverage_guidance, operating_bridge_guidance
    if any(getattr(session, 'integrated_valuation_inputs', {}).get(t, {}).get('reported_yield_review')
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
