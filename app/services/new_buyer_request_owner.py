"""Default-OFF B2 v2 builder. Export only provider_payload(), never backend audit."""
from copy import deepcopy

from app.services import new_buyer_base_contract as v1
from app.services import new_buyer_compact_output as compact
from app.services import new_buyer_v2_contract as contract
from app.services import new_buyer_v2_policy as policy
from scripts.kis_eps_wire_calibration import digest, sealed
from scripts.m12cs_r1_provider_schema import (
    project_provider_wire_schema, scan_provider_structured_output_schema,
)


def _strings(value):
    if isinstance(value,str):
        yield value
    elif isinstance(value,dict):
        for key,item in value.items():
            yield key
            yield from _strings(item)
    elif isinstance(value,list):
        for item in value:
            yield from _strings(item)


def _link_reported_eps(reference, observations):
    """Allow comparison with period-labelled reported EPS, never equate it to provider TTM."""
    reported = []
    for item in observations:
        row = item.get('observation')
        if (item.get('kind') == 'REPORTED_ABSOLUTE_CONTEXT_ONLY' and isinstance(row, dict)
                and row.get('metric') == 'diluted_eps' and row.get('semantic') == 'us-gaap:EarningsPerShareDiluted'
                and row.get('unit') == 'USD/shares' and row.get('currency') == reference['currency']
                and row.get('source_document_id') and row.get('period_start') and row.get('period_end')):
            reported.append(item['ref_id'])
    if reported:
        for field in reference['direct']:
            if field['field'] == 'epsTTM':
                field['reported_diluted_eps_context_refs'] = reported
                field['period_equivalence'] = 'NOT_ESTABLISHED_PROVIDER_TTM_VS_REPORTED_DURATION'


def economic_price_diagnostics(official, model_input, blocked=()):
    """Describe source availability and existing selection gates after exact ref filtering."""
    result = dict(official=deepcopy(official), provider={})
    reference = model_input.get('provider_reference_context', {})
    direct = {r['metric']: r for r in reference.get('direct', ())}
    histories = {r['metric']: r for r in reference.get('history', ())}
    candidates = model_input.get('historical_price_context', {}).get('candidates', ())
    selectable = set(contract.selectable_candidate_ids(model_input))
    for method, row in result['official'].items():
        sample = row.pop('archive_history_sample', None)
        if sample and sample['archive_sha256'] not in blocked:
            result.setdefault('archive_history', {})[method] = sample
        per_share = row.get('reported_per_share')
        if per_share and set(blocked).intersection(
                (per_share.get('evidence_refs') or []) + (per_share.get('occurrence_ids') or [])):
            del row['reported_per_share']
            row.update(denominator_status='BASIS_UNRESOLVED',
                       reasons=sorted(set(row['reasons']) | {'SOURCE_USE_RESTRICTED'}))
        if row.get('diagnostic_version') == 'official-current-denominator-diagnostic-v1':
            basis = row.get('current_basis') or {}
            basis_refs = set(basis.get('evidence_refs', ())) | set(basis.get('occurrence_ids', ()))
            if basis_refs.intersection(blocked):
                row.pop('reported_per_share', None)
                row.update(denominator_status='BASIS_UNRESOLVED',
                    reasons=sorted(set(row.get('reasons', ())) | {'SOURCE_USE_RESTRICTED'}),
                    current_reasons=sorted(set(row.get('current_reasons', ())) | {'SOURCE_USE_RESTRICTED'}))
            for key in ('evidence_refs', 'occurrence_ids'):
                if key in basis:
                    basis[key] = [ref for ref in basis[key] if ref not in blocked]
        if 'filing_observations' in row:
            row['filing_observations'] = [r for r in row['filing_observations']
                if not {r['occurrence_id'], r.get('primary_sha256'), r.get('xml_sha256')} & set(blocked)]
        if 'book_observations' in row:
            row['book_observations'] = [r for r in row['book_observations']
                if not {r['occurrence_id'], r.get('primary_sha256')} & set(blocked)]
        denominator = v1.number(direct.get(method, {}).get('value'))
        window = histories.get(method, {}).get('recent_five_years') or {}
        provider = dict(
            denominator_status='MISSING' if denominator is None else
                               'QUALIFIED' if denominator > 0 else 'NONPOSITIVE',
            history_status='QUALIFIED' if window.get('price_sample_sufficient') else
                           'INSUFFICIENT' if method in histories else 'MISSING',
            denominator_occurrences=int(method in direct),
            history_observations=window.get('positive_periods', 0),
            reasons=[])
        if provider['denominator_status'] != 'QUALIFIED':
            provider['reasons'].append('PROVIDER_DENOMINATOR_' + provider['denominator_status'])
        if provider['history_status'] != 'QUALIFIED':
            provider['reasons'].append('PROVIDER_HISTORY_' + provider['history_status'])
        qualification = reference.get('economic_qualification') or model_input.get('provider_valuation_economic_qualification')
        decision = next((item for item in (qualification or {}).get('decisions', ())
                         if item['metric'] == method), None)
        if decision is not None:
            provider.update(economic_judgment_eligible=decision['judgment_eligible'], economic_status=decision['status'])
            if not decision['judgment_eligible']:
                provider['reasons'].append('PROVIDER_MULTIPLE_NOT_JUDGMENT_ELIGIBLE')
        result['provider'][method] = provider
        rows = [r for r in candidates if contract.price_method(r) == method]
        origins = ((row, 'OFFICIAL_PIT_WEEKLY'), (provider, 'PROVIDER_QUARTERLY_REFERENCE'))
        canonical_rows = [r for r in rows if r.get('origin', 'CANONICAL_HISTORICAL') == 'CANONICAL_HISTORICAL']
        if canonical_rows:
            canonical = dict(denominator_status='QUALIFIED', history_status='QUALIFIED')
            result.setdefault('canonical_history', {})[method] = canonical
            origins += ((canonical, 'CANONICAL_HISTORICAL'),)
        for detail, origin in origins:
            method_rows = [r for r in rows if r.get('origin', 'CANONICAL_HISTORICAL') == origin]
            detail.update(arithmetic_count=len(method_rows),
                          selectable_count=sum(r['candidate_id'] in selectable for r in method_rows))
    result.update(arithmetic_count=len(candidates), selectable_count=len(selectable),
                  selection_limits=contract.price_selection_limits(model_input))
    return result


