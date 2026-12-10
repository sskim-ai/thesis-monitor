"""Business input wire reduction only; full authority remains the semantic owner."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from app.services.model_input_projection import project_context, projection_receipt
from app.services.unified_snapshot_contract import digest, encoded


def authority(ref, uses):
    return dict(ref_id=ref, allowed_uses=uses, prohibited_uses=['ENTRY'] if 'ENTRY' not in uses else [],
                authority_state='RESOLVED', source_metadata_sha256='f'*64,
                independence_group=ref, denial_reasons=['fixture-restriction'])


def context():
    return {'TEST': dict(
        authority=dict(authority_manifest_sha256='a'*64, authority_records=[
            authority('entry:unused', ['CONTEXT', 'ENTRY', 'PRICE_ENTRY_CONTEXT']),
            authority('business:profit', ['BUSINESS_CONTEXT', 'OVERALL_DIRECTION']),
            authority('business:class', ['ENTRY', 'PASS_A_ARCHETYPE']),
            authority('business:valuation', ['PRICE_ENTRY_CONTEXT', 'VALUATION']),
            authority('quality:only', ['CONFIDENCE', 'CONTEXT'])]),
        metadata=[dict(ref_id='business:profit')],
        observed_propositions={'observed:profit': {'source_ref': 'business:profit'}},
        economic_context=dict(observations=[dict(ref_id='filing:profit', source_hash='b'*64, value=12)]),
        classification_input=dict(archetype_context_refs=['business:class']),
        valuation_assumptions=dict(evidence=[dict(source_refs=['business:valuation'], value=4)])),
        'LIMIT': dict(mode='UNKNOWN_LIMIT', source_hash='c'*64)}


def test_combined_projection_preserves_every_analytic_subtree_and_mixed_permissions():
    full = context()
    original = deepcopy(full)
    wire, audit = project_context('BUSINESS_CORE', full)
    assert full == original
    assert wire['LIMIT'] == original['LIMIT']
    row = wire['TEST']
    assert {k: v for k, v in row.items() if k != 'authority'} == {
        k: v for k, v in original['TEST'].items() if k != 'authority'}
    expected = original['TEST']['authority']['authority_records'][1:]
    assert row['authority']['authority_records'] == [
        {k: v for k, v in item.items() if k != 'source_metadata_sha256'} for item in expected]
    assert 'authority_manifest_sha256' not in row['authority']
    assert audit['omitted_refs'] == ['entry:unused']
    assert audit['removed_fields']['/TEST/authority/authority_records/0'] == 'ENTRY_ONLY_OUTSIDE_CORE'
    assert project_context('business-core', full) == (wire, audit)
    assert project_context('BUSINESS_CORE', wire)[0] == wire


@pytest.mark.parametrize('location', ['metadata', 'observed_propositions', 'classification_input',
                                     'valuation_assumptions', 'economic_context'])
def test_entry_only_ref_in_analytic_scope_refuses_projection(location):
    full = context()
    row = full['TEST']
    if location == 'metadata':
        row[location].append(dict(ref_id='entry:unused'))
    elif location == 'observed_propositions':
        row[location]['invalid'] = dict(source_ref='entry:unused')
    elif location == 'classification_input':
        row[location]['archetype_context_refs'].append('entry:unused')
    elif location == 'valuation_assumptions':
        row[location]['evidence'].append(dict(source_refs=['entry:unused']))
    else:
        row[location]['observations'].append(dict(ref_id='entry:unused'))
    before = deepcopy(full)
    with pytest.raises(ValueError, match='core_entry_only_ref_in_analytic_inputs'):
        project_context('BUSINESS_CORE', full)
    assert full == before


def test_receipt_binds_full_semantics_and_exact_wire():
    full = context()
    wire, _ = project_context('BUSINESS_CORE', full)
    schema = {'type': 'object'}
    prompt = 'Fixture\nFROZEN_CONTEXT:\n' + encoded(wire).decode() + '\n'
    payload = dict(prompt=prompt, input=wire, response_schema=schema)
    receipt = projection_receipt('business-core', list(full), full, payload, validation_schema=schema)
    assert receipt['validation_context_sha256'] == digest(full)
    assert receipt['wire_context_sha256'] == digest(wire)
    assert receipt['payload_sha256'] == digest(payload)
    wrong = deepcopy(payload)
    wrong['input']['TEST']['classification_input']['archetype_context_refs'] = []
    with pytest.raises(ValueError, match='model_wire_context_projection_drift'):
        projection_receipt('BUSINESS_CORE', list(full), full, wrong, validation_schema=schema)


def test_legacy_core_behavior_remains_unchanged():
    full = context()
    row = full['TEST']
    row.pop('classification_input')
    row.pop('valuation_assumptions')
    wire, _ = project_context('CORE', full)
    assert [r['ref_id'] for r in wire['TEST']['authority']['authority_records']] == [
        'business:profit', 'quality:only']
    assert 'source_hash' not in wire['TEST']['economic_context']['observations'][0]
    assert 'source_hash' not in wire['LIMIT']


def test_session_captures_full_validation_and_projected_wire_then_accepts(monkeypatch, tmp_path):
    # Use the existing integrated owner fixture; no model calls or new authority.
    from tests.test_integrated_business_core import runtime_fixture
    session, request, output = runtime_fixture(monkeypatch, tmp_path)
    directory = Path(request['directory'])
    full = json.loads((directory/'subject-context.json').read_bytes())
    wire = json.loads((directory/'wire-context.json').read_bytes())
    proof = json.loads((directory/'wire-projection.json').read_bytes())
    assert request['wire_projection_sha256'] == digest(proof)
    assert full != wire or proof['omitted_refs'] == []
    assert wire == project_context('BUSINESS_CORE', full)[0] == request['payload']['input']
    assert proof['validation_context_sha256'] == digest(full)
    session.verify_model_build('BUSINESS_CORE', request)
    result = session.accept('BUSINESS_CORE', request, output, isolate_output=True)
    assert result['accepted_subjects'] == request['subjects'] and not result['rejected']
    assert json.loads((directory/'subject-context.json').read_bytes()) == full


def test_session_rejects_modified_wire_before_dispatch(monkeypatch, tmp_path):
    from tests.test_integrated_business_core import runtime_fixture
    session, request, _ = runtime_fixture(monkeypatch, tmp_path)
    path = Path(request['directory'])/'wire-context.json'
    wire = json.loads(path.read_bytes())
    wire[request['subjects'][0]]['unexpected_value'] = 1
    path.write_bytes(encoded(wire)+b'\n')
    with pytest.raises(ValueError, match='production_model_wire_projection_drift'):
        session.verify_model_build('BUSINESS_CORE', request)
