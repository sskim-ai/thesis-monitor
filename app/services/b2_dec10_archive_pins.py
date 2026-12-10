"""Frozen Dec 10 component composition for existing B2 archive verification.

All sixteen SHA-256 values were independently recomputed from both public
e1d1cc398d38094a02d2e5752a6c7cd8eadae49a (regular) and
37959de8c9739e7282b4114e6c07ef9a3dc21f0a (research). They match in both
trees. This module does not trust the currently installed module bytes, accept
an output, authorize dispatch, or relax wire/schema/policy/authority checks.
Only the reviewed step2/source-quality-v4 generation is eligible. Later
comparison guidance and unknown shapes cannot borrow this composition.
"""

from copy import deepcopy

from app.services.b2_dec08_archive_pins import _reviewed_shape as _older_shape
from app.services.unified_snapshot_contract import digest


REVIEWED_RELEASES = (
    'e1d1cc398d38094a02d2e5752a6c7cd8eadae49a',
    '37959de8c9739e7282b4114e6c07ef9a3dc21f0a',
)
REVIEWED_MODULE_SHA256 = {
    'new_buyer_request_owner': '84dbd4c70a3f2ab6f6f252ea79329f6f4264be12f9d3a25156f229a06c2b8c4c',
    'new_buyer_v2_contract': 'b122f00138d244fae0bbeeea0dfc8a9bb3a0f460b7e1753f68ed4467dbe2e119',
    'new_buyer_base_contract': '14f6dfdedafa50579ef69b46dc6eb40782db2a9beea4737042e35429e6800215',
    'new_buyer_compact_output': '78a1082d518f334dc69da78b725cc9bb8a7a92fdb99ddd11520304e97b9544ef',
    'model_input_projection': '36e3108fbaca77276df3ec3e54d54c6210296bb8aca6e135214f4f4db71069f6',
    'valuation_method_owner': '826fb6ee201d8fa0af9c08e7d0920406504ba8141c564226376f836143f79447',
    'valuation_method_scenarios': '8db8834f55682bc3954d0225c47199de7bf0733dd3a7cefa2173fe195159bcfe',
    'valuation_history_windows': 'cd07e0e7cd0f4cf11ea82435eddf78cc5d58d04ffbf6988a77886ef26e65d720',
    'economic_review_context': '883c960f4d6df0a7c4729659f666ed2296fcec389fcfd9faff5eb0c6a9fbe9cb',
    'economic_entry_review': 'a4aaae5c680b5cb0c3c459c75a1bed3f00df2860e07d40b343865e94ba96b509',
    'dart_batch2_context': '4fb099a946e46d18487264c7772d103115c032f93723becabe5e0405756f1be1',
    'source_quality_presentation': '0af3b68d766f03eed32132dfae10f80aa7cd823c8aa51f9e5a95ecd6cbdcadd1',
    'exact_research_holder_review': 'f72404ea4d55d9c60b9591733f6f62a74d65ab5a701fb423ccd6c048e5a84d05',
    'exact_research_holder_quantitative': 'eac9e3faaead4ae650e0b2480f88bced66684c03749661aa34909adcef40b577',
    'research_holder_math': 'd3e9fbd3a93c1c983a09df95139bc25b6977c8d632fbffbee6e78a3ab4727fce',
    'entry_execution_context': 'aea43039ccbd2fe8858bea4c9a6b8ee663ebf25749f048aebd366500910d7e8d',
}
_BASE_CONTRACT = 'newbuyer-qualified-valuation-context-v2'
_COMPACT_CONTRACTS = frozenset({
    'newbuyer-qualified-valuation-context-v3-compact-wire',
    'newbuyer-qualified-valuation-context-v4-single-evidence-wire',
})
_REQUEST_KEYS = frozenset('''backend_audit contract default_enabled delivery_authorized
dispatch_authorized output_schema persistence_authorized provider_dialect_validation
provider_request provider_wire_receipt receipt_sha256 request_sha256 shadow_only'''.split())
_BASE_KEYS = frozenset('''contract_version ticker security_id source_generation
business_gate business_quality_blocker_refs business_context active_risk_refs
active_risk_context valuation_evaluability valuation_metric_resolution_refs
qualified_usable_valuation_facts valuation_metric_blocker_refs
all_metrics_unusable_proof_ref all_metrics_unusable_proof confidence_veto_refs
typed_current_blockers timing_context timing_state timing_refs authority_digests
coverage_receipt_sha256 blocker_census_receipt_sha256
legacy_context_backend_audit_sha256 prompt_version schema_version policy_sha256
step2_quality_version source_quality_context fy1_filing_chronology_version
allowed_stances allowed_wait_reasons stance_capability'''.split())
_OPTIONAL_KEYS = frozenset('''technical_flow_context native_technical_context
selected_entry_scenario entry_execution_context technical_structure_context
economic_context provider_reference_context historical_price_context
economic_price_diagnostics valuation_method_owner valuation_method_catalog
personal_holder_context provider_valuation_economic_qualification'''.split())
_QUALITY_KEYS = frozenset(('contract', 'ticker', 'source_generation', 'technical',
                           'valuation_qualification_sha256', 'sha256'))