def _price_expectation_enabled(model_input):
    from app.services.valuation_price_implications import EXPECTATION_VERSION
    inputs = (model_input.get('valuation_method_owner') or {}).get('inputs') or {}
    return inputs.get('price_implication_review') == EXPECTATION_VERSION


def attach_price_expectation_business_context(model_input):
    """Fresh V2 only, after the existing subject/quality/reference filtering."""
    if not _price_expectation_enabled(model_input) or 'economic_context' not in model_input:
        return
    from app.services.price_expectation_business_context import build_business_counterpoints, PROMPT_SUFFIX
    economic = model_input['economic_context']
    key = 'price_expectation_business_context'
    suffix = PROMPT_SUFFIX
    if key in economic or suffix in model_input['prompt_version']:
        raise ValueError('v2_price_expectation_context_duplicate')
    economic[key] = build_business_counterpoints(economic)
    model_input['prompt_version'] += suffix


def verify_price_expectation_business_context(model_input):
    from app.services.price_expectation_business_context import PROMPT_SUFFIX
    economic = model_input.get('economic_context')
    key = 'price_expectation_business_context'
    has_context = isinstance(economic, dict) and key in economic
    has_marker = PROMPT_SUFFIX in model_input.get('prompt_version', '')
    enabled = _price_expectation_enabled(model_input) and economic is not None
    if has_context != enabled or has_marker != enabled:
        raise ValueError('v2_price_expectation_context_marker')
    if enabled:
        from app.services.price_expectation_business_context import build_business_counterpoints
        if economic[key] != build_business_counterpoints(economic):
            raise ValueError('v2_price_expectation_business_context_changed')


