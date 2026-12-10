"""Subject-local model output validation; never a substitute for input custody.

The original batch bytes remain the recorded response.  A partition records which
rows passed the same domain validators; rejected rows cannot supply downstream
inputs, prices, decisions, or a completed stock message.
"""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re

from app.services.unified_snapshot_contract import digest

CONTRACT = 'model-subject-partition-v1'
STAGES = frozenset({'CORE', 'A', 'B', 'BUSINESS_CORE', 'INVESTMENT_DECISION'})
CLASSIFICATIONS = frozenset({'SEMANTIC_REJECT', 'PROVIDER_SCHEMA_FAILURE', 'RESPONSE_FORM_FAILURE'})
OUTPUT_KEYS = {'CORE': 'cores', 'A': 'classifications', 'B': 'decisions'}
OMISSION_LABELS = {
    f'{stage}_{suffix}': f'{stage} {label}'
    for stage in STAGES
    for suffix, label in (
        ('SEMANTIC_REJECTED', '종목 응답 의미 검증 거절'),
        ('PROVIDER_SCHEMA_FAILURE', '종목 응답 스키마 불일치'),
        ('RESPONSE_FORM_FAILURE', '배치 응답 JSON 형식 오류'),
    )
}
OMISSION_STATUSES = frozenset(OMISSION_LABELS)

# These errors are emitted while validating a model row against already verified
# context. Source projection, ownership, hash, and capability errors are absent.
CORE_OUTPUT_ERRORS = frozenset({
    'core_unknown_duplicate_or_empty_source_refs', 'historical_attribution_not_economic_claim_authority',
    'core_unknown_or_duplicate_observation', 'direction_effect_observation_mismatch',
    'direction_exact_observation_parent_mismatch', 'canonical_observation_claim_too_long',
    'non_directional_observation_or_risk_forbidden', 'condition_without_source_owned_condition',
    'configured_condition_not_observed', 'non_adverse_material_risk',
    'unverified_persistent_or_impaired_claim', 'compound_condition_requires_single_source_owner',
    'duplicate_atomic_claim', 'core_empty', 'realized_impairment_source_unavailable',
    'severity_observation_mismatch', 'business_assessment_without_bound_context',
    'business_assessment_required', 'core_business_facet_duplicate_or_unknown',
    'core_business_risk_coverage', 'core_business_context_ref',
    'core_business_reason_needs_qualitative_text', 'core_business_risk_parent_or_materiality',
    'management_only_risk_mitigation', 'core_business_risk_assessment_conflict',
    'core_business_risk_claim_materiality_conflict',
})

