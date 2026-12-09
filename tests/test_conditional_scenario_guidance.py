"""New guidance is opt-in; factual ownership and scenario authority stay intact."""
from copy import deepcopy
import hashlib

from app.services import valuation_method_owner as methods
from app.services.economic_review_context import (
    B_GUIDANCE, B_CONDITIONAL_GUIDANCE, SCENARIO_GUIDANCE_VERSION, VERSION,
    b_guidance_for,
)
from app.services.new_buyer_request_owner import semantic_input
from app.services.unified_snapshot_contract import digest
from tests.test_production_economic_methods import request_and_auth


def test_new_owned_inputs_propagate_guidance_without_changing_method_operands(tmp_path):
    request, _, _ = request_and_auth(tmp_path)
    semantic = semantic_input(request)
    current = semantic['valuation_method_owner']['inputs']
    legacy = deepcopy(current)
    legacy['economic_review_context'].pop('scenario_guidance_version')
    legacy.pop('receipt_sha256')
    legacy['receipt_sha256'] = digest(legacy)
    new_projection, old_projection = methods.model_inputs(current), methods.model_inputs(legacy)
    assert new_projection['economic_review_context']['scenario_guidance_version'] == SCENARIO_GUIDANCE_VERSION
    assert 'scenario_guidance_version' not in old_projection['economic_review_context']
    assert new_projection['denominators'] == old_projection['denominators']
    assert new_projection['methods'] == old_projection['methods']
    assert new_projection['economic_review_context']['quote_diagnostics'] == old_projection['economic_review_context']['quote_diagnostics']
    assert methods.review_schema(current) == methods.review_schema(legacy)
    assert semantic['valuation_method_catalog']['economic_review_diagnostics']['scenario_guidance_version'] == SCENARIO_GUIDANCE_VERSION
    assert b_guidance_for({'EX': {'valuation_method_inputs': new_projection}}) == B_CONDITIONAL_GUIDANCE
    assert b_guidance_for({'EX': {'valuation_method_inputs': old_projection}}) == B_GUIDANCE


def test_preserved_guidance_does_not_upgrade_unmarked_or_unknown_inputs():
    # Digest pins the previously transmitted V1 text, rather than its current name.
    assert hashlib.sha256(B_GUIDANCE.encode()).hexdigest() == 'afd1be9cc70d94bc4437b81216fc083aad0f0901f28beb416488fb36bc09ed3e'
    old = {'EX': {'valuation_method_inputs': {'economic_review_context': {'version': VERSION}}}}
    assert b_guidance_for(old) == B_GUIDANCE
    unknown = deepcopy(old)
    unknown['EX']['valuation_method_inputs']['economic_review_context']['scenario_guidance_version'] = 'unknown'
    assert b_guidance_for(unknown) == B_GUIDANCE
    assert b_guidance_for({'EX': {}}) is None


def test_opt_in_does_not_convert_model_nonproposal_into_missing_source(tmp_path):
    request, _, _ = request_and_auth(tmp_path)
    original = semantic_input(request)['valuation_method_owner']
    available = next(row for row in original['inputs']['methods'] if row['method_id'] == 'BOOK_VALUE_MULTIPLE')
    assert available['state'] == 'PROPOSAL_REVIEW_REQUIRED'
    denial = {'BOOK_VALUE_MULTIPLE': {'not_proposed': {
        'reason_code': 'INSUFFICIENT_EVIDENCE',
        'rationale': '사업 변화로 장부 수익력의 지속 가정을 뒷받침하기 어렵습니다.',
        'evidence_refs': ['business:n'],
    }}}
    bundle = methods.compile_review_bundle(original['inputs'], denial, accepted_b='accepted_b', context={})
    methods.verify_bundle(bundle)
    assert bundle['raw_method_reviews'] == denial
    assert bundle['catalog']['candidates'] == bundle['catalog']['excluded'] == []
    audit = {row['method_id']: row for row in bundle['method_review_audit']}
    assert audit['BOOK_VALUE_MULTIPLE']['state'] == 'INSUFFICIENT_EVIDENCE'
    assert audit['FY1_EPS_MULTIPLE']['state'] == 'SOURCE_UNAVAILABLE'