def build_request(*, enabled=False, v1_request=None, coverage=None, census=None,
                  coverage_sha=None, census_sha=None, legacy_records=None, confidence=None,
                  step2_quality=False, compact_wire=False, personal_holder_context=None,
                  compact_wire_contract=compact.CONTRACT, valuation_history_policy=None,
                  technical_review=None):
    if not enabled:
        return None
    before = digest([v1_request,coverage,census,legacy_records,confidence])
    if (v1_request['contract'] != v1.CONTRACT
            or v1_request['request_sha256'] != digest({k:v for k,v in v1_request.items() if k!='request_sha256'})
            or v1_request['output_schema'] != v1.output_schema(v1_request['subject'])):
        raise ValueError('v2_v1_frozen_request_drift')
    subject = v1_request['subject']
    if subject['absolute_discount'] is not None:
        # Do not accept a legacy request carrying an automatic discount grant.
        # Current C63 historical references arrive through the separate,
        # descriptive historical_price_context, with absolute_discount=None.
        raise ValueError('v2_separate_absolute_range_contract_review_required')
    coverage_rows = policy.coverage_gate(coverage,census,coverage_sha,census_sha)
    coverage_row = coverage_rows[subject['ticker']]
    evaluation, metrics, all_proof = policy.evaluability(subject,coverage_row,census,coverage_sha)
    if evaluation['evaluability_state'] == 'INVALID_INCOMPLETE_CONTRACT':
        raise ValueError('v2_invalid_contradictory_or_incomplete_ownership')
    roles, gate = policy.business_roles(subject,census,confidence)
    legacy = policy.legacy_entitlement(subject,legacy_records,coverage_sha,census_sha)
    current_business = set(gate['eligible_positive_core_refs_after_quality']+gate['eligible_negative_core_refs_after_quality'])
    risk = set(subject['capability']['holder_risk'])
    claims = {r['claim_ref']:r for r in subject['frozen_business_claims']}
    facts = {r:deepcopy(subject['facts'][r]) for r in evaluation['usable_valuation_metric_refs']}
    visible_roles = [deepcopy(r) for r in roles['rows'] if r['role']!='CONTEXT_ONLY']
    model_input = dict(contract_version=contract.CONTRACT,ticker=subject['ticker'],
        security_id=subject['security_id'],source_generation=subject['source_generation_id'],
        business_gate=gate,business_quality_blocker_refs=gate['business_quality_blocker_refs'],
        business_context=[deepcopy(claims[r]) for r in sorted(current_business)],
        active_risk_refs=sorted(risk),active_risk_context=[deepcopy(claims[r]) for r in sorted(risk)],
        valuation_evaluability=evaluation,valuation_metric_resolution_refs=evaluation['metric_resolution_refs'],
        qualified_usable_valuation_facts=facts,
        valuation_metric_blocker_refs=evaluation['metric_blocker_refs'],
        all_metrics_unusable_proof_ref=evaluation['all_metrics_unusable_proof_ref'],
        all_metrics_unusable_proof=all_proof,
        confidence_veto_refs=roles['confidence_veto_refs'],typed_current_blockers=visible_roles,
        timing_context=v1.timing(subject),timing_state=v1.timing(subject)['state'],
        timing_refs=v1.timing(subject)['evidence_refs'],
        authority_digests=deepcopy(subject['frozen_authority']),
        coverage_receipt_sha256=coverage_sha,blocker_census_receipt_sha256=census_sha,
        legacy_context_backend_audit_sha256=legacy['receipt_sha256'],
        prompt_version=contract.PROMPT_VERSION,schema_version=contract.SCHEMA_VERSION,
        policy_sha256=roles['receipt_sha256'])
    if any(fact.get('source_kind') == 'OFFICIAL_CURRENT_MULTIPLE' for fact in facts.values()):
        model_input['prompt_version'] += '-official-current'
        model_input['schema_version'] += '-official-current'
    if step2_quality:
        from app.services.decision_comparison_guidance import MARKER, VERSION
        model_input[MARKER] = VERSION
        model_input['step2_quality_version'] = 1
        model_input['prompt_version'] += '-step2' + contract.ECONOMIC_REASON_SUFFIX + contract.METHOD_REVIEW_PROSE_SUFFIX
        model_input['schema_version'] += '-step2' + contract.ECONOMIC_REASON_SUFFIX + contract.METHOD_REVIEW_PROSE_SUFFIX
        model_input['prompt_version'] += '-' + VERSION
    if 'technical_flow_context' in subject:
        model_input['technical_flow_context'] = deepcopy(subject['technical_flow_context'])
    if 'native_technical_context' in subject:
        model_input['native_technical_context'] = deepcopy(subject['native_technical_context'])
        model_input['prompt_version'] += '-native-technical'
        model_input['schema_version'] += '-native-technical'
        if contract.c60_technical_input(model_input):
            model_input['prompt_version'] += '-comparison-v1'
            model_input['schema_version'] += '-optional-change-v1'
    if 'selected_entry_scenario' in subject:
        scenario = subject['selected_entry_scenario']
        if (scenario['candidate_id'] != model_input['timing_context']['selected']
                or scenario['evidence_ref'] not in model_input['timing_refs']):
            raise ValueError('v2_selected_entry_scenario_mismatch')
        model_input['selected_entry_scenario'] = deepcopy(scenario)
    if 'entry_execution_context' in subject:
        model_input['entry_execution_context'] = deepcopy(subject['entry_execution_context'])
        model_input['prompt_version'] += '-entry-execution-v1'
        model_input['schema_version'] += '-entry-execution-v1'
    if 'technical_structure_context' in subject:
        model_input['technical_structure_context'] = deepcopy(subject['technical_structure_context'])
        model_input['prompt_version'] += '-entry-structure'
        model_input['schema_version'] += '-entry-structure-refs'
    if step2_quality and 'entry_structure_comparison' in subject:
        from app.services.entry_structure_comparison import VERSION as comparison_version
        comparison = subject['entry_structure_comparison']
        if (comparison.get('version') != comparison_version
                or comparison.get('ticker') != subject['ticker']
                or comparison.get('security_id') != subject['security_id']
                or comparison.get('source_generation_id') != subject['source_generation_id']
                or comparison.get('context_sha256') != subject['frozen_authority']['context']
                or comparison.get('reference_price') != subject['current_price']
                or comparison.get('selected_candidate_id') != subject['selected_tactical_candidate']):
            raise ValueError('v2_entry_structure_comparison_binding')
        model_input['entry_structure_comparison'] = deepcopy(comparison)
        if technical_review:
            from app.services.technical_paths import verify_subject
            verify_subject(technical_review, subject)
            model_input['technical_review'] = deepcopy(technical_review)
        model_input['prompt_version'] += '-entry-comparison-v1'
    if 'economic_context' in subject:
        # A context-only observation may inform interpretation, never create
        # an eligible positive business claim or bypass an exact quality block.
        if step2_quality:
            model_input['prompt_version'] += contract.BUSINESS_METHOD_PROMPT_SUFFIX
            model_input['prompt_version'] += contract.QUALITY_CONTEXT_PROMPT_SUFFIX
        economic = deepcopy(subject['economic_context'])
        blocked = {ref for item in visible_roles for ref in item.get('affected_metric_refs', ())}
        legacy_claims = [claims[r['claim_ref']] for r in legacy['rows']]
        legacy_tokens = {token for c in legacy_claims
                         for token in (c['claim_ref'], c['claim'].get('text')) if token}
        economic['observations'] = [r for r in economic.get('observations', ())
            if r['ref_id'] not in blocked and not any(token in value
                for value in _strings(r) for token in legacy_tokens)]
        if step2_quality and any(r.get('kind') == 'DART_BUSINESS_EXCERPT_CONTEXT_ONLY'
                and r['observation'].get('classification') == 'CONTRACT_TERMS'
                for r in economic['observations']):
            model_input['prompt_version'] += contract.DART_CONTRACT_CLAUSES_SUFFIX
        retained = {r['ref_id'] for r in economic['observations']}
        economic['relationships'] = [r for r in economic.get('relationships', ())
                                     if set(r['source_refs']) <= retained]
        if 'business_assessment' in economic:
            from scripts.m12ds_r4_r4_policy import visible_business_assessment
            scoped = visible_business_assessment(economic['business_assessment'], retained)
            economic['business_assessment'] = {key: [r for r in rows if not any(token in r['reason']
                for token in legacy_tokens)] for key, rows in scoped.items()}
            if 'business_reason_refs' in economic:
                available = {ref for rows in economic['business_assessment'].values()
                             for r in rows for ref in r['evidence_refs']}
                economic['business_reason_refs'] = {axis: [ref for ref in refs if ref in available]
                                                    for axis, refs in economic['business_reason_refs'].items()}
        classification = economic.get('classification', {})
        if not set(classification.get('archetype_context_refs', ())) <= retained:
            classification.pop('archetype_context_refs', None)
        model_input['economic_context'] = economic
        model_input['prompt_version'] += '-economic-context'
        model_input['schema_version'] += '-economic-reason'
        reference = deepcopy(subject.get('provider_reference_context'))
        reference_refs = set()
        if reference is not None:
            if (reference['scope']!='PROVIDER_NATIVE_REFERENCE_NOT_OWN_DENOMINATOR'
                    or (reference['ticker'],reference['security_id'],reference['run_id'])
                    != (subject['ticker'],subject['security_id'],subject['source_generation_id'])
                    or reference.get('overall_direction_use') is not False):
                raise ValueError('native_reference_subject_identity')
            for key in ('direct','history'):
                reference[key] = [r for r in reference[key] if r['ref_id'] not in blocked
                    and not any(token in value for value in _strings(r) for token in legacy_tokens)]
            for row in reference['direct']:
                if row.get('comparison_metric_ref') not in facts:
                    row.pop('reference_quote_quotient',None)
                    row.pop('comparison_metric_ref',None)
            for row in reference['history']:
                metric_ref = row.get('current_metric_ref')
                if metric_ref is not None and metric_ref not in facts:
                    # The independent historical distribution survives. The
                    # denied current ratio and its relative rank do not.
                    row['current_value'] = row['current_metric_ref'] = None
                    for window in ('all','recent_five_years'):
                        if row.get(window):
                            row[window].pop('current_percentile',None)
            _link_reported_eps(reference, economic['observations'])
            if reference['direct'] or reference['history']:
                model_input['provider_reference_context'] = reference
                reference_refs = {r['ref_id'] for r in reference['direct']+reference['history']}
                model_input['prompt_version'] += '-native-valuation-reference'
                model_input['schema_version'] += '-native-reference-refs'
        historical = deepcopy(subject.get('historical_price_context'))
        if historical is not None:
            if (historical['scope'] != 'HISTORICAL_REFERENCE_NOT_FAIR_VALUE'
                    or historical['ticker'] != subject['ticker']
                    or historical['current_price'] != subject['current_price']):
                raise ValueError('historical_price_context_identity')
            historical['candidates'] = [row for row in historical['candidates']
                if not (set(row['evidence_refs']) & blocked)
                and (row.get('origin')!='PROVIDER_QUARTERLY_REFERENCE'
                     or set(row['evidence_refs'])<=reference_refs)
                and not any(token in value for value in _strings(row) for token in legacy_tokens)]
            groups = {}
            if 'provider_method_conflict' in historical:
                groups['provider_method_conflict'] = ('PROVIDER_QUARTERLY_REFERENCE',)
            if 'official_price_diagnostics' in subject:
                groups['method_conflict'] = ('CANONICAL_HISTORICAL', 'OFFICIAL_PIT_WEEKLY')
            for field, origins in groups.items():
                historical[field] = False
                for origin in origins:
                    rows = [r for r in historical['candidates']
                            if r.get('origin', 'CANONICAL_HISTORICAL') == origin]
                    comparable = [r for r in rows if r['a_selected_tier']] or [
                        r for r in rows if r['quantile_band'] == 'P50_P75']
                    relations = {(r.get('chart_price_context') or {}).get('relation_to_band', r['relation_to_price'])
                                 for r in comparable}
                    if len({r['method_family'] for r in comparable}) > 1 and (
                            max(v1.number(r['low']) for r in comparable) > min(v1.number(r['high']) for r in comparable)
                            or len(relations - {'UNRESOLVED'}) > 1):
                        historical[field] = True
                        break
            if historical['candidates']:
                model_input['historical_price_context'] = historical
                model_input['prompt_version'] += '-historical-price-context'
                model_input['schema_version'] += '-historical-price-review'
        if 'official_price_diagnostics' in subject:
            model_input['economic_price_diagnostics'] = economic_price_diagnostics(
                subject['official_price_diagnostics'], model_input, blocked)
            model_input['prompt_version'] += '-price-methods'
            model_input['schema_version'] += '-price-methods'
    if 'valuation_method_owner' in subject:
        from app.services.valuation_method_owner import attach_semantic
        attach_semantic(model_input, subject['valuation_method_owner'])
        attach_price_expectation_business_context(model_input)
    if personal_holder_context is not None:
        from app.services.exact_research_holder_review import validate_context
        if step2_quality:
            from app.services.exact_research_holder_review import with_stock_bar_context
            from app.services.stock_bar_context import CONTRACT as bar_context_version
            personal_holder_context = with_stock_bar_context(personal_holder_context, version=bar_context_version)
        if compact_wire and compact_wire_contract == compact.CONTRACT:
            from app.services.exact_research_holder_review import COMPARISON_VERSION, enrich_context
            personal_holder_context = enrich_context(personal_holder_context, subject['current_price'],
                selected_entry_scenario=subject.get('selected_entry_scenario'),
                comparison_version=COMPARISON_VERSION if step2_quality else None)
        validate_context(personal_holder_context)
        if personal_holder_context['ticker'] != model_input['ticker']:
            raise ValueError('personal_holder_b2_subject_changed')
        model_input['personal_holder_context'] = deepcopy(personal_holder_context)
        model_input['prompt_version'] += '-personal-holder-v1'
        model_input['schema_version'] += '-personal-holder-v1'
    reference = model_input.get('provider_reference_context') or {}
    qualification = reference.get('economic_qualification') or subject.get('provider_valuation_economic_qualification')
    if qualification is not None:
        from app.services.provider_valuation_economic_qualification import model_context, display_restricted_refs
        restricted = display_restricted_refs(visible_roles, qualification)
        projected_qualification = model_context(qualification, blocked_refs=restricted)
        if reference.get('economic_qualification') is not None:
            reference['economic_qualification'] = projected_qualification
        else:
            model_input['provider_valuation_economic_qualification'] = projected_qualification
        diagnostics = model_input.get('economic_price_diagnostics', {}).get('provider', {})
        for decision in projected_qualification['decisions']:
            if detail := diagnostics.get(decision['metric']):
                detail.update(economic_judgment_eligible=decision['judgment_eligible'], economic_status=decision['status'])
                if not decision['judgment_eligible'] and 'PROVIDER_MULTIPLE_NOT_JUDGMENT_ELIGIBLE' not in detail['reasons']:
                    detail['reasons'].append('PROVIDER_MULTIPLE_NOT_JUDGMENT_ELIGIBLE')
    if step2_quality:
        from app.services.source_quality_presentation import attach
        attach(model_input)
        model_input['prompt_version'] += '-source-quality-v4'
        from app.services.dart_batch2_context import FY1_CHRONOLOGY_VERSION
        model_input['fy1_filing_chronology_version'] = FY1_CHRONOLOGY_VERSION
    if valuation_history_policy is not None:
        from app.services.integrated_valuation_policy import CURRENT_ONLY, current_only_projection
        if (valuation_history_policy != CURRENT_ONLY
                or subject.get('valuation_history_policy') != CURRENT_ONLY):
            raise ValueError('integrated_valuation_policy_binding')
        model_input = current_only_projection(model_input)
    branches = contract.capabilities(model_input)
    model_input.update(allowed_stances=sorted({r['stance'] for r in branches}),
        allowed_wait_reasons=sorted({r['reason'] for r in branches if r['stance']=='WAIT'}),
        stance_capability=branches)
    schema = contract.output_schema(model_input)
    if compact_wire:
        provider, input_projection, projection = _compact_provider(
            model_input, schema, wire_contract=compact_wire_contract)
        wire = provider['response_schema']
    else:
        wire, projection = project_provider_wire_schema(v1.obj(dict(new_buyer_shadow=schema)))
        provider = dict(prompt=contract.prompt_for(model_input),input=model_input,response_schema=wire)
    scan = scan_provider_structured_output_schema(wire)
    if scan['status'] != 'PASS':
        raise ValueError('v2_provider_wire_gap')
    visible_strings = list(_strings(provider))
    legacy_refs = {r['claim_ref'] for r in legacy['rows']}
    for ref in legacy_refs:
        text = claims[ref]['claim'].get('text')
        if any(ref in value or (text and text in value) for value in visible_strings):
            raise ValueError('v2_legacy_model_visibility_leak')
    for axis in (current_business,risk,set(model_input['timing_refs']),legacy_refs):
        if set(facts) & axis:
            raise ValueError('v2_axis_evidence_overlap')
    request = dict(contract=contract.CONTRACT,provider_request=provider,output_schema=schema,
        provider_wire_receipt=projection,provider_dialect_validation=scan,
        request_sha256=digest(provider),backend_audit=dict(metric_resolution=metrics,
            blocker_role_policy=roles,legacy_entitlement=legacy,
            axis_separation=dict(ref_role_separation=True,legacy_model_visible_refs=0,
                legacy_prose_model_visible=False,blocked_values_model_visible=False),
            v1_request_sha256=v1_request['request_sha256'],
            frozen_subject_sha256=digest(subject),coverage_row_sha256=coverage_row['receipt_sha256']),
        shadow_only=True,dispatch_authorized=False,persistence_authorized=False,
        delivery_authorized=False,default_enabled=False)
    if digest([v1_request,coverage,census,legacy_records,confidence]) != before:
        raise ValueError('v2_authority_mutation')
    if compact_wire:
        request.update(contract=compact_wire_contract, semantic_input=model_input,
                       semantic_input_sha256=digest(model_input), input_projection=input_projection)
    return sealed(request)


