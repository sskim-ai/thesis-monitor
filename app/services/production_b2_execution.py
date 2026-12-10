"""Detached operational authorization around the unchanged canonical B2 v2 owner."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from typing import Literal, Protocol

from pydantic import Field

from app.services.model_timeout_retry import B2_FORMAT_OMISSION_BY_CLASSIFICATION
from app.services.unified_run_artifacts import durable_bytes, durable_json
from app.services.unified_runtime_v2 import CONTRACT as RUNTIME
from app.services.unified_snapshot_contract import ContractModel, digest
from app.services import new_buyer_base_contract as wire_contract
from app.services import new_buyer_compact_output as compact
from app.services import new_buyer_v2_contract as economic_contract
from app.services import new_buyer_v2_policy as economic_policy
from app.services import new_buyer_request_owner as canonical
from app.services.production_model_profile import sol_high
from app.services.vnext_execution_profile import SOL_HIGH_V1, SOL_HIGH_V2, SOL_62_HIGH_V1, profile_from_contract
from app.services.analysis_execution_policy import is_modern_sol_profile

SHA = r"^[a-f0-9]{64}$"
# Reviewed ac4fae74's unchanged V2 schema and validation behavior. Read only.
_LEGACY_VALIDATOR_SHA256 = '13ad4d005c57d7a21f2973d08b7b0abb1acd92e74ba07401c30650506ee040eb'
# Verified 9d3afb05 compact request-owner, V2, wire, compact-output and input
# projector files; the retained KR6/US14 authorizations carry this exact pin.
_LEGACY_COMPACT_VALIDATOR_SHA256 = 'e2b313bd2357cf1ed5952ca588939f3c1845614a4f0276cbd21a9a25463d5cab'
_EXTENDED_B2_CONTEXT_KEYS = frozenset({
    'personal_holder_context', 'valuation_method_catalog', 'valuation_method_owner', 'entry_execution_context',
})
# The delivered c713f25d regular baseline's module bytes, checked against the export
# manifest before editing. These pins permit archived reads only and only with
# the original wire/semantic versions. They grant no fresh dispatch authority.
_HANDOFF_VALIDATOR_PINS = {
    (False, False, False): '2cc9bf8d07bf71a7cfacc6b8e7d95ba8b8188005593a15408fc2a1a93093354c',
    (False, False, True): 'b170531de0c94e8740d49d3a086fc9a43969b19434f12eb883115dda5bcec32f',
    (False, True, False): 'ad0f07c4c049f9d8b6b380a04b318d9b3ac6cd6800cb91612410196fd45748cc',
    (False, True, True): 'e527403e37e031096080763dc1041ccb1eb5ebd0b3b874475ce0817a2f10dfc5',
    (True, False, False): 'e12eb421db705e3ba53bc8933cf16eb861e59a7ad42dd79841215c0a58201eea',
    (True, False, True): 'bd59b64447aa2f5636d307065225bd19067fd9b611b1a6a0bd1dd606dcf865e0',
    (True, True, False): '482d8c722d1a94233d070b3dd4f02b011deccd83dd90149342661d55cce97aa5',
    (True, True, True): 'b13e984a2e8ec7a7d2594faf6f41b56a5caaaf0d11e9031ef1eacab539fcb30e',
}


def _archive_validator_pins(request):
    current = canonical.semantic_input(request)
    from app.services.b2_dec10_archive_pins import reviewed_archive_pins as dec10_pins
    reviewed_dec10 = dec10_pins(request, current)
    if ('decision_comparison_version' in current or 'entry_structure_comparison' in current
            or any(key in current.get('personal_holder_context', {}) for key in (
                'stock_bar_context_version', 'holder_comparison_version'))):
        return set()
    review = current.get('valuation_method_owner', {}).get('inputs', {}).get('economic_review_context') or {}
    quality = current.get('source_quality_context') or {}
    if ('scenario_guidance_version' in review
            or any(economic_contract.METHOD_REVIEW_PROSE_SUFFIX in current.get(key, '')
                   for key in ('prompt_version', 'schema_version'))
            or quality.get('contract') == 'source-quality-presentation-v4'
            or '-source-quality-v4' in current.get('prompt_version', '')):
        # These generations postdate every frozen composition below. In
        # particular, a non-step2 research request may carry only the new
        # scenario marker; absence of a v4 display marker is not old authority.
        return reviewed_dec10
    from app.services.b2_reviewed_archive_pins import reviewed_archive_pins
    from app.services.b2_batch3_archive_pins import has_followup_marker, reviewed_archive_pins as batch3_pins
    from app.services.b2_dec08_archive_pins import reviewed_archive_pins as dec08_pins
    from app.services.b2_dec09_archive_pins import reviewed_archive_pins as dec09_pins

    reviewed_dec08 = dec08_pins(request, current) | dec09_pins(request, current)
    if has_followup_marker(current):
        return reviewed_dec08
    cumulative = batch3_pins(request, current) | reviewed_dec08

    review = current.get('valuation_method_owner', {}).get('inputs', {}).get('economic_review_context')
    if review is not None:
        return cumulative
    if 'source_quality_context' in current or '-source-quality-v1' in current.get('prompt_version', ''):
        return reviewed_archive_pins(request) | cumulative
    baseline = reviewed_archive_pins(request) | cumulative
    if economic_contract.QUALITY_CONTEXT_PROMPT_SUFFIX in current.get('prompt_version', ''):
        # Pre-Q01 quality requests have their own reviewed archive pins. New
        # source-quality requests have none and must match current ownership.
        return baseline
    compact_request = canonical.is_compact(request)
    if ((compact_request and request['contract'] != compact.LEGACY_CONTRACT)
            or 'entry_execution_context' in current
            or 'quantitative_context' in current.get('personal_holder_context', {})
            or 'method_review_audit' in current.get('valuation_method_catalog', {})):
        return baseline
    methods = 'valuation_method_owner' in current or 'valuation_method_catalog' in current
    holder = 'personal_holder_context' in current
    pins = {_HANDOFF_VALIDATOR_PINS[(compact_request, methods, holder)]}
    if not _EXTENDED_B2_CONTEXT_KEYS.intersection(current):
        pins.add(_LEGACY_COMPACT_VALIDATOR_SHA256 if compact_request else _LEGACY_VALIDATOR_SHA256)
    return pins | baseline


def file_sha(module):
    return hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()


class ProductionB2ExecutionAuthorizationV1(ContractModel):
    contract: Literal["production-b2-execution-authorization-v1"] = "production-b2-execution-authorization-v1"
    runtime_contract: Literal["unified-query-time-snapshot-v2"] = RUNTIME
    execution_purpose: Literal["PRODUCTION_MONITORING"] = "PRODUCTION_MONITORING"
    generation_id: str = Field(min_length=1)
    source_generation_id: str = Field(min_length=1)
    ticker: str = Field(min_length=1)
    security_id: str = Field(min_length=1)
    request_sha256: str = Field(pattern=SHA)
    prompt_sha256: str = Field(pattern=SHA)
    schema_sha256: str = Field(pattern=SHA)
    policy_sha256: str = Field(pattern=SHA)
    validator_sha256: str = Field(pattern=SHA)
    authority_sha256: str = Field(pattern=SHA)
    source_envelope_sha256: str = Field(pattern=SHA)
    owner_sha256: str = Field(pattern=SHA)
    core_sha256: str = Field(pattern=SHA)
    pass_a_sha256: str = Field(pattern=SHA)
    pass_b_sha256: str = Field(pattern=SHA)
    model: Literal["gpt-5.6-sol"] = "gpt-5.6-sol"
    effort: Literal["xhigh"] = "xhigh"
    timeout_seconds: Literal[600] = 600
    transport_form_retries: int = Field(default=2, ge=0, le=2)
    semantic_retries: Literal[0] = 0
    persistence_policy: Literal["IMMUTABLE_RUN_ARTIFACTS_ONLY"] = "IMMUTABLE_RUN_ARTIFACTS_ONLY"
    renderer_handoff: Literal["ACCEPTED_DETAILED_STOCK_V2"] = "ACCEPTED_DETAILED_STOCK_V2"
    delivery_handoff: Literal["SEPARATE_EXPLICIT_DELIVERY_AUTHORIZATION"] = "SEPARATE_EXPLICIT_DELIVERY_AUTHORIZATION"


class ProductionB2ExecutionAuthorizationV2(ProductionB2ExecutionAuthorizationV1):
    contract: Literal['production-b2-execution-authorization-v2-sol-high'] = 'production-b2-execution-authorization-v2-sol-high'
    execution_purpose: Literal['NO_SEND_RESEARCH'] = 'NO_SEND_RESEARCH'
    execution_profile: Literal['SOL_61_HIGH_EXECUTION_V1'] = SOL_HIGH_V1.contract
    model: Literal['gpt-6.1-sol'] = SOL_HIGH_V1.model
    effort: Literal['high'] = SOL_HIGH_V1.effort
    transport_form_retries: Literal[0] = 0


class ProductionB2ExecutionAuthorizationV3(ProductionB2ExecutionAuthorizationV2):
    """300-second wire request; retry authority stays in the enclosing frozen plan."""
    contract: Literal['production-b2-execution-authorization-v3-sol-high'] = 'production-b2-execution-authorization-v3-sol-high'
    execution_profile: Literal['SOL_61_HIGH_EXECUTION_V2'] = SOL_HIGH_V2.contract
    timeout_seconds: Literal[300] = 300


class ProductionB2ExecutionAuthorizationV4(ProductionB2ExecutionAuthorizationV3):
    """New requests only. Historical 6.1 authorizations keep their original contracts."""
    contract: Literal['production-b2-execution-authorization-v4-sol-high'] = 'production-b2-execution-authorization-v4-sol-high'
    execution_profile: Literal['SOL_62_HIGH_EXECUTION_V1'] = SOL_62_HIGH_V1.contract
    model: Literal['gpt-6.2-sol'] = SOL_62_HIGH_V1.model


_SOL_AUTHORIZATION_TYPES = {
    SOL_HIGH_V1.contract: ProductionB2ExecutionAuthorizationV2,
    SOL_HIGH_V2.contract: ProductionB2ExecutionAuthorizationV3,
    SOL_62_HIGH_V1.contract: ProductionB2ExecutionAuthorizationV4,
}


def _sol_authorization(value):
    return type(value) in tuple(_SOL_AUTHORIZATION_TYPES.values())


def _authorization_profile(value):
    return profile_from_contract(value.execution_profile) if _sol_authorization(value) else None


def parse_authorization(value, *, execution_profile=None):
    if execution_profile is None:
        return ProductionB2ExecutionAuthorizationV1.model_validate(value)
    profile = sol_high(execution_profile)
    cls = _SOL_AUTHORIZATION_TYPES[profile.contract]
    return cls.model_validate(value)



def _validator_components(request, current, *, prior_batch3a=False):
    if prior_batch3a:
        from app.services.b2_batch3_archive_pins import reviewed_components
        return reviewed_components(request, current, release='BATCH3A')
    validators = [file_sha(canonical), file_sha(economic_contract), file_sha(wire_contract)]
    if canonical.is_compact(request):
        from app.services import model_input_projection

        validators.extend((file_sha(compact), file_sha(model_input_projection)))
    if 'valuation_method_owner' in current or 'valuation_method_catalog' in current:
        from app.services import valuation_method_owner, valuation_method_scenarios, valuation_history_windows

        validators.extend((file_sha(valuation_method_owner),
                           file_sha(valuation_method_scenarios), file_sha(valuation_history_windows)))
        from app.services import economic_review_context
        if current.get('valuation_method_owner', {}).get('inputs', {}).get(
                'economic_review_context', {}).get('version') == economic_review_context.VERSION:
            validators.append(file_sha(economic_review_context))
        from app.services import economic_entry_review
        review_context = current.get('valuation_method_owner', {}).get('inputs', {}).get('economic_review_context') or {}
        if 'post_selection_presentation_version' in review_context:
            marker = economic_entry_review.presentation_version(current['valuation_method_owner']['inputs'])
            if marker not in economic_entry_review.SUPPORTED_OWNED_PRESENTATION_VERSIONS:
                raise ValueError('economic_entry_presentation_version_invalid')
            validators.append(file_sha(economic_entry_review))
    if 'fy1_filing_chronology_version' in current:
        from app.services import dart_batch2_context
        validators.append(file_sha(dart_batch2_context))
    if (current.get('source_quality_context') or {}).get('contract') in (
            'source-quality-presentation-v3', 'source-quality-presentation-v4'):
        from app.services import source_quality_presentation
        validators.append(file_sha(source_quality_presentation))
    if 'personal_holder_context' in current:
        from app.services import exact_research_holder_review

        validators.append(file_sha(exact_research_holder_review))
        if 'quantitative_context' in current['personal_holder_context']:
            from app.services import exact_research_holder_quantitative, research_holder_math

            validators.extend(file_sha(module) for module in (
                exact_research_holder_quantitative, research_holder_math))
    if 'entry_execution_context' in current:
        from app.services import entry_execution_context

        validators.append(file_sha(entry_execution_context))
    if 'decision_comparison_version' in current:
        from app.services import decision_comparison_guidance
        validators.append(file_sha(decision_comparison_guidance))
    if 'entry_structure_comparison' in current:
        from app.services import entry_structure_comparison
        validators.append(file_sha(entry_structure_comparison))
    if 'stock_bar_context_version' in current.get('personal_holder_context', {}):
        from app.services import stock_bar_context
        validators.append(file_sha(stock_bar_context))
    return validators

def authorize_b2(request, *, generation_id, source_envelope_sha256, owner_sha256,
                 core_sha256, pass_a_sha256, pass_b_sha256, retries=None, source_generation_id=None,
                 execution_profile=None):
    cls = ProductionB2ExecutionAuthorizationV1
    if execution_profile is not None:
        profile = sol_high(execution_profile)
        cls = _SOL_AUTHORIZATION_TYPES[profile.contract]
        if retries not in (None, 0):
            raise ValueError('sol_high_b2_retry_forbidden')
    retries = (2 if execution_profile is None else 0) if retries is None else retries
    payload = canonical.provider_payload(request, expected_request_sha256=request["request_sha256"])
    current = canonical.semantic_input(request)
    authority = current["authority_digests"]
    source_generation_id = source_generation_id or generation_id
    if (current["source_generation"] != source_generation_id
            or authority.get("core") != core_sha256
            or authority.get("pass_a") != pass_a_sha256
            or authority.get("accepted_b") != pass_b_sha256):
        raise ValueError("production_b2_current_authority_mismatch")
    validators = _validator_components(request, current)
    return cls(
        generation_id=generation_id, source_generation_id=source_generation_id,
        ticker=current["ticker"], security_id=current["security_id"],
        request_sha256=digest(payload), prompt_sha256=digest(payload["prompt"]),
        schema_sha256=digest(payload["response_schema"]), policy_sha256=file_sha(economic_policy),
        validator_sha256=digest(validators),
        authority_sha256=digest(authority), source_envelope_sha256=source_envelope_sha256,
        owner_sha256=owner_sha256, core_sha256=core_sha256, pass_a_sha256=pass_a_sha256,
        pass_b_sha256=pass_b_sha256, transport_form_retries=retries)


def verify_authorization(request, authorization, *, generation_id, source_envelope_sha256,
                         owner_sha256, core_sha256, pass_a_sha256, pass_b_sha256, source_generation_id=None,
                         archived=False):
    if type(archived) is not bool:
        raise ValueError('production_b2_archive_mode_invalid')
    if type(authorization) is not ProductionB2ExecutionAuthorizationV1 and not _sol_authorization(authorization):
        raise ValueError('production_b2_authorization_type')
    expected = authorize_b2(request, generation_id=generation_id,
        source_envelope_sha256=source_envelope_sha256, owner_sha256=owner_sha256,
        core_sha256=core_sha256, pass_a_sha256=pass_a_sha256, pass_b_sha256=pass_b_sha256,
        retries=authorization.transport_form_retries, source_generation_id=source_generation_id,
        execution_profile=_authorization_profile(authorization))
    if archived and authorization.validator_sha256 in _archive_validator_pins(request):
        # Only the reviewed code pin is compatible. The current provider/schema
        # reconstruction and every other authorization field must still match.
        expected = expected.model_copy(update={'validator_sha256': authorization.validator_sha256})
    if expected != authorization:
        raise ValueError("production_b2_detached_authorization_drift")


class ModelTransportError(Exception):
    """Only transport implementations may classify their API/connection failure."""


class SemanticReject(ValueError):
    """A schema-valid semantic object is final and must never be retried."""


class B2OutputReject(ValueError):
    """A durably saved regular B2 response requires local rejection proof."""

    def __init__(self, ordinal, classification):
        super().__init__('production_b2_semantic_reject_no_retry' if classification == 'SEMANTIC_REJECT'
                         else 'production_b2_output_reject_no_retry')
        self.ordinal = ordinal
        self.classification = classification


class B2SemanticReject(B2OutputReject, SemanticReject):
    """The canonical B2 validator rejected a durably saved response."""

    def __init__(self, ordinal):
        super().__init__(ordinal, 'SEMANTIC_REJECT')


class ModelTransport(Protocol):
    async def request(self, payload: dict, *, model: str, effort: str, timeout: int) -> bytes: ...


async def execute_b2(request, authorization, *, current_binding, transport: ModelTransport, directory: Path,
                     deferred_retry=False, isolate_output=False):
    from app.services.production_model_transport import OfficialProductionModelTransport
    saved = type(transport) is OfficialProductionModelTransport and transport.saved_plan is not None
    if isolate_output and (saved or not _sol_authorization(authorization)):
        raise ValueError('production_b2_regular_output_isolation_scope')
    if saved:
        plan = transport.saved_plan
        if (deferred_retry or not _sol_authorization(authorization)
                or authorization.execution_profile != plan.execution_profile
                or authorization.generation_id != plan.base_generation_id
                or authorization.source_generation_id != plan.source_generation_id
                or plan.slot(authorization.ticker)['authorization_sha256'] != digest(authorization.model_dump(mode='json'))):
            raise ValueError('saved_b2_authorization_drift')
    initial = transport.total if saved else None
    try:
        for saved_ordinal in range(1, (plan.maximum_attempts_per_target if saved else 1) + 1):
            try:
                result = await _execute_b2(request, authorization, current_binding=current_binding, transport=transport,
                    directory=directory, deferred_retry=deferred_retry or saved_ordinal > 1,
                    bounded_saved=saved, isolate_output=isolate_output)
                break
            except ModelTransportError as exc:
                if not saved or plan.maximum_attempts_per_target != 3 or getattr(exc, 'confirmed_timeout', None) is None:
                    raise
                pending = transport.call_budget.journal.confirm_timeout(authorization.ticker, exc.confirmed_timeout)
                if not pending:
                    raise
    except BaseException as exc:
        if saved and transport.total > initial:
            unknown = isinstance(exc, (TimeoutError, asyncio.CancelledError)) or str(exc) in {
                'RECONCILIATION_REQUIRED','WORKER_NONZERO','WORKER_FAILED'}
            transport.call_budget.journal.finish(authorization.ticker, 'OUTCOME_UNKNOWN' if unknown else 'FAILED')
        raise
    if saved:
        transport.call_budget.journal.finish(authorization.ticker, 'ACCEPTED', result_sha256=digest(result))
    return result


def _decode_b2_raw(raw, request):
    return compact.decode_wire(raw) if canonical.is_compact(request) else json.loads(raw)


def _read_wire_output(raw, schema, request):
    try:
        parsed = _decode_b2_raw(raw, request)
    except (UnicodeError, ValueError, RecursionError):
        return None, 'RESPONSE_FORM_FAILURE', ['JSON_DECODE_FAILURE']
    if wire_contract.validate_json_schema(parsed, schema):
        # Additional-property diagnostics can contain model-supplied text.
        return parsed, 'PROVIDER_SCHEMA_FAILURE', ['WIRE_SCHEMA_VALIDATION_FAILED']
    return parsed, None, None


async def _execute_b2(request, authorization, *, current_binding, transport, directory, deferred_retry, bounded_saved,
                      isolate_output):
    from app.services.production_model_transport import CoreRecoveryDeadlineBeforeDispatch
    verify_authorization(request, authorization, **current_binding, archived=bounded_saved)
    if bounded_saved:
        from app.services.b2_dec10_archive_pins import reviewed_archive_pins as dec10_pins
        semantic = canonical.semantic_input(request)
        if (authorization.validator_sha256 in dec10_pins(request, semantic)
                and authorization.validator_sha256 != digest(_validator_components(request, semantic))):
            # This newly added compatibility is for retained readback only,
            # including when an older saved-plan path requests archive mode.
            raise ValueError('production_b2_dec10_compatibility_readback_only')
    frozen = deepcopy(request)
    payload = canonical.provider_payload(frozen, expected_request_sha256=authorization.request_sha256)
    from app.services.research_artifact_budget import artifact_role
    if deferred_retry:
        if (not _sol_authorization(authorization)
                or json.loads((directory/'authorization.json').read_bytes())!=authorization.model_dump(mode='json')
                or json.loads((directory/'request.json').read_bytes())!=frozen
                or (directory/'accepted.json').exists()):
            raise ValueError('production_b2_deferred_original_request_drift')
        attempts = []
        maximum = 3 if is_modern_sol_profile(_authorization_profile(authorization)) else 2
        for number in range(1, maximum):
            attempt_path = directory / f'attempt-{number}'
            if not attempt_path.exists():
                break
            previous = json.loads((attempt_path/'receipt.json').read_bytes())
            if (previous.get('ordinal') != number or previous.get('classification') != 'TRANSPORT_FAILURE'
                    or previous.get('request_sha256') != authorization.request_sha256
                    or previous.get('authorization_sha256') != digest(authorization.model_dump(mode='json'))
                    or 'raw_sha256' in previous or (attempt_path/'response.raw').exists()):
                raise ValueError('production_b2_deferred_original_timeout_gap')
            attempts.append(previous)
        if not attempts or len(attempts) >= maximum:
            raise ValueError('production_b2_deferred_attempt_scope')
        ordinals = (len(attempts) + 1,)
    else:
        durable_json(directory / "authorization.json", authorization.model_dump(mode="json"), exclusive=True)
        with artifact_role('scratch'):
            durable_json(directory / "request.json", frozen, exclusive=True)
        attempts = []
        ordinals = range(1, authorization.transport_form_retries + 2)
    for ordinal in ordinals:
        verify_authorization(frozen, authorization, **current_binding, archived=bounded_saved)
        if request != frozen:
            raise ValueError("production_b2_request_mutation")
        row = {"ordinal": ordinal, "request_sha256": authorization.request_sha256,
               "authorization_sha256": digest(authorization.model_dump(mode="json")),
               "generation_id": authorization.generation_id, "classification": "INTENT"}
        attempt = directory / f"attempt-{ordinal}"
        durable_json(attempt / "intent.json", row, exclusive=True)
        wire = expanded = proof = None
        try:
            from app.services.research_no_send_run import current_stage_timer
            scope = dict(stage='B2', panel=authorization.ticker) if _sol_authorization(authorization) else {}
            if deferred_retry:
                scope['deferred_retry'] = True
            call = transport.request(deepcopy(payload), model=authorization.model,
                effort=authorization.effort, timeout=authorization.timeout_seconds, **scope)
            if bounded_saved or current_stage_timer() is not None:
                raw = await call
            else:
                raw = await asyncio.wait_for(call, authorization.timeout_seconds)
        except CoreRecoveryDeadlineBeforeDispatch as exc:
            row.update(classification='NOT_DISPATCHED', physical_call_consumed=False,
                reason=str(exc), error_type=type(exc).__name__)
            durable_json(attempt/'receipt.json', row, exclusive=True)
            raise
        except (ModelTransportError, TimeoutError) as exc:
            observations = getattr(transport, 'observations', {}).get(authorization.ticker)
            if observations:
                row['execution_observation'] = observations
            row.update(classification="TRANSPORT_FAILURE", error_type=type(exc).__name__)
            if _sol_authorization(authorization):
                attempts.append(row)
                durable_json(attempt / "receipt.json", row, exclusive=True)
                if isinstance(exc, TimeoutError):
                    raise ModelTransportError("RECONCILIATION_REQUIRED") from exc
                raise
        else:
            observations = getattr(transport, 'observations', {}).get(authorization.ticker)
            if observations:
                row['execution_observation'] = observations
            if not isinstance(raw, bytes):
                raise TypeError("production_transport_raw_bytes_required")
            # Raw bytes are durable before decoding or semantic validation.
            durable_bytes(attempt / "response.raw", raw, exclusive=True)
            row["raw_sha256"] = hashlib.sha256(raw).hexdigest()
            wire, classification, errors = _read_wire_output(raw, payload['response_schema'], frozen)
            if classification:
                row['classification'] = classification
                if isolate_output:
                    row['output_errors'] = errors
            else:
                verdict, expanded, proof = canonical.evaluate_wire_output(wire, frozen,
                    expected_request_sha256=authorization.request_sha256)
                row.update(classification="SEMANTIC_REJECT" if verdict["status"] != "PASS" else "ACCEPTED",
                           semantic_verdict=verdict)
                if proof is not None:
                    row['expansion_receipt_sha256'] = digest(proof)
        if request != frozen or digest(payload) != authorization.request_sha256:
            raise ValueError("production_b2_request_mutation")
        attempts.append(row)
        durable_json(attempt / "receipt.json", row, exclusive=True)
        if row["classification"] == "SEMANTIC_REJECT":
            if _sol_authorization(authorization) and not bounded_saved:
                raise B2SemanticReject(ordinal)
            raise SemanticReject("production_b2_semantic_reject_no_retry")
        if isolate_output and row['classification'] in B2_FORMAT_OMISSION_BY_CLASSIFICATION:
            raise B2OutputReject(ordinal, row['classification'])
        if row["classification"] == "ACCEPTED":
            result = _accepted_b2(authorization, expanded, attempts, wire=wire, proof=proof)
            durable_json(directory / "accepted.json", result, exclusive=True)
            return result
    raise ModelTransportError("production_b2_transport_form_budget_exhausted")


def verify_b2_semantic_rejection(directory, *, ordinal, expected_request=None,
                                 expected_authorization=None, expected_ticker=None, archived=True):
    """Keep the existing semantic proof format for preserved campaigns."""
    return verify_b2_output_rejection(directory, ordinal=ordinal, classification='SEMANTIC_REJECT',
        expected_request=expected_request, expected_authorization=expected_authorization, expected_ticker=expected_ticker,
        archived=archived)


def verify_b2_output_rejection(directory, *, ordinal, classification, expected_request=None,
                               expected_authorization=None, expected_ticker=None, archived=False):
    """Read and independently verify a rejected, reaped regular B2 attempt."""
    from app.services.research_artifact_budget import plain_path

    directory = plain_path(Path(directory))

    def read(name):
        return json.loads(plain_path(directory / name).read_bytes())

    if type(ordinal) is not int or ordinal not in (1, 2, 3):
        raise ValueError("production_b2_semantic_attempt_scope")
    semantic = classification == 'SEMANTIC_REJECT'
    if not semantic and classification not in B2_FORMAT_OMISSION_BY_CLASSIFICATION:
        raise ValueError('production_b2_output_rejection_classification')
    proof_type = 'semantic' if semantic else 'output'
    auth_value = read("authorization.json")
    profile = sol_high(profile_from_contract(auth_value.get('execution_profile', SOL_HIGH_V1.contract)))
    auth = parse_authorization(auth_value, execution_profile=profile)
    if ordinal > (3 if is_modern_sol_profile(profile) else 2):
        raise ValueError('production_b2_semantic_attempt_scope')
    request = read("request.json")
    if ((expected_request is not None and request != expected_request)
            or (expected_authorization is not None and auth != expected_authorization)
            or (expected_ticker is not None and auth.ticker != expected_ticker)
            or auth_value != auth.model_dump(mode="json")
            or plain_path(directory / "accepted.json").exists()
            or (plain_path(directory / f"attempt-{ordinal + 1}").exists())):
        raise ValueError(f'production_b2_{proof_type}_original_binding')
    authority = auth.model_dump(include={"generation_id", "source_generation_id", "source_envelope_sha256",
        "owner_sha256", "core_sha256", "pass_a_sha256", "pass_b_sha256"})
    verify_authorization(request, auth, **authority, archived=archived)
    payload = canonical.provider_payload(request, expected_request_sha256=auth.request_sha256)
    scope = dict(request_sha256=auth.request_sha256, authorization_sha256=digest(auth_value),
                 generation_id=auth.generation_id)

    def check_receipt(number, classification):
        prefix = f"attempt-{number}"
        receipt = read(f"{prefix}/receipt.json")
        binding = dict(scope, ordinal=number)
        if (read(f"{prefix}/intent.json") != dict(binding, classification="INTENT")
                or any(receipt.get(key) != value for key, value in binding.items())
                or receipt.get("classification") != classification):
            raise ValueError(f'production_b2_{proof_type}_receipt_binding')
        return receipt

    for previous_number in range(1, ordinal):
        first = check_receipt(previous_number, "TRANSPORT_FAILURE")
        if "raw_sha256" in first or plain_path(directory / f"attempt-{previous_number}/response.raw").exists():
            raise ValueError(f'production_b2_{proof_type}_previous_attempt_binding')
    receipt = check_receipt(ordinal, classification)
    path = plain_path(directory / f"attempt-{ordinal}/response.raw")
    if not 0 < path.stat().st_size <= 128 * 1024:
        raise ValueError(f'production_b2_{proof_type}_response_size')
    raw = path.read_bytes()
    response_sha256 = hashlib.sha256(raw).hexdigest()
    obs = receipt.get("execution_observation", {})
    from app.services.production_model_transport import render_prompt
    from app.services.unified_snapshot_contract import encoded

    prompt_sha256 = hashlib.sha256(render_prompt(payload, "B2")).hexdigest()
    schema_sha256 = hashlib.sha256(encoded(payload["response_schema"])).hexdigest()
    if (receipt.get("raw_sha256") != response_sha256
            or obs.get("raw_sha256") != response_sha256 or obs.get("raw_bytes") != len(raw)
            or obs.get("attempt") != ordinal or obs.get("request_sha256") != auth.request_sha256
            or obs.get("base_generation_id") != auth.generation_id
            or obs.get("stage") != "B2" or obs.get("panel") != auth.ticker or obs.get("subjects") != [auth.ticker]
            or obs.get("prompt_sha256") != prompt_sha256 or obs.get("schema_sha256") != schema_sha256
            or obs.get("worker_dispatched") is not True or obs.get("worker_reaped") is not True
            or obs.get("worker_group_reaped") is not True or obs.get("worker_returncode") != 0
            or obs.get("timeout_layer") is not None
            or (not semantic and (type(obs.get('worker_returncode')) is not int
                                  or type(obs.get('cli_returncode')) is not int
                                  or obs['cli_returncode'] != 0 or obs.get('cli_started') is not True))):
        raise ValueError(f'production_b2_{proof_type}_worker_response_binding')
    parsed, actual_classification, errors = _read_wire_output(raw, payload['response_schema'], request)
    if semantic:
        if actual_classification:
            raise ValueError("production_b2_semantic_response_not_wire_valid")
        verdict, _, proof = canonical.evaluate_wire_output(parsed, request, expected_request_sha256=auth.request_sha256)
        if (verdict.get("status") != "FAIL" or receipt.get("semantic_verdict") != verdict
                or receipt.get('expansion_receipt_sha256') != (digest(proof) if proof is not None else None)):
            raise ValueError("production_b2_semantic_verdict_binding")
        reason = dict(semantic_errors=verdict['errors'])
    else:
        if (actual_classification != classification or receipt.get('output_errors') != errors
                or 'semantic_verdict' in receipt):
            raise ValueError('production_b2_output_rejection_verdict_binding')
        reason = dict(classification=classification, output_errors=errors)
    return dict(attempts=ordinal, request_sha256=auth.request_sha256, authorization_sha256=scope["authorization_sha256"],
                response_sha256=response_sha256, failure_receipt_sha256=digest(receipt),
                attempt_id=obs["invocation"], prompt_sha256=prompt_sha256, schema_sha256=schema_sha256, **reason)


def _accepted_b2(authorization, expanded, attempts, *, wire=None, proof=None):
    result = {"contract": "production-b2-accepted-result-v1", "generation_id": authorization.generation_id,
                "ticker": authorization.ticker, "security_id": authorization.security_id,
                "request_sha256": authorization.request_sha256,
                "authorization_sha256": digest(authorization.model_dump(mode="json")),
                "output": expanded, "output_sha256": digest(expanded), "attempts": attempts,
                "semantic_retries": 0, "status": "PASS"}
    if proof is not None:
        result.update(contract='production-b2-accepted-result-v2', wire_output=wire, wire_output_sha256=digest(wire),
                      expansion_receipt=proof)
    return result


def verify_accepted_artifact(directory, result, expected_authorization, *, archived=False):
    """Read canonical stored request, original raw and versioned accepted proof."""
    from app.services.research_artifact_budget import plain_path

    directory = plain_path(Path(directory))
    request = json.loads(plain_path(directory/'request.json').read_bytes())
    auth_record = json.loads(plain_path(directory/'authorization.json').read_bytes())
    attempt = result['attempts'][-1]
    if type(attempt['ordinal']) is not int or attempt['ordinal'] < 1:
        raise ValueError('b2_cold_attempt_ordinal')
    attempt_dir = directory/f"attempt-{attempt['ordinal']}"
    raw_path = plain_path(attempt_dir/'response.raw')
    if canonical.is_compact(request) and not 0 < raw_path.stat().st_size <= 128*1024:
        raise ValueError('b2_cold_raw_length')
    raw = raw_path.read_bytes()
    expected_wire = result['wire_output'] if canonical.is_compact(request) else result['output']
    if (hashlib.sha256(raw).hexdigest() != attempt['raw_sha256'] or _decode_b2_raw(raw, request) != expected_wire
            or json.loads(plain_path(directory/'accepted.json').read_bytes()) != result
            or auth_record != expected_authorization):
        raise ValueError('research_timeout_cold_b2_artifact_drift')
    canonical.verify_accepted_output(result, request)
    if canonical.is_compact(request):
        profile = (sol_high(profile_from_contract(auth_record['execution_profile']))
                   if auth_record.get('execution_profile') is not None else None)
        auth = parse_authorization(auth_record, execution_profile=profile)
        scope = auth.model_dump(include={'generation_id', 'source_generation_id', 'source_envelope_sha256',
                                        'owner_sha256', 'core_sha256', 'pass_a_sha256', 'pass_b_sha256'})
        verify_authorization(request, auth, **scope, archived=archived)
        binding = dict(ordinal=attempt['ordinal'], generation_id=auth.generation_id, request_sha256=auth.request_sha256,
                       authorization_sha256=digest(auth_record))
        if (auth.model_dump(mode='json') != auth_record or result['authorization_sha256'] != binding['authorization_sha256']
                or json.loads(plain_path(attempt_dir/'intent.json').read_bytes()) != dict(binding, classification='INTENT')
                or json.loads(plain_path(attempt_dir/'receipt.json').read_bytes()) != attempt
                or attempt.get('classification') != 'ACCEPTED' or any(attempt.get(k) != v for k,v in binding.items())
                or attempt.get('expansion_receipt_sha256') != digest(result['expansion_receipt'])):
            raise ValueError('b2_cold_expansion_receipt_drift')
    return request


def recover_saved_b2(request, authorization, *, current_binding, directory, runtime_root=None, invocation_run_id=None):
    """Reconcile only a complete, request-bound wire response and accepted attempt receipt."""
    from app.services.research_artifact_budget import plain_path
    if not _sol_authorization(authorization):
        raise ValueError('saved_b2_recovery_profile')
    verify_authorization(request, authorization, **current_binding, archived=True)
    directory = plain_path(Path(directory))
    def read(name):
        return json.loads(plain_path(directory / name).read_bytes())
    auth = authorization.model_dump(mode='json')
    ordinal = 1
    previous_receipts = []
    if is_modern_sol_profile(_authorization_profile(authorization)):
        present = [n for n in range(1,4) if plain_path(directory / f'attempt-{n}/intent.json').is_file()]
        if not present or present != list(range(1,len(present)+1)):
            raise ValueError('saved_b2_recovery_attempt_gap')
        ordinal = present[-1]
        for number in present[:-1]:
            prior = read(f'attempt-{number}/receipt.json')
            expected = dict(ordinal=number, request_sha256=authorization.request_sha256,
                authorization_sha256=digest(auth), generation_id=authorization.generation_id)
            if (read(f'attempt-{number}/intent.json') != dict(expected, classification='INTENT')
                    or any(prior.get(k) != v for k,v in expected.items())
                    or prior.get('classification') != 'TRANSPORT_FAILURE'
                    or 'raw_sha256' in prior or plain_path(directory / f'attempt-{number}/response.raw').exists()):
                raise ValueError('saved_b2_recovery_prior_attempt_drift')
            previous_receipts.append(prior)
    intent = read(f'attempt-{ordinal}/intent.json')
    receipt_path = plain_path(directory / f'attempt-{ordinal}/receipt.json')
    raw_path = plain_path(directory / f'attempt-{ordinal}/response.raw')
    receipt = read(f'attempt-{ordinal}/receipt.json') if receipt_path.is_file() else None
    if receipt is None and runtime_root is not None and invocation_run_id is not None:
        from app.services.production_model_transport import saved_b2_completed_raw
        raw, observation = saved_b2_completed_raw(runtime_root, invocation_run_id, authorization)
        if raw_path.exists() and raw_path.read_bytes() != raw:
            raise ValueError('saved_b2_raw_file_drift')
    else:
        if receipt is None or not 0 < raw_path.stat().st_size <= 128 * 1024:
            raise ValueError('saved_b2_incomplete_or_unbound_result')
        raw = raw_path.read_bytes()
    scope = dict(ordinal=ordinal, request_sha256=authorization.request_sha256,
        authorization_sha256=digest(auth), generation_id=authorization.generation_id)
    if (read('authorization.json') != auth or read('request.json') != request
            or intent != dict(scope, classification='INTENT')
            or receipt is not None and (receipt.get('classification') != 'ACCEPTED'
                or any(receipt.get(k) != v for k, v in scope.items())
                or receipt.get('raw_sha256') != hashlib.sha256(raw).hexdigest())):
        raise ValueError('saved_b2_incomplete_or_unbound_result')
    parsed = _decode_b2_raw(raw, request)
    payload = canonical.provider_payload(request, expected_request_sha256=authorization.request_sha256)
    verdict, expanded, proof = canonical.evaluate_wire_output(parsed, request,
        expected_request_sha256=authorization.request_sha256)
    if (wire_contract.validate_json_schema(parsed, payload['response_schema']) or verdict['status'] != 'PASS'
            or receipt is not None and (receipt.get('semantic_verdict') != verdict
                or receipt.get('expansion_receipt_sha256') != (digest(proof) if proof is not None else None))):
        raise ValueError('saved_b2_unaccepted_raw')
    if receipt is None:
        receipt = dict(scope, classification='ACCEPTED', raw_sha256=hashlib.sha256(raw).hexdigest(),
            semantic_verdict=verdict, execution_observation=observation)
        if proof is not None:
            receipt['expansion_receipt_sha256'] = digest(proof)
        if not raw_path.exists():
            durable_bytes(raw_path, raw, exclusive=True)
        durable_json(receipt_path, receipt, exclusive=True)
    result = _accepted_b2(authorization, expanded, [*previous_receipts, receipt], wire=parsed, proof=proof)
    path = directory / 'accepted.json'
    if path.exists():
        if read('accepted.json') != result:
            raise ValueError('saved_b2_accepted_result_drift')
    else:
        durable_json(path, result, exclusive=True)
    return result