_HOLDER_KEYS = frozenset('''contract context_sha256 projection_sha256 projection
ticker analysis_as_of canonical_completed_session stock_reference instructions
quantitative_context'''.split())
_HOLDER_STOCK_KEYS = frozenset('''instrument source handoff_sha256 receipt_reference
evidence chronology completion_verified adjustment_verified current_price_authority
corporate_value_authority'''.split())
_ENTRY_KEYS = frozenset('''confirmed_breakout context_sha256 contract evidence_refs
failure_condition invalidation_price invalidation_ref invalidation_timeframe location
next_confirmation note price quality reason_code scenario selected warnings'''.split())
_METHOD_OWNER_KEYS = frozenset('''accepted_b_sha256 catalog context_sha256 contract
inputs method_review_audit method_review_version proposals raw_method_reviews
receipt_sha256 source_generation ticker original_context_sha256 context_adapter'''.split())


def _versions(current):
    """The exact suffix order of the frozen builder, bound to its input fields."""
    prompt = 'newbuyer-b2-v2-qualified-multiple-context-v2'
    schema = 'newbuyer-b2-v2-closed-output-v1'
    if any(row.get('source_kind') == 'OFFICIAL_CURRENT_MULTIPLE'
           for row in current['qualified_usable_valuation_facts'].values()):
        prompt += '-official-current'
        schema += '-official-current'
    suffix = '-step2-economic-reason-v2-complete-method-reason-v1'
    prompt += suffix
    schema += suffix
    if 'native_technical_context' in current:
        prompt += '-native-technical'
        schema += '-native-technical'
        if current['native_technical_context'].get('comparison_version') == 1:
            prompt += '-comparison-v1'
            schema += '-optional-change-v1'
    if 'entry_execution_context' in current:
        prompt += '-entry-execution-v1'
        schema += '-entry-execution-v1'
    if 'technical_structure_context' in current:
        prompt += '-entry-structure'
        schema += '-entry-structure-refs'
    if 'economic_context' in current:
        prompt += '-business-method-link-v1-business-quality-v2'
        if any(row.get('kind') == 'DART_BUSINESS_EXCERPT_CONTEXT_ONLY'
               and row.get('observation', {}).get('classification') == 'CONTRACT_TERMS'
               for row in current['economic_context'].get('observations', ())):
            prompt += '-dart-contract-clauses-v2'
        prompt += '-economic-context'
        schema += '-economic-reason'
        if 'provider_reference_context' in current:
            prompt += '-native-valuation-reference'
            schema += '-native-reference-refs'
        if 'historical_price_context' in current:
            prompt += '-historical-price-context'
            schema += '-historical-price-review'
        if 'economic_price_diagnostics' in current:
            prompt += '-price-methods'
            schema += '-price-methods'
    if 'valuation_method_owner' in current:
        prompt += '-economic-method-v1'
        schema += '-economic-method-v1'
    if 'personal_holder_context' in current:
        prompt += '-personal-holder-v1'
        schema += '-personal-holder-v1'
    prompt += '-source-quality-v4'
    return prompt, schema


