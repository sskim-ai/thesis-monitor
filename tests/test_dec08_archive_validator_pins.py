"""Synthetic frozen Dec 8 authorizations are readable without live dispatch rights."""
import asyncio
from copy import deepcopy
import json

import pytest

from app.services import new_buyer_request_owner as owner, production_b2_execution as execution
from app.services.b2_dec08_archive_pins import REVIEWED_MODULE_SHA256, reviewed_archive_pins, reviewed_components
from app.services.unified_snapshot_contract import digest
from app.services.vnext_execution_profile import SOL_HIGH_V2
from tests.test_b2_compact_output import request_and_auth as compact_request, _wire
from tests.test_production_b2_execution import request_and_auth as ordinary_request, Transport
from tests.test_production_economic_methods import request_and_auth as method_request
from tests.test_c41_combined_retry import offline as offline


def frozen_file_sha(original):
    def frozen(module):
        name = module.__name__.rsplit('.', 1)[-1]
        return REVIEWED_MODULE_SHA256[name] if name in REVIEWED_MODULE_SHA256 else original(module)
    return frozen


def old_authorization(monkeypatch, request, binding):
    with monkeypatch.context() as patch:
        patch.setattr(execution, 'file_sha', frozen_file_sha(execution.file_sha))
        return execution.authorize_b2(request, **binding, execution_profile=SOL_HIGH_V2)


def build_case(tmp_path, monkeypatch, kind):
    if kind == 'ordinary':
        return ordinary_request()
    if kind == 'compact':
        return compact_request()
    if kind == 'private':
        from app.services.exact_research_holder_review import build_context
        from tests.test_exact_research_runtime import transport
        with monkeypatch.context() as patch:
            original = owner.build_request
            def with_holder(**kwargs):
                ticker = kwargs['v1_request']['subject']['ticker']
                frame = transport(ticker=ticker, with_holder=True)
                context = build_context(frame['holder_context'], frame['stock_reference'],
                    ticker=ticker, completed_session='2026-12-03',
                    analysis_as_of=frame['request_scope']['analysis_as_of'])
                return original(**kwargs, personal_holder_context=context)
            patch.setattr(owner, 'build_request', with_holder)
            return compact_request()
    with monkeypatch.context() as patch:
        # Build synthetic Dec 8 inputs explicitly. A current builder now opts
        # into later guidance, so its output is not an old archive fixture.
        from app.services import valuation_method_owner as methods
        from app.services import source_quality_presentation as quality
        from app.services import new_buyer_v2_contract as contract
        from scripts.m12cs_r1_provider_schema import scan_provider_structured_output_schema
        original_inputs = methods.build_inputs
        def old_inputs(**kwargs):
            value = original_inputs(**kwargs)
            value['economic_review_context'].pop('scenario_guidance_version', None)
            value.pop('receipt_sha256')
            value['receipt_sha256'] = digest(value)
            return value
        patch.setattr(methods, 'build_inputs', old_inputs)
        original = owner.build_request
        def old_request(**kwargs):
            request = original(**kwargs, step2_quality=kind == 'followup')
            if kind != 'followup':
                return request
            current = request['semantic_input']
            for key in ('prompt_version', 'schema_version'):
                current[key] = current[key].replace(contract.ECONOMIC_REASON_SUFFIX, '').replace(
                    contract.METHOD_REVIEW_PROSE_SUFFIX, '')
            current['prompt_version'] = current['prompt_version'].replace(
                '-source-quality-v4', '-source-quality-v3')
            current['source_quality_context'] = quality.project(current, contract=quality.CONTRACT_V3)
            schema = contract.output_schema(current)
            provider, projection, wire_receipt = owner._compact_provider(
                current, schema, wire_contract=request['contract'])
            request.update(semantic_input_sha256=digest(current), output_schema=schema,
                provider_request=provider, request_sha256=digest(provider), input_projection=projection,
                provider_wire_receipt=wire_receipt,
                provider_dialect_validation=scan_provider_structured_output_schema(provider['response_schema']))
            request.pop('receipt_sha256')
            return owner.sealed(request)
        patch.setattr(owner, 'build_request', old_request)
        return method_request(tmp_path, reviewed=True)


@pytest.mark.parametrize('kind', ('ordinary', 'compact', 'methods', 'followup', 'private'))
def test_exact_frozen_component_composition_allows_archived_read_only(tmp_path, monkeypatch, kind):
    request, _, binding = build_case(tmp_path, monkeypatch, kind)
    prior = old_authorization(monkeypatch, request, binding)
    current = execution.authorize_b2(request, **binding, execution_profile=SOL_HIGH_V2)
    assert prior.validator_sha256 != current.validator_sha256
    assert reviewed_archive_pins(request, owner.semantic_input(request)) == {prior.validator_sha256}
    execution.verify_authorization(request, prior, **binding, archived=True)
    with pytest.raises(ValueError, match='detached_authorization_drift'):
        execution.verify_authorization(request, prior, **binding, archived=False)
    execution.verify_authorization(request, current, **binding)
    if kind == 'private':
        assert 'quantitative_context' in owner.semantic_input(request)['personal_holder_context']
    if kind == 'followup':
        semantic = owner.semantic_input(request)
        assert semantic['source_quality_context']['contract'] == 'source-quality-presentation-v3'
        assert semantic['fy1_filing_chronology_version'] == 'FY1_FILING_CHRONOLOGY_V1'
        assert semantic['valuation_method_owner']['inputs']['economic_review_context'][
            'post_selection_presentation_version'] == 'ECONOMIC_ENTRY_PRESENTATION_V2'