# Call-site allowlists: identical-looking words emitted while building a source
# context are not covered.  Only the domain's model-output calls use these sets.
LIMIT_OUTPUT_ERRORS = frozenset({'unknown_recovery_ref', 'recovery_gap_mismatch'})
A_MATERIALIZATION_OUTPUT_ERRORS = frozenset({'directional_data_quality_ref_outside_allowlist'})
B_CALIBRATION_OUTPUT_ERRORS = frozenset({
    'valuation_overall_reason_scope', 'valuation_axis_ref_not_owned',
    'valuation_reason_requires_axis_ref', 'kr_valuation_overall_reason_scope',
    'kr_valuation_axis_ref_not_owned', 'kr_valuation_reason_requires_axis_ref',
    'valuation_directional_ref_leak', 'valuation_directional_input_leak',
})
B_TACTICAL_OUTPUT_ERRORS = frozenset({
    'eligible_tactical_zone_must_be_surfaced', 'unknown_tactical_choice',
})
B_DECISION_OUTPUT_ERRORS = frozenset({
    'directional_balance_invalid_number', 'accepted_decision_balance_mismatch',
})
B_METHOD_REVIEW_OUTPUT_ERRORS = frozenset({
    'valuation_method_decline_duplicate_evidence', 'detailed_empty_model_text',
    'detailed_unbound_number_or_internal_language', 'detailed_internal_ref_leak',
    'detailed_hash_leak',
})
A_SHAPE_OUTPUT_ERRORS = frozenset({
    'PA_ROOT_EXACT_FIELDS', 'PA_SUBJECT_KEY_SCOPE', 'PA_ROW_EXACT_FIELDS',
    'PA_ARCHETYPE_CONTEXT_REF_OWNERSHIP', 'PA_ARCHETYPE_ENUM', 'PA_CONFIDENCE_ENUM',
    'PA_ARCHETYPE_REF_OWNERSHIP', 'PA_ARCHETYPE_REF_DUPLICATE', 'PA_ARCHETYPE_RATIONALE_BOUNDS',
    'PA_TIER_ENUM', 'PA_UNRESOLVED_TIER_EMPTY_REFS', 'PA_RESOLVED_TIER_REF_OWNERSHIP',
    'PA_TIER_REF_DUPLICATE', 'PA_TIER_RATIONALE_BOUNDS', 'PA_QUALITY_BRANCH_SHAPE',
    'PA_QUALITY_EVIDENCE_REF_DUPLICATE', 'PA_QUALITY_NONE_SHAPE', 'PA_QUALITY_NEGATIVE_SHAPE',
    'PA_QUALITY_POSITIVE_SHAPE', 'PA_QUALITY_EFFECT_ENUM', 'PA_SUMMARY_BOUNDS',
})
A_SEMANTIC_OUTPUT_ERRORS = frozenset({
    'archetype_claim_ref_outside_subject', 'tier_claim_ref_outside_subject',
    'resolved_tier_without_supporting_claim', 'premium_without_structural_improvement_ref',
    'data_quality_ref_outside_eligible_catalog', 'none_data_quality_shape_invalid',
    'data_quality_effect_missing_reason_or_ref', 'unsupported_directional_negative_data_quality',
    'unsupported_directional_positive_data_quality',
})
A_SELECTED_REF_OUTPUT_ERRORS = frozenset({
    'source_use_ref_unknown', 'source_use_ref_forbidden', 'source_use_required_ref_missing',
})
B_POLICY_OUTPUT_ERRORS = frozenset({
    'directional_score_invalid', 'buy_positive_required', 'sell_observed_negative_required',
    'balanced_hold_two_observed_sides_required', 'confidence_capped_hold_shape',
    'hold_reason_invalid', 'no_directional_evidence_requires_insufficient_hold',
    'holder_evidence_required_or_ineligible', 'holdable_active_material_risk_or_reason',
    'holder_trigger_reason_mismatch', 'new_buyer_risk_not_observed_material',
    'attractive_without_fundamental_discount', 'avoid_requires_adverse_without_compensation',
    'new_buyer_reason_stance_mismatch', 'avoid_reason_required', 'wait_reason_required',
    'attractive_reason_required', 'sell_requires_verified_deterioration_persistence_or_impairment',
    'current_state_hold_scope_mismatch', 'active_adverse_without_compensation_precedes_wait',
    'canonical_direction_balance_invalid',
}) | frozenset('axis_ref_effect_mismatch:' + axis for axis in (
    'supporting_refs', 'contradicting_refs', 'confidence_caution_refs',
    'data_quality_refs', 'reevaluation_refs',
))


def _a_output_code(code, *, shape=False):
    if shape:
        return code in A_SHAPE_OUTPUT_ERRORS
    if code in A_SEMANTIC_OUTPUT_ERRORS:
        return True
    parts = code.split(':', 2)
    return (len(parts) == 3 and bool(parts[2])
            and parts[0] in {'source_use_pass_a_archetype', 'source_use_pass_a_tier'}
            and parts[1] in A_SELECTED_REF_OUTPUT_ERRORS)