def _required_order_only(schema):
    """JSON Schema required is a set; preserve every other array and value."""
    if not isinstance(schema,dict):
        return deepcopy(schema)
    result=deepcopy(schema)
    for key in ('properties','patternProperties','$defs','definitions','dependentSchemas'):
        if key in schema:
            result[key]={k:_required_order_only(v) for k,v in schema[key].items()}
    for key in ('anyOf','oneOf','allOf','prefixItems'):
        if key in schema:
            result[key]=[_required_order_only(v) for v in schema[key]]
    for key in ('items','additionalProperties','not','if','then','else','contains','propertyNames'):
        if key in schema:
            result[key]=_required_order_only(schema[key])
    if 'required' in schema:
        values=schema['required']
        if (not isinstance(values,list) or any(not isinstance(v,str) for v in values)
                or len(values)!=len(set(values))):
            raise ValueError('v2_required_schema_invariant')
        result['required']=sorted(values)
    return result


def _compact_provider(model_input, internal, *, wire_contract=compact.CONTRACT):
    from app.services.model_input_projection import project_context, projection_receipt

    wire_input, _ = project_context('B2', model_input)
    wire, schema_projection = compact.wire_schema(internal, wire_contract=wire_contract)
    provider = dict(prompt=compact.output_instructions(contract.prompt_for(model_input),
                                                     wire_contract=wire_contract),
                    input=wire_input, response_schema=wire)
    return provider, projection_receipt('B2', [model_input['ticker']], model_input, provider,
                                        validation_schema=internal), schema_projection


