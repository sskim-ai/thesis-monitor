"""Complete method prose is future-only guidance, not an acceptance gate."""
from copy import deepcopy

import pytest

from app.services import new_buyer_v2_contract as contract
from app.services import new_buyer_request_owner as owner
from app.services import new_buyer_base_contract as base
from app.services import b2_dec09_archive_pins as archive
from app.services import production_b2_execution as execution
from app.services.economic_review_context import B2_CONDITIONAL_GUIDANCE
from app.services.unified_snapshot_contract import digest
from scripts.m12cs_r1_provider_schema import (
    project_provider_wire_schema, scan_provider_structured_output_schema,
)
from tests.test_c63_historical_price_context import request as history_request
from tests.test_newbuyer_b2_v2 import inputs
from tests.test_production_economic_methods import request_and_auth


def opt_in(data):
    data = deepcopy(data)
    data['step2_quality_version'] = 1
    for key in ('prompt_version', 'schema_version'):
        data[key] += contract.METHOD_REVIEW_PROSE_SUFFIX
    return data


def acceptance_shape(schema):
    """Descriptions and the input identity bind prose without new predicates."""
    if isinstance(schema, list):
        return [acceptance_shape(value) for value in schema]
    if not isinstance(schema, dict):
        return schema
    return {key: ({'const': 'INPUT_IDENTITY'} if key == 'input_sha256' else acceptance_shape(value))
            for key, value in schema.items() if key != 'description'}


def test_historical_method_guidance_keeps_original_acceptance_limits():
    old = deepcopy(owner.semantic_input(history_request()))
    old.update(step2_quality_version=1,
               economic_price_diagnostics={'official': {'PER': {}, 'PBR': {}}})
    new = opt_in(old)
    before, after = contract.output_schema(old), contract.output_schema(new)
    assert acceptance_shape(before) == acceptance_shape(after)
    assert contract.METHOD_REASON_FORMAT not in contract.prompt_for(old)
    assert contract.METHOD_REASON_FORMAT in contract.prompt_for(new)
    for branch in after['anyOf']:
        methods = branch['properties']['economic_price_review']['properties']['method_reviews']
        for method in methods['properties'].values():
            reason = method['properties']['reason']
            assert reason['description'] == contract.METHOD_REASON_FORMAT
            assert (reason['minLength'], reason['maxLength']) == (1, 240)
            assert not base.validate_json_schema('가' * 240, reason)
            assert base.validate_json_schema('가' * 241, reason)
    wire, _ = project_provider_wire_schema(base.obj({'new_buyer_shadow': after}))
    assert scan_provider_structured_output_schema(wire)['status'] == 'PASS'
    assert 'Rewrite and shorten whole sentences' in str(wire)


def test_scenario_guidance_keeps_empty_catalog_and_selected_boundaries(tmp_path):
    request, _, _ = request_and_auth(tmp_path)
    old = owner.semantic_input(request)
    new = opt_in(old)
    before, after = contract.output_schema(old), contract.output_schema(new)
    assert acceptance_shape(before) == acceptance_shape(after)
    for branch in after['anyOf']:
        for scenario in branch['properties']['method_scenario_review']['anyOf']:
            reason = scenario['properties']['rationale']
            assert reason == dict(type='string', minLength=1, maxLength=320,
                                  description=contract.SCENARIO_REASON_FORMAT)
            assert not base.validate_json_schema('미완결이어도 기존 의미 검증으로 처리', reason)
    assert B2_CONDITIONAL_GUIDANCE in contract.prompt_for(new)


def test_fresh_step2_wire_opts_in_and_reads_back_without_changing_parent():
    args = inputs()
    parent = args['v1_request']
    parent['subject']['economic_context'] = dict(observations=[], relationships=[])
    parent['output_schema'] = base.output_schema(parent['subject'])
    parent['request_sha256'] = digest({k: v for k, v in parent.items() if k != 'request_sha256'})
    before = deepcopy(parent)
    request = owner.build_request(**args, step2_quality=True, compact_wire=True)
    semantic = owner.semantic_input(request)
    assert all(contract.METHOD_REVIEW_PROSE_SUFFIX in semantic[key]
               for key in ('prompt_version', 'schema_version'))
    assert semantic['source_quality_context']['contract'] == 'source-quality-presentation-v4'
    assert contract.SCENARIO_REASON_FORMAT in request['provider_request']['prompt']
    assert owner.provider_payload(request, expected_request_sha256=request['request_sha256']) == request['provider_request']
    assert parent == before


def test_unmarked_legacy_method_prompt_keeps_its_prechange_bytes(tmp_path):
    request, _, _ = request_and_auth(tmp_path, legacy_batch3a=True)
    semantic = owner.semantic_input(request)
    assert digest(contract.prompt_for(semantic)) == '49fc350166919243b358ce99a402d362d6e64b7c63119438aee77e0b3751a89d'
    assert contract.METHOD_REASON_FORMAT not in contract.prompt_for(semantic)
    assert B2_CONDITIONAL_GUIDANCE not in contract.prompt_for(semantic)
    assert owner.provider_payload(request, expected_request_sha256=request['request_sha256']) == request['provider_request']


def test_reviewed_prechange_validator_only_permits_archived_read(tmp_path):
    request, auth, binding = request_and_auth(tmp_path, legacy_batch3a=True)
    pin, = archive.reviewed_archive_pins(request, owner.semantic_input(request))
    original = auth.model_copy(update={'validator_sha256': pin})
    execution.verify_authorization(request, original, **binding, archived=True)
    with pytest.raises(ValueError, match='authorization_drift'):
        execution.verify_authorization(request, original, **binding)
    with pytest.raises(ValueError, match='authority_mismatch|authorization_drift'):
        execution.verify_authorization(request, original.model_copy(update={
            'owner_sha256': digest('changed-parent')}), **binding, archived=True)


def test_new_generations_cannot_borrow_reviewed_prechange_pin(tmp_path):
    old, _, _ = request_and_auth(tmp_path / 'old', legacy_batch3a=True)
    legacy = owner.semantic_input(old)
    assert archive.reviewed_archive_pins(old, legacy)
    assert not archive.reviewed_archive_pins(old, opt_in(legacy))
    future = deepcopy(legacy)
    future['source_quality_context'] = {'contract': 'source-quality-presentation-v4'}
    assert not archive.reviewed_archive_pins(old, future)
    request, auth, binding = request_and_auth(tmp_path / 'new')
    assert not archive.reviewed_archive_pins(request, owner.semantic_input(request))
    old_pin, = archive.reviewed_archive_pins(old, legacy)
    with pytest.raises(ValueError, match='authorization_drift'):
        execution.verify_authorization(request, auth.model_copy(update={'validator_sha256': old_pin}),
                                       **binding, archived=True)
