"""Frozen Dec 10 shapes cannot lend old component pins to new requests."""

from copy import deepcopy

import pytest

from app.services import new_buyer_compact_output as compact
from app.services import new_buyer_request_owner as owner
from app.services import new_buyer_v2_contract as contract
from app.services import production_b2_execution as execution
from app.services.b2_dec10_archive_pins import (
    REVIEWED_MODULE_SHA256, reviewed_archive_pins, reviewed_components,
)
from app.services.new_buyer_base_contract import output_schema
from app.services.unified_snapshot_contract import digest
from app.services.vnext_execution_profile import SOL_HIGH_V2
from scripts.m12cs_r1_provider_schema import scan_provider_structured_output_schema
from tests.test_newbuyer_b2_v2 import inputs


def old_request(*, wire=compact.CONTRACT):
    """Synthetic old input only; no saved user request or result is modified."""
    data = inputs()
    frozen, subject = data['v1_request'], data['v1_request']['subject']
    subject['frozen_authority'] = {key: digest(key) for key in ('core', 'pass_a', 'accepted_b', 'context')}
    subject['economic_context'] = dict(observations=[], relationships=[])
    frozen['output_schema'] = output_schema(subject)
    frozen['request_sha256'] = digest({k: v for k, v in frozen.items() if k != 'request_sha256'})
    request = owner.build_request(**data, step2_quality=True, compact_wire=wire is not None,
                                  compact_wire_contract=wire or compact.CONTRACT)
    current = owner.semantic_input(request)
    current.pop('decision_comparison_version')
    from app.services.decision_comparison_guidance import VERSION
    current['prompt_version'] = current['prompt_version'].replace('-' + VERSION, '')
    schema = contract.output_schema(current)
    if wire is not None:
        provider, projection, wire_receipt = owner._compact_provider(current, schema, wire_contract=wire)
        request.update(semantic_input_sha256=digest(current), input_projection=projection,
                       provider_wire_receipt=wire_receipt)
    else:
        from app.services.new_buyer_base_contract import obj
        provider_schema, receipt = owner.project_provider_wire_schema(obj(dict(new_buyer_shadow=schema)))
        provider = dict(prompt=contract.prompt_for(current), input=current, response_schema=provider_schema)
        request['provider_wire_receipt'] = receipt
    request.update(output_schema=schema, provider_request=provider, request_sha256=digest(provider),
                   provider_dialect_validation=scan_provider_structured_output_schema(provider['response_schema']))
    request.pop('receipt_sha256')
    request = owner.sealed(request)
    binding = dict(generation_id=subject['source_generation_id'], source_envelope_sha256=digest('source-envelope'),
                   owner_sha256=digest('owner'), core_sha256=digest('core'), pass_a_sha256=digest('pass_a'),
                   pass_b_sha256=digest('accepted_b'))
    return request, binding


@pytest.mark.parametrize('wire', [None, compact.LEGACY_CONTRACT, compact.CONTRACT])
def test_frozen_selection_order_matches_baseline_authorization_without_mutation(monkeypatch, wire):
    request, binding = old_request(wire=wire)
    before = deepcopy(request)
    original = execution.file_sha
    with monkeypatch.context() as patch:
        patch.setattr(execution, 'file_sha', lambda module: REVIEWED_MODULE_SHA256.get(
            module.__name__.rsplit('.', 1)[-1], original(module)))
        prior = execution.authorize_b2(request, **binding, execution_profile=SOL_HIGH_V2)
    pins = reviewed_archive_pins(request, owner.semantic_input(request))
    assert pins == {prior.validator_sha256}
    assert request == before
    with pytest.raises(ValueError, match='detached_authorization_drift'):
        execution.verify_authorization(request, prior, **binding, archived=False)