def is_compact(request):
    return request.get('contract') in compact.SUPPORTED_CONTRACTS


def semantic_input(request):
    return request['semantic_input'] if is_compact(request) else request['provider_request']['input']


def provider_payload(request, *, expected_request_sha256):
    from scripts.kis_eps_wire_calibration import verified
    model_input = semantic_input(request)
    from app.services.source_quality_presentation import verify as verify_source_quality
    verify_source_quality(model_input)
    from app.services.dart_batch2_context import verify_fy1_chronology_marker
    verify_fy1_chronology_marker(model_input)
    if 'valuation_method_owner' in model_input:
        from app.services.valuation_method_owner import verify_semantic
        verify_semantic(model_input)
    verify_price_expectation_business_context(model_input)
    if 'personal_holder_context' in model_input:
        from app.services.exact_research_holder_review import validate_context
        validate_context(model_input['personal_holder_context'])
    if is_compact(request):
        verified(request, request['contract'])
        model_input = semantic_input(request)
        internal = contract.output_schema(model_input)
        provider, projection, schema_projection = _compact_provider(
            model_input, internal, wire_contract=request['contract'])
        actual = request['provider_request']
        if (request['semantic_input_sha256'] != digest(model_input)
                or request['request_sha256'] != expected_request_sha256 or digest(actual) != expected_request_sha256
                or actual != provider or request['output_schema'] != internal
                or request['provider_wire_receipt'] != schema_projection or request['input_projection'] != projection
                or scan_provider_structured_output_schema(provider['response_schema'])['status'] != 'PASS'):
            raise ValueError('b2_compact_request_freeze_drift')
        return deepcopy(provider)
    verified(request,contract.CONTRACT)
    provider = request['provider_request']
    if (request['request_sha256'] != expected_request_sha256 or digest(provider) != expected_request_sha256
            or set(provider) != {'prompt','input','response_schema'}
            or provider['prompt'] != contract.prompt_for(provider['input'])
            or request['output_schema'] != contract.output_schema(provider['input'])):
        raise ValueError('v2_request_freeze_drift')
    wire, _ = project_provider_wire_schema(v1.obj(dict(new_buyer_shadow=request['output_schema'])))
    if (_required_order_only(provider['response_schema']) != _required_order_only(wire)
            or scan_provider_structured_output_schema(wire)['status']!='PASS'):
        raise ValueError('v2_wire_freeze_drift')
    return deepcopy(provider)


