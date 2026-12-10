"""Versioned explanation guidance preserves archived prompts and output authority."""

from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace

import pytest

from app.services import decision_comparison_guidance as guidance
from app.services import new_buyer_request_owner as owner
from app.services.new_buyer_v2_contract import prompt_for
from app.services.production_monitoring_session import ProductionMonitoringSession
from app.services.unified_snapshot_contract import digest
from tests.test_decision_comparison_delivery import request_inputs, wire_choice
from tests.test_decision_comparison_guidance import _legacy_b2


@pytest.mark.parametrize('name,expected', [
    ('B2_GUIDANCE_V1', '92bb2d47d14c021f0150af1a6b1194ef8f8fa1d80220858d6228e50050b174a7'),
    ('FINANCIAL_BRIDGE_GUIDANCE_V1', 'db9ff3f62e42d70c2929ee207b1f9bc0920794024e4783c8aa0478c6b6dc0135'),
    ('B_GUIDANCE_V1', 'd4d319fd3348aefd6749260dc2c542ddb6190a38decec391c8a78feae772144c'),
])
def test_v1_guidance_keeps_recorded_bytes(name, expected):
    assert sha256(getattr(guidance, name).encode()).hexdigest() == expected


def test_v1_full_prompt_reconstructs_without_new_instructions():
    context = _legacy_b2()
    context.update({guidance.MARKER: guidance.LEGACY_VERSION,
                    'native_technical_context': {'periods': {}}})
    before = deepcopy(context)
    prompt = prompt_for(context)
    assert sha256(prompt.encode()).hexdigest() == (
        '6ce5dfb049ade5f3e527d45d7cce2b2bd14e753ced35faccede1266d9ef12c6d')
    assert prompt.count(guidance.B2_GUIDANCE_V1) == 1
    assert guidance.B2_GUIDANCE not in prompt
    assert context == before


def test_v2_economic_guidance_does_not_require_native_context_or_upgrade_v1():
    base = _legacy_b2()
    baseline = prompt_for(base)
    previous = dict(base, **{guidance.MARKER: guidance.LEGACY_VERSION})
    current = dict(base, **{guidance.MARKER: guidance.VERSION})
    assert 'native_technical_context' not in current
    assert prompt_for(previous) == baseline
    assert prompt_for(current) == baseline + '\n' + guidance.B2_GUIDANCE
    assert 'native_technical_context' not in current


@pytest.mark.parametrize('version,financial,b', [
    (guidance.LEGACY_VERSION, guidance.FINANCIAL_BRIDGE_GUIDANCE_V1, guidance.B_GUIDANCE_V1),
    (guidance.VERSION, guidance.FINANCIAL_BRIDGE_GUIDANCE, guidance.B_GUIDANCE),
])
def test_owned_batch_version_selects_one_text_without_mutation(version, financial, b):
    contexts = {'SYNTHETIC': {guidance.MARKER: version, 'economic_context': {
        'observations': [{'ref_id': 'preserved', 'cash_balance': None}]}},
        'UNMARKED': {'economic_context': {'observations': []}}}
    before = deepcopy(contexts)
    assert guidance.financial_guidance_for(contexts) == financial
    assert guidance.b_guidance_for(contexts) == b
    assert guidance.b2_guidance_for(contexts) == ''
    assert contexts == before


def test_unknown_and_mixed_versions_are_not_upgraded_or_found_in_private_text():
    for contexts in (
        {guidance.MARKER: ['decision-comparison-v2']},
        {'A': {guidance.MARKER: guidance.LEGACY_VERSION},
         'B': {guidance.MARKER: guidance.VERSION}},
        {'A': {'independent_analysis': {guidance.MARKER: guidance.VERSION}}},
    ):
        assert guidance.b2_guidance_for(contexts) == ''
        assert guidance.financial_guidance_for(contexts) == ''
        assert guidance.b_guidance_for(contexts) == ''


def test_new_b2_wire_receives_one_guidance_with_existing_schema_and_frozen_actions(monkeypatch):
    args, _ = request_inputs(with_holder=False)
    before = deepcopy(args)
    request = owner.build_request(**args, step2_quality=True, compact_wire=True)
    payload = owner.provider_payload(request, expected_request_sha256=request['request_sha256'])
    assert payload['input'][guidance.MARKER] == guidance.VERSION
    assert '-' + guidance.VERSION in payload['input']['prompt_version']
    assert payload['prompt'].count(guidance.B2_GUIDANCE) == 1
    assert guidance.B2_GUIDANCE_V1 not in payload['prompt']
    semantic = owner.semantic_input(request)
    result, expanded, _ = owner.evaluate_wire_output(wire_choice(request), request,
        expected_request_sha256=request['request_sha256'])
    assert result['status'] == 'PASS', result
    assert expanded['new_buyer_shadow']['timing_context'] == semantic['timing_context']
    with monkeypatch.context() as old_version:
        old_version.setattr(guidance, 'VERSION', guidance.LEGACY_VERSION)
        prior = owner.build_request(**args, step2_quality=True, compact_wire=True)
        prior_payload = owner.provider_payload(prior, expected_request_sha256=prior['request_sha256'])
    assert payload['response_schema'] == prior_payload['response_schema']
    # The expanded schema embeds each request's own input digest. Its wire
    # contract is unchanged, while both requests retain independent bindings.
    assert request['request_sha256'] != prior['request_sha256']
    assert args == before


@pytest.mark.parametrize('stage', ['core', 'pass-b'])
def test_new_capture_delivers_each_stage_text_once_with_original_source_and_schema(tmp_path, stage):
    row = dict(economic_context=dict(observations=[dict(
        ref_id='source:cash', kind='REPORTED_COMPARISON',
        observation=dict(cash_balance=12, cash_as_of='2026-09-30',
                         cumulative_ocf=-3, duration='9M', currency='USD'))],
        relationships=[]))
    if stage == 'pass-b':
        row['valuation_context'] = None
    original = {'EXAMPLE': row}
    before = deepcopy(original)
    spec = dict(batch=1, market='us', subjects=['EXAMPLE'])
    session = SimpleNamespace(_verify_native_source=lambda: None, _manual_source_owner=None,
        _core_recovery_specs={}, batch_topology=lambda: [spec], decision_batch_topology=lambda: [spec],
        valuation_context=lambda ticker: None, market='us', requests=tmp_path,
        gen='synthetic-generation', source_gen='synthetic-source', compact_model_input=True)
    schema = dict(type='object', properties=dict(observed=dict(type='boolean')),
                  required=['observed'], additionalProperties=False)
    captured = ProductionMonitoringSession.capture(
        session, stage, spec, original, schema, 'Preserved stage prompt.')
    payload = captured['payload']
    assert payload['input']['EXAMPLE'][guidance.MARKER] == guidance.VERSION
    assert payload['prompt'].count(guidance.FINANCIAL_BRIDGE_GUIDANCE) == 1
    assert payload['prompt'].count(guidance.B_GUIDANCE) == (1 if stage == 'pass-b' else 0)
    assert guidance.FINANCIAL_BRIDGE_GUIDANCE_V1 not in payload['prompt']
    assert payload['response_schema'] == schema
    assert captured['payload_sha256'] == digest(payload)
    assert original == before