def _reviewed_shape(request, current):
    if not isinstance(request, dict) or not isinstance(current, dict):
        return False
    if (request.get('contract') not in {_BASE_CONTRACT, *_COMPACT_CONTRACTS}
            or current.get('contract_version') != _BASE_CONTRACT
            or type(current.get('step2_quality_version')) is not int
            or current['step2_quality_version'] != 1
            or not _BASE_KEYS <= set(current)
            or set(current) - _BASE_KEYS - _OPTIONAL_KEYS):
        return False
    request_keys = _REQUEST_KEYS | ({'semantic_input', 'semantic_input_sha256', 'input_projection'}
        if request['contract'] in _COMPACT_CONTRACTS else set())
    if set(request) != request_keys:
        return False
    # Unknown top-level fields, including new comparison fields, fail closed.
    quality = current['source_quality_context']
    if (not isinstance(quality, dict) or set(quality) != _QUALITY_KEYS
            or quality.get('contract') != 'source-quality-presentation-v4'):
        return False
    holder = current.get('personal_holder_context')
    if holder is not None and (not isinstance(holder, dict) or set(holder) - _HOLDER_KEYS):
        return False
    if holder is not None and (not isinstance(holder.get('stock_reference'), dict)
            or set(holder['stock_reference']) - _HOLDER_STOCK_KEYS):
        return False
    entry = current.get('entry_execution_context')
    if entry is not None and (not isinstance(entry, dict) or set(entry) - _ENTRY_KEYS):
        return False
    method_owner = current.get('valuation_method_owner')
    if method_owner is not None and (not isinstance(method_owner, dict)
            or set(method_owner) - _METHOD_OWNER_KEYS
            or method_owner.get('contract') != 'production-economic-method-owner-v1'):
        return False
    if method_owner is not None and 'method_review_version' in method_owner and (
            type(method_owner['method_review_version']) is not int or method_owner['method_review_version'] != 2):
        return False
    native = current.get('native_technical_context')
    if native is not None and (not isinstance(native, dict)
            or 'comparison_version' in native and (
                type(native['comparison_version']) is not int or native['comparison_version'] != 1)):
        return False
    normalized = deepcopy(current)
    try:
        if _versions(current) != (current['prompt_version'], current['schema_version']):
            return False
        review = normalized.get('valuation_method_owner', {}).get('inputs', {}).get('economic_review_context')
        if review is not None:
            if (not isinstance(review, dict) or set(review) - {
                    'version', 'scenario_guidance_version',
                    'post_selection_presentation_version', 'chart_reference'}
                    or review.get('version') != 'ECONOMIC_REVIEW_CONTEXT_V1'
                    or review.get('scenario_guidance_version') != 'CONDITIONAL_SCENARIO_ASSUMPTIONS_V1'):
                return False
            review.pop('scenario_guidance_version')
        for key in ('prompt_version', 'schema_version'):
            normalized[key] = normalized[key].replace('-economic-reason-v2', '').replace(
                '-complete-method-reason-v1', '')
        normalized['prompt_version'] = normalized['prompt_version'].replace(
            '-source-quality-v4', '-source-quality-v3')
        normalized['source_quality_context']['contract'] = 'source-quality-presentation-v3'
        return _older_shape(request, normalized)
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def reviewed_components(request, current):
    """Reproduce the frozen component selection order; never hash live modules."""
    if not _reviewed_shape(request, current):
        raise ValueError('dec10_archive_shape_not_reviewed')
    names = ['new_buyer_request_owner', 'new_buyer_v2_contract', 'new_buyer_base_contract']
    if request['contract'] in _COMPACT_CONTRACTS:
        names.extend(('new_buyer_compact_output', 'model_input_projection'))
    if 'valuation_method_owner' in current or 'valuation_method_catalog' in current:
        names.extend(('valuation_method_owner', 'valuation_method_scenarios', 'valuation_history_windows'))
        review = current.get('valuation_method_owner', {}).get('inputs', {}).get('economic_review_context') or {}
        if review.get('version') == 'ECONOMIC_REVIEW_CONTEXT_V1':
            names.append('economic_review_context')
        if 'post_selection_presentation_version' in review:
            names.append('economic_entry_review')
    if 'fy1_filing_chronology_version' in current:
        names.append('dart_batch2_context')
    names.append('source_quality_presentation')
    if 'personal_holder_context' in current:
        names.append('exact_research_holder_review')
        if 'quantitative_context' in current['personal_holder_context']:
            names.extend(('exact_research_holder_quantitative', 'research_holder_math'))
    if 'entry_execution_context' in current:
        names.append('entry_execution_context')
    return [REVIEWED_MODULE_SHA256[name] for name in names]


def reviewed_archive_pins(request, current):
    if not _reviewed_shape(request, current):
        return set()
    return {digest(reviewed_components(request, current))}