@pytest.mark.parametrize('mutation', [
    'new_comparison', 'new_entry', 'unknown_key', 'future_prompt', 'reordered_prompt',
    'future_schema', 'quality_future', 'quality_extra', 'fy1_future', 'step2_bool',
    'holder_comparison', 'holder_bar', 'holder_unknown', 'holder_embedded_bar',
    'entry_extra', 'future_method_review', 'method_review_extra', 'unknown_request_key',
    'native_comparison_future',
])
def test_new_or_unknown_shape_cannot_borrow_prior_composition(mutation):
    request, _ = old_request()
    current = deepcopy(owner.semantic_input(request))
    if mutation == 'new_comparison': current['decision_comparison_version'] = 'decision-comparison-v1'
    elif mutation == 'new_entry': current['entry_structure_comparison'] = {}
    elif mutation == 'unknown_key': current['new_unreviewed_contract'] = None
    elif mutation == 'future_prompt': current['prompt_version'] += '-future-v99'
    elif mutation == 'reordered_prompt':
        current['prompt_version'] = current['prompt_version'].replace(
            '-step2-economic-reason-v2', '-economic-reason-v2-step2')
    elif mutation == 'future_schema': current['schema_version'] += '-future-v99'
    elif mutation == 'quality_future': current['source_quality_context']['contract'] = 'source-quality-presentation-v99'
    elif mutation == 'quality_extra': current['source_quality_context']['new_contract'] = 'v1'
    elif mutation == 'fy1_future': current['fy1_filing_chronology_version'] = 'FY1_FILING_CHRONOLOGY_V99'
    elif mutation == 'step2_bool': current['step2_quality_version'] = True
    elif mutation == 'unknown_request_key': request['future_contract'] = 1
    elif mutation == 'native_comparison_future':
        current['native_technical_context'] = {'comparison_version': 99}
    elif mutation.startswith('holder_'):
        holder = dict(contract='tm-exact-holder-adjudication-v1', stock_reference={})
        key = {'holder_comparison': 'holder_comparison_version', 'holder_bar': 'stock_bar_context_version',
               'holder_unknown': 'future_contract'}
        if mutation == 'holder_embedded_bar': holder['stock_reference']['bar_context'] = {}
        else: holder[key[mutation]] = 'v1'
        current['personal_holder_context'] = holder
        current['prompt_version'] = current['prompt_version'].replace('-source-quality-v4', '-personal-holder-v1-source-quality-v4')
        current['schema_version'] += '-personal-holder-v1'
    elif mutation == 'entry_extra':
        current['entry_execution_context'] = {'contract': 'selected-entry-execution-context-v1', 'future_version': 1}
    else:
        review = dict(version='ECONOMIC_REVIEW_CONTEXT_V1', scenario_guidance_version='CONDITIONAL_SCENARIO_ASSUMPTIONS_V1')
        if mutation == 'future_method_review': review['scenario_guidance_version'] = 'FUTURE_V99'
        else: review['unknown_version'] = 1
        current['valuation_method_owner'] = dict(contract='production-economic-method-owner-v1',
                                                inputs={'economic_review_context': review})
        current['prompt_version'] = current['prompt_version'].replace('-source-quality-v4', '-economic-method-v1-source-quality-v4')
        current['schema_version'] += '-economic-method-v1'
    assert reviewed_archive_pins(request, current) == set()


def test_all_sixteen_components_reproduce_the_frozen_order():
    request, _ = old_request()
    current = deepcopy(owner.semantic_input(request))
    current['valuation_method_owner'] = dict(contract='production-economic-method-owner-v1', inputs={
        'economic_review_context': dict(version='ECONOMIC_REVIEW_CONTEXT_V1',
            scenario_guidance_version='CONDITIONAL_SCENARIO_ASSUMPTIONS_V1',
            post_selection_presentation_version='ECONOMIC_ENTRY_PRESENTATION_V2')})
    current['entry_execution_context'] = {'contract': 'selected-entry-execution-context-v1'}
    current['personal_holder_context'] = dict(contract='tm-exact-holder-adjudication-v1', stock_reference={},
        quantitative_context={'contract': 'tm-private-holder-quantitative-v1'})
    current['prompt_version'] = current['prompt_version'].replace('-business-method-link-v1',
        '-entry-execution-v1-business-method-link-v1').replace('-source-quality-v4',
        '-economic-method-v1-personal-holder-v1-source-quality-v4')
    current['schema_version'] = current['schema_version'].replace('-economic-reason',
        '-entry-execution-v1-economic-reason', 1)
    # Entry follows the complete-prose prefix; it never splits that prefix.
    current['schema_version'] = current['schema_version'].replace(
        '-step2-entry-execution-v1-economic-reason-v2-complete-method-reason-v1',
        '-step2-economic-reason-v2-complete-method-reason-v1-entry-execution-v1')
    current['schema_version'] += '-economic-method-v1-personal-holder-v1'
    expected = [REVIEWED_MODULE_SHA256[key] for key in (
        'new_buyer_request_owner', 'new_buyer_v2_contract', 'new_buyer_base_contract',
        'new_buyer_compact_output', 'model_input_projection', 'valuation_method_owner',
        'valuation_method_scenarios', 'valuation_history_windows', 'economic_review_context',
        'economic_entry_review', 'dart_batch2_context', 'source_quality_presentation',
        'exact_research_holder_review', 'exact_research_holder_quantitative',
        'research_holder_math', 'entry_execution_context')]
    assert reviewed_components(request, current) == expected
    assert reviewed_archive_pins(request, current) == {digest(expected)}


def test_dec10_archive_compatibility_reads_but_never_sends_a_saved_request(monkeypatch, tmp_path):
    import asyncio

    request, binding = old_request()
    original = execution.file_sha
    with monkeypatch.context() as patch:
        patch.setattr(execution, 'file_sha', lambda module: REVIEWED_MODULE_SHA256.get(
            module.__name__.rsplit('.', 1)[-1], original(module)))
        prior = execution.authorize_b2(request, **binding, execution_profile=SOL_HIGH_V2)
    before = deepcopy(request)
    execution.verify_authorization(request, prior, **binding, archived=True)
    with pytest.raises(ValueError, match='detached_authorization_drift'):
        execution.verify_authorization(request, prior, **binding)

    class NoTransport:
        calls = 0

        async def request(self, *args, **kwargs):
            self.calls += 1
            raise AssertionError('READBACK_MUST_NOT_DISPATCH')

    transport = NoTransport()
    with pytest.raises(ValueError, match='compatibility_readback_only'):
        asyncio.run(execution._execute_b2(request, prior, current_binding=binding,
            transport=transport, directory=tmp_path / 'never-created', deferred_retry=False,
            bounded_saved=True, isolate_output=False))
    assert transport.calls == 0
    assert not (tmp_path / 'never-created').exists()
    assert request == before