def response_receipt_is_subject_error(receipt, *, stage=None):
    """Admit only known model-output diagnostics, never an unknown/source error.

    A semantic receipt also reports current-input, identity and source-use
    custody failures.  Its FAIL status alone cannot authorize row isolation.
    The unversioned B policy receipt is admitted only inside pass-b acceptance.
    """
    if not isinstance(receipt, dict) or receipt.get('status') != 'FAIL':
        return False
    contract = receipt.get('contract')
    if stage == 'pass-a' and contract == 'm12cr-pass-a-normalization-validation-v1':
        nested = [receipt.get(key) for key in ('shape', 'legacy_semantic')]
        return (all(isinstance(row, dict) and row.get('status') in {'PASS', 'FAIL'} for row in nested)
                and any(row['status'] == 'FAIL' for row in nested)
                and all(row['status'] == 'PASS' or response_receipt_is_subject_error(row, stage=stage)
                        for row in nested)
                and not receipt.get('errors'))
    if stage == 'pass-a' and contract in {
        'm12cs-pass-a-output-price-technical-language-scan-v1',
        'm12cs-pass-a-output-price-technical-language-scan-v2',
    }:
        hits = receipt.get('hits')
        return (not receipt.get('errors') and isinstance(hits, list) and bool(hits)
                and all(isinstance(hit, dict) and set(hit) == {'path', 'token'}
                        and isinstance(hit['path'], str) and hit['path'].startswith('$output')
                        and isinstance(hit['token'], str) and bool(hit['token']) for hit in hits))
    errors = receipt.get('errors')
    if not isinstance(errors, list) or not errors or any(not isinstance(e, str) for e in errors):
        return False
    if stage == 'pass-b' and contract is None:
        return set(receipt) <= {'status', 'errors'} and all(e in B_POLICY_OUTPUT_ERRORS for e in errors)
    if stage != 'pass-a' or contract not in {
        'm12cr-pass-a-shape-validation-v1', 'm12cq-pass-a-semantic-validation-v1',
    }:
        return False
    shape = contract == 'm12cr-pass-a-shape-validation-v1'

    def known(error):
        if shape and error in A_SHAPE_OUTPUT_ERRORS:
            return True
        ticker, separator, code = error.partition(':')
        return bool(separator and re.fullmatch('[A-Za-z0-9._-]{1,40}', ticker)
                    and _a_output_code(code, shape=shape))

    per_ticker = receipt.get('per_ticker', {})
    return (all(known(error) for error in errors)
            and isinstance(per_ticker, dict)
            and all(isinstance(rows, list) and all(isinstance(code, str)
                    and _a_output_code(code, shape=shape) for code in rows)
                    for rows in per_ticker.values()))


class ResponseValidationError(ValueError):
    """Only a reported model-output validation failure, not owner/input drift."""

    def __init__(self, errors):
        self.errors = [str(error) for error in errors] or ['model_output_validation_failed']
        super().__init__('; '.join(self.errors))


def response_errors(receipt):
    errors = receipt.get('errors') or receipt.get('hits')
    if not errors and receipt.get('contract') == 'm12cr-pass-a-normalization-validation-v1':
        errors = [error for key in ('shape', 'legacy_semantic')
                  if isinstance(receipt.get(key), dict) and receipt[key].get('status') == 'FAIL'
                  for error in response_errors(receipt[key])]
    if not errors:
        errors = [receipt.get('reason') or receipt.get('status') or 'model_output_validation_failed']
    return [item if isinstance(item, str) else json.dumps(item, sort_keys=True, ensure_ascii=False)
            for item in errors]


def _failure(subjects, classification, errors):
    return {ticker: dict(classification=classification, errors=list(errors)) for ticker in subjects}


