"""Synthetic compact wire choices and offline custody through the real B2 owner."""
import asyncio
from copy import deepcopy
import json

import pytest

from app.services import new_buyer_compact_output as compact
from app.services import new_buyer_request_owner as owner
from app.services.production_b2_execution import (
    B2OutputReject,
    authorize_b2,
    execute_b2,
    recover_saved_b2,
    verify_accepted_artifact,
    verify_authorization,
)
from app.services.unified_snapshot_contract import digest
from app.services.vnext_execution_profile import SOL_HIGH_V1
from tests.test_newbuyer_b2_contract import instantiate
from tests.test_newbuyer_b2_v2 import inputs
from tests.test_production_b2_execution import Transport


def request_and_auth(*, compact_wire_contract=compact.CONTRACT, **kwargs):
    data = inputs(**kwargs)
    frozen = data['v1_request']
    subject = frozen['subject']
    subject['frozen_authority'] = {key: digest(key) for key in ('core', 'pass_a', 'accepted_b', 'context')}
    from app.services.new_buyer_base_contract import output_schema

    frozen['output_schema'] = output_schema(subject)
    frozen['request_sha256'] = digest({k: v for k, v in frozen.items() if k != 'request_sha256'})
    request = owner.build_request(**data, compact_wire=True, compact_wire_contract=compact_wire_contract)
    binding = dict(generation_id=subject['source_generation_id'], source_envelope_sha256=digest('source-envelope'),
                   owner_sha256=digest('owner'), core_sha256=digest('core'), pass_a_sha256=digest('pass_a'),
                   pass_b_sha256=digest('accepted_b'))
    return request, authorize_b2(request, **binding, execution_profile=SOL_HIGH_V1), binding


def _wire(branch):
    return dict(new_buyer_shadow=instantiate(compact.split_branch(branch)[0]))


@pytest.mark.parametrize('scenario', [{}, {'risk': True}, {'denied': ('PER', 'FORWARD_PE')},
                                      {'confidence': True}, {'timing': 'WAIT_FOR_ZONE'}])
def test_compact_all_legal_branches_expand_without_changing_legacy_semantics(scenario):
    request, _, _ = request_and_auth(**scenario)
    provider = owner.provider_payload(request, expected_request_sha256=request['request_sha256'])
    assert provider['input'] != owner.semantic_input(request)
    assert request['input_projection']['validation_context_sha256'] == digest(owner.semantic_input(request))
    for branch in request['output_schema']['anyOf']:
        reduced, fixed = compact.split_branch(branch)
        wire = dict(new_buyer_shadow=instantiate(reduced))
        verdict, expanded, proof = owner.evaluate_wire_output(wire, request,
            expected_request_sha256=request['request_sha256'])
        assert verdict['status'] == 'PASS', verdict
        assert expanded == {'new_buyer_shadow': instantiate(branch)}
        assert proof['semantic_input_sha256'] == digest(owner.semantic_input(request))
        assert proof['wire_output_sha256'] == digest(wire) and proof['expanded_output_sha256'] == digest(expanded)
        derived = branch['properties']['reason_class']['const'] in {'VALUATION_NEUTRAL', 'VALUATION_BURDENSOME'}
        assert len(proof['fields']) == len(fixed) + int(derived) and proof['matching_branch_count'] == 1
        reintroduced = deepcopy(wire)
        reintroduced['new_buyer_shadow']['active_risk_refs'] = []
        assert owner.validate_result(reintroduced, request,
            expected_request_sha256=request['request_sha256'])['status'] == 'FAIL'


def test_compact_valuation_reason_uses_one_validated_model_selection():
    request, _, _ = request_and_auth()
    branch = next(r for r in request['output_schema']['anyOf']
                  if r['properties']['reason_class']['const'] == 'VALUATION_NEUTRAL')
    wire = _wire(branch)
    assert 'reason_evidence_refs' not in wire['new_buyer_shadow']
    with pytest.raises(ValueError, match='not_unique'):
        compact.expand(wire, dict(anyOf=[branch, branch]))
    selected = ['valuation:PER', 'valuation:FORWARD_PE']
    wire['new_buyer_shadow']['valuation_context']['valuation_evidence_refs'] = selected
    before = deepcopy(wire)
    verdict, expanded, proof = owner.evaluate_wire_output(wire, request,
        expected_request_sha256=request['request_sha256'])
    assert verdict['status'] == 'PASS' and wire == before
    assert expanded['new_buyer_shadow']['reason_evidence_refs'] == selected
    derived = [row for row in proof['fields'] if row['source'] == 'VALIDATED_MODEL_SELECTED_VALUATION_REFS']
    assert len(derived) == 1 and derived[0]['value_sha256'] == digest(selected)
    wire['new_buyer_shadow']['reason_evidence_refs'] = selected
    assert owner.validate_result(wire, request, expected_request_sha256=request['request_sha256'])['status'] == 'FAIL'