@pytest.mark.parametrize('field', ('request_sha256', 'prompt_sha256', 'schema_sha256', 'policy_sha256',
    'authority_sha256', 'generation_id', 'source_generation_id', 'owner_sha256', 'core_sha256',
    'pass_a_sha256', 'pass_b_sha256', 'source_envelope_sha256', 'validator_sha256'))
def test_archive_compatibility_cannot_relax_any_other_original_pin(monkeypatch, field):
    request, _, binding = compact_request()
    prior = old_authorization(monkeypatch, request, binding)
    altered = prior.model_copy(update={field:digest(['unrelated', field])})
    with pytest.raises(ValueError):
        execution.verify_authorization(request, altered, **binding, archived=True)


@pytest.mark.parametrize('marker', ('future_prompt', 'future_schema', 'fy1_null', 'fy1_future',
    'quality_future', 'presentation_future', 'review_future', 'coverage_future', 'holder_quantitative_future'))
def test_unknown_future_markers_cannot_borrow_frozen_dec08_composition(tmp_path, monkeypatch, marker):
    request, _, _ = build_case(tmp_path, monkeypatch, 'followup')
    semantic = deepcopy(owner.semantic_input(request))
    if marker == 'future_prompt': semantic['prompt_version'] += '-future-v99'
    elif marker == 'future_schema': semantic['schema_version'] += '-future-v99'
    elif marker.startswith('fy1_'):
        semantic['fy1_filing_chronology_version'] = None if marker == 'fy1_null' else 'FY1_FILING_CHRONOLOGY_V99'
    elif marker == 'quality_future': semantic['source_quality_context']['contract'] = 'source-quality-presentation-v99'
    elif marker == 'presentation_future':
        semantic['valuation_method_owner']['inputs']['economic_review_context'][
            'post_selection_presentation_version'] = 'ECONOMIC_ENTRY_PRESENTATION_V99'
    elif marker == 'review_future':
        semantic['valuation_method_owner']['inputs']['economic_review_context']['version'] = 'ECONOMIC_REVIEW_CONTEXT_V99'
    elif marker == 'coverage_future':
        semantic['economic_context'] = {'observations':[{'observation':{'selection_version':'DART_COMPARATIVE_COVERAGE_V99'}}]}
    else:
        semantic['personal_holder_context'] = dict(contract='tm-exact-holder-adjudication-v1',
            quantitative_context={'contract':'tm-private-holder-quantitative-v99'})
    assert reviewed_archive_pins(request, semantic) == set()


def test_current_modules_cannot_register_their_own_hash_as_an_archive_release(monkeypatch):
    request, _, binding = compact_request()
    exact_prior = old_authorization(monkeypatch, request, binding)
    original = execution.file_sha
    with monkeypatch.context() as patch:
        patch.setattr(execution, 'file_sha', lambda module: digest('unreviewed-v2-bytes')
            if module.__name__.endswith('.new_buyer_v2_contract') else original(module))
        unreviewed = execution.authorize_b2(request, **binding, execution_profile=SOL_HIGH_V2)
    assert unreviewed.validator_sha256 not in execution._archive_validator_pins(request)
    assert exact_prior.validator_sha256 in execution._archive_validator_pins(request)
    with pytest.raises(ValueError, match='detached_authorization_drift'):
        execution.verify_authorization(request, unreviewed, **binding, archived=True)


def test_fresh_dispatch_rejects_dec08_pin_before_transport(tmp_path, monkeypatch):
    request, _, binding = compact_request()
    prior = old_authorization(monkeypatch, request, binding)
    transport = Transport([])
    with pytest.raises(ValueError, match='detached_authorization_drift'):
        asyncio.run(execution.execute_b2(request, prior, current_binding=binding,
            transport=transport, directory=tmp_path/'new-dispatch'))
    assert transport.calls == [] and not (tmp_path/'new-dispatch').exists()


def test_synthetic_frozen_archive_reopens_under_candidate_and_detects_raw_change(tmp_path, monkeypatch):
    request, _, binding = compact_request()
    raw = json.dumps(_wire(request['output_schema']['anyOf'][0])).encode()
    transport = Transport([raw])
    with monkeypatch.context() as patch:
        patch.setattr(execution, 'file_sha', frozen_file_sha(execution.file_sha))
        prior = execution.authorize_b2(request, **binding, execution_profile=SOL_HIGH_V2)
        accepted = asyncio.run(execution.execute_b2(request, prior, current_binding=binding,
            transport=transport, directory=tmp_path/'saved'))
    assert len(transport.calls) == 1  # In-memory Transport, not a provider call.
    assert execution.verify_accepted_artifact(tmp_path/'saved', accepted, prior.model_dump(mode='json'), archived=True) == request
    with pytest.raises(ValueError, match='authorization_drift'):
        execution.verify_accepted_artifact(tmp_path/'saved', accepted, prior.model_dump(mode='json'), archived=False)
    (tmp_path/'saved/attempt-1/response.raw').write_bytes(raw+b' ')
    with pytest.raises(ValueError, match='artifact_drift'):
        execution.verify_accepted_artifact(tmp_path/'saved', accepted, prior.model_dump(mode='json'), archived=True)


def test_quantitative_context_uses_only_the_two_additionally_verified_component_bytes():
    request, _, _ = compact_request()
    semantic = deepcopy(owner.semantic_input(request))
    original_components = reviewed_components(request, semantic)
    semantic['personal_holder_context'] = dict(contract='tm-exact-holder-adjudication-v1',
        quantitative_context={'contract':'tm-private-holder-quantitative-v1'})
    assert reviewed_components(request, semantic) == original_components + [
        REVIEWED_MODULE_SHA256['exact_research_holder_review'],
        'eac9e3faaead4ae650e0b2480f88bced66684c03749661aa34909adcef40b577',
        'd3e9fbd3a93c1c983a09df95139bc25b6977c8d632fbffbee6e78a3ab4727fce']