def split_subject_output(stage, output, schema, subjects, validate_schema):
    """Locate an output error without dropping any malformed/unrequested keys.

    An undecodable or ambiguous batch has no attributable good rows.  Only that
    batch is quarantined.  Caller/source/request binding is checked by the
    session before this function is entered.
    """
    subjects = list(subjects)
    if stage not in STAGES or not subjects or len(set(subjects)) != len(subjects):
        raise ValueError('subject_partition_invalid_request_scope')
    if not isinstance(schema, dict) or not isinstance(schema.get('properties'), dict):
        raise ValueError('subject_partition_invalid_request_schema')
    properties = schema['properties']
    roots = {OUTPUT_KEYS[stage], 'limits'} & set(properties)
    if (not roots or set(properties) != roots or schema.get('type') != 'object'
            or not set(schema.get('required', [])) <= roots):
        raise ValueError('subject_partition_invalid_request_schema')
    owners = {}
    for root in roots:
        node = properties[root]
        if (not isinstance(node, dict) or node.get('type') != 'object'
                or not isinstance(node.get('properties'), dict)):
            raise ValueError('subject_partition_invalid_request_schema')
        expected = set(node['properties'])
        if (expected - set(subjects) or set(node.get('required', [])) != expected):
            raise ValueError('subject_partition_request_schema_coverage')
        for ticker in expected:
            if ticker in owners:
                raise ValueError('subject_partition_ambiguous_request_schema')
            owners[ticker] = root
    if set(owners) != set(subjects):
        raise ValueError('subject_partition_request_schema_coverage')
    # Validate the frozen caller scope before inspecting model-controlled data.
    # An invalid request must never be relabelled as a recoverable model error.
    if not isinstance(output, dict):
        return {}, _failure(subjects, 'PROVIDER_SCHEMA_FAILURE', ['response_object_required'])
    if set(output) - roots or set(schema.get('required', [])) - set(output):
        return {}, _failure(subjects, 'PROVIDER_SCHEMA_FAILURE', ['batch_response_root_scope'])
    for root in roots:
        actual = output.get(root)
        if not isinstance(actual, dict) or set(actual) - set(properties[root]['properties']):
            return {}, _failure(subjects, 'PROVIDER_SCHEMA_FAILURE', ['batch_response_subject_scope'])
    ready, rejected = {}, {}
    for ticker in subjects:
        root = owners[ticker]
        if ticker not in output[root]:
            rejected[ticker] = dict(classification='PROVIDER_SCHEMA_FAILURE', errors=['missing_subject_output'])
            continue
        errors = validate_schema(output[root][ticker], properties[root]['properties'][ticker])
        if errors:
            rejected[ticker] = dict(classification='PROVIDER_SCHEMA_FAILURE',
                                    errors=[str(error) for error in errors])
            continue
        # The domain owner still receives its original map names, with exactly
        # one subject. Empty map roots are retained, including limitation rows.
        ready[ticker] = {key: ({ticker: deepcopy(output[root][ticker])} if key == root else {})
                         for key in roots}
    return ready, rejected


def validate_subject_partition(proof, attempt, *, payload_sha256=None, subjects=None, stage=None):
    hashes = {'slot_id', 'request_sha256', 'response_sha256', 'validation_receipt_sha256',
              'prompt_sha256', 'schema_sha256'}
    keys = hashes | {'contract', 'stage', 'attempt_id', 'attempts', 'requested_subjects',
                     'accepted_subjects', 'rejected'}
    if not isinstance(proof, dict) or set(proof) != keys:
        raise ValueError('model_subject_partition_shape')
    requested, accepted, rejected = (proof[key] for key in
                                      ('requested_subjects', 'accepted_subjects', 'rejected'))
    if (proof['contract'] != CONTRACT or proof['stage'] not in STAGES
            or stage is not None and proof['stage'] != stage
            or any(not isinstance(proof[key], str) or not re.fullmatch('[a-f0-9]{64}', proof[key]) for key in hashes)
            or not isinstance(requested, list) or not requested
            or any(not isinstance(t, str) or not re.fullmatch('[A-Za-z0-9._-]{1,40}', t) for t in requested)
            or len(set(requested)) != len(requested)
            or not isinstance(accepted, list) or any(not isinstance(t, str) for t in accepted)
            or len(set(accepted)) != len(accepted)
            or not isinstance(rejected, dict) or not rejected
            or set(accepted) & set(rejected) or set(accepted) | set(rejected) != set(requested)
            or accepted != [t for t in requested if t not in rejected]
            or subjects is not None and requested != list(subjects)
            or type(proof['attempts']) is not int or proof['attempts'] not in (1, 2, 3)
            or not isinstance(attempt, dict) or proof['attempts'] != attempt.get('ordinal')
            or any(proof[key] != attempt.get(key) for key in ('attempt_id', 'prompt_sha256', 'schema_sha256'))
            or payload_sha256 is not None and proof['request_sha256'] != payload_sha256):
        raise ValueError('model_subject_partition_binding')
    for row in rejected.values():
        if (not isinstance(row, dict) or set(row) != {'classification', 'errors'}
                or row['classification'] not in CLASSIFICATIONS
                or not isinstance(row['errors'], list) or not row['errors']
                or any(not isinstance(error, str) or not error for error in row['errors'])):
            raise ValueError('model_subject_partition_errors')
    return proof