@pytest.mark.parametrize('refs', [['unknown:fact'], ['valuation:PER', 'valuation:PER'], []])
def test_compact_alias_does_not_repair_invalid_model_evidence(refs):
    request, _, _ = request_and_auth()
    branch = next(r for r in request['output_schema']['anyOf']
                  if r['properties']['reason_class']['const'] == 'VALUATION_BURDENSOME')
    wire = _wire(branch)
    wire['new_buyer_shadow']['valuation_context']['valuation_evidence_refs'] = refs
    assert owner.validate_result(wire, request, expected_request_sha256=request['request_sha256'])['status'] == 'FAIL'


def test_legacy_compact_duplicate_ref_rejection_is_not_rewritten():
    request, _, _ = request_and_auth(compact_wire_contract=compact.LEGACY_CONTRACT)
    branch = next(r for r in request['output_schema']['anyOf']
                  if r['properties']['reason_class']['const'] == 'VALUATION_NEUTRAL')
    wire = dict(new_buyer_shadow=instantiate(compact.split_branch(
        branch, wire_contract=compact.LEGACY_CONTRACT)[0]))
    wire['new_buyer_shadow']['reason_evidence_refs'] = ['valuation:FORWARD_PE']
    wire['new_buyer_shadow']['valuation_context']['valuation_evidence_refs'] = ['valuation:PER']
    original = deepcopy(wire)
    assert owner.validate_result(wire, request, expected_request_sha256=request['request_sha256'])['errors'] == [
        'V2_REASON_VALUATION_REF_MISMATCH']
    assert wire == original


@pytest.mark.parametrize('tamper', ['raw', 'wire', 'expanded', 'receipt', 'request'])
def test_compact_accept_cold_read_saved_recovery_and_tamper(tmp_path, tamper):
    request, auth, binding = request_and_auth(denied=('PER', 'FORWARD_PE'))
    wire = _wire(request['output_schema']['anyOf'][0])
    raw = json.dumps(wire, indent=2).encode()
    transport = Transport([raw])
    result = asyncio.run(execute_b2(request, auth, current_binding=binding, transport=transport, directory=tmp_path))
    expected = auth.model_dump(mode='json')
    assert result['contract'] == 'production-b2-accepted-result-v2' and result['wire_output'] == wire
    assert result['output'] != wire
    assert result['output']['new_buyer_shadow']['input_sha256'] == digest(owner.semantic_input(request))
    assert len(transport.calls) == 1 and transport.calls[0][1]['timeout'] == 600
    assert (tmp_path/'attempt-1/response.raw').read_bytes() == raw
    assert verify_accepted_artifact(tmp_path, result, expected) == request
    assert recover_saved_b2(request, auth, current_binding=binding, directory=tmp_path) == result
    if tamper == 'raw':
        (tmp_path/'attempt-1/response.raw').write_bytes(raw+b'\n')
    elif tamper == 'wire':
        result['wire_output']['new_buyer_shadow']['new_buyer'] = 'ATTRACTIVE'
    elif tamper == 'expanded':
        result['output']['new_buyer_shadow']['input_sha256'] = '0'*64
        result['output_sha256'] = digest(result['output'])
    elif tamper == 'receipt':
        result['expansion_receipt']['matching_branch_count'] = 2
    else:
        request['semantic_input']['ticker'] = 'OTHER'
        (tmp_path/'request.json').write_text(json.dumps(request))
    if tamper in ('wire', 'expanded', 'receipt'):
        (tmp_path/'accepted.json').write_text(json.dumps(result))
    with pytest.raises(ValueError):
        verify_accepted_artifact(tmp_path, result, expected)


def test_compact_noncanonical_json_keys_reject_without_retry(tmp_path):
    request, auth, binding = request_and_auth()
    raw = b'{"new_buyer_shadow":{},"new_buyer_shadow":{}}'
    transport = Transport([raw, raw])
    with pytest.raises(B2OutputReject) as rejected:
        asyncio.run(execute_b2(request, auth, current_binding=binding, transport=transport, directory=tmp_path,
                               isolate_output=True))
    assert rejected.value.classification == 'RESPONSE_FORM_FAILURE' and len(transport.calls) == 1
    assert (tmp_path/'attempt-1/response.raw').read_bytes() == raw


def test_archived_v2_validator_pin_is_read_only():
    from app.services.production_b2_execution import _LEGACY_VALIDATOR_SHA256
    from tests.test_production_b2_execution import request_and_auth as legacy

    request, auth, binding = legacy()
    old = auth.model_copy(update={'validator_sha256': _LEGACY_VALIDATOR_SHA256})
    verify_authorization(request, old, **binding, archived=True)
    with pytest.raises(ValueError, match='authorization_drift'):
        verify_authorization(request, old, **binding)