def evaluate_wire_output(output, request, *, expected_request_sha256):
    """Return the validator verdict, expanded output and the optional expansion proof."""
    provider = provider_payload(request, expected_request_sha256=expected_request_sha256)
    errors = v1.validate_json_schema(output, provider['response_schema'])
    if errors:
        return dict(status='FAIL', errors=['V2_WIRE_OUTPUT_SHAPE'] + errors), None, None
    expanded, proof = output, None
    if is_compact(request):
        try:
            expanded, proof = compact.expand(output, request['output_schema'], wire_contract=request['contract'])
        except ValueError as exc:
            return dict(status='FAIL', errors=[str(exc)]), None, None
        proof.update(semantic_input_sha256=request['semantic_input_sha256'], request_sha256=expected_request_sha256,
                     provider_schema_sha256=digest(provider['response_schema']),
                     internal_schema_sha256=digest(request['output_schema']),
                     input_projection_sha256=digest(request['input_projection']),
                     wire_output_sha256=digest(output), expanded_output_sha256=digest(expanded))
    return contract.validate_output(expanded['new_buyer_shadow'], semantic_input(request)), expanded, proof


def validate_result(output, request, *, expected_request_sha256):
    return evaluate_wire_output(output, request, expected_request_sha256=expected_request_sha256)[0]


def verify_accepted_output(result, request):
    """Re-expand a retained wire decision and verify its full result and hashes."""
    current = is_compact(request)
    expected_contract = 'production-b2-accepted-result-v2' if current else 'production-b2-accepted-result-v1'
    if (result.get('contract') != expected_contract or result.get('status') != 'PASS'
            or result.get('output_sha256') != digest(result.get('output'))):
        raise ValueError('b2_accepted_output_custody')
    wire = result['wire_output'] if current else result['output']
    verdict, expanded, proof = evaluate_wire_output(wire, request,
        expected_request_sha256=result['request_sha256'])
    if (verdict['status'] != 'PASS' or result['output'] != expanded
            or (current and (result['wire_output_sha256'] != digest(wire)
                             or result['expansion_receipt'] != proof))):
        raise ValueError('b2_accepted_output_expansion_drift')
    return verdict