def unavailable_subjects(partitions, *, before_stage=None):
    order = {'MARKET': 0, 'CORE': 1, 'A': 2, 'B': 3, 'B2': 4,
             'BUSINESS_CORE': 1, 'INVESTMENT_DECISION': 2}
    return {ticker for proof in (partitions or {}).values()
            if before_stage is None or order[proof['stage']] < order[before_stage]
            for ticker in proof['rejected']}


def partition_omissions(plan, partitions, bound, attempts):
    planned = {slot.slot_id: slot for slot in plan.all_slots}
    result = {}
    for slot_id, proof in (partitions or {}).items():
        slot, scope, history = planned.get(slot_id), bound.get(slot_id), attempts.get(slot_id)
        if slot is None or not scope or not history or proof['slot_id'] != slot_id:
            raise ValueError('model_subject_partition_outside_plan')
        validate_subject_partition(proof, history[-1], payload_sha256=scope['payload_sha256'],
                                   subjects=scope['subjects'], stage=slot.stage)
        for ticker, failure in proof['rejected'].items():
            if ticker in result:
                raise ValueError('model_subject_partition_duplicate_omission')
            suffix = 'SEMANTIC_REJECTED' if failure['classification'] == 'SEMANTIC_REJECT' else failure['classification']
            result[ticker] = dict(status=f'{slot.stage}_{suffix}', slot_id=slot_id,
                request_sha256=proof['request_sha256'], response_sha256=proof['response_sha256'],
                attempts=proof['attempts'], classification=failure['classification'],
                output_errors=deepcopy(failure['errors']), partition_sha256=digest(proof))
    return result


def verify_partition_files(directory, proof):
    """Cold verification against original response bytes and local diagnostics."""
    from app.services.research_artifact_budget import plain_path
    directory = plain_path(Path(directory))
    raw = plain_path(directory/'response.raw').read_bytes()
    saved = json.loads(plain_path(directory/'subject-partition.json').read_bytes())
    validation = json.loads(plain_path(directory/'partition-validation.json').read_bytes())
    receipt = json.loads(plain_path(directory/'receipt.json').read_bytes())
    if (saved != proof or hashlib.sha256(raw).hexdigest() != proof['response_sha256']
            or digest(validation) != proof['validation_receipt_sha256']
            or validation.get('contract') != 'subject-output-validation-v1'
            or validation.get('stage') != proof['stage']
            or validation.get('request_sha256') != proof['request_sha256']
            or validation.get('requested_subjects') != proof['requested_subjects']
            or validation.get('accepted_subjects') != proof['accepted_subjects']
            or validation.get('rejected') != proof['rejected']
            or receipt.get('subject_partition_sha256') != digest(proof)
            or receipt.get('request_sha256') != proof['request_sha256']
            or receipt.get('ordinal') != proof['attempts']
            or receipt.get('classification') != ('PARTIAL_OUTPUT' if proof['accepted_subjects'] else 'REJECTED_OUTPUT')
            or receipt.get('raw_sha256') != proof['response_sha256']):
        raise ValueError('model_subject_partition_artifact_drift')
    return validation
