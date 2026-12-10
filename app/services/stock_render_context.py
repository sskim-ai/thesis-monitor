"""Archived context for completing one original, already authorized B2 request."""
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
import json

from pydantic import Field

from app.services import canonical_monitoring_domain as domain
from app.services.accepted_stock_plan import bind_accepted_stock
from app.services.cross_market_decision_engine_service import DecisionEvidencePacket
from app.services.detailed_stock_message_service import DetailedStockMessagePlan, detailed_render
from app.services.kr_forward_valuation_message import KrForwardMessagePlan, render as render_kr
from app.services.new_buyer_request_owner import semantic_input
from app.services.production_b2_execution import (
    ProductionB2ExecutionAuthorizationV2, parse_authorization, verify_authorization,
)
from app.services.production_message_renderer import (
    PreparedStockRender, finish_stock_message, prepare_accepted_stock, prepare_stock_message,
)
from app.services.production_monitoring_session import model_wire_context
from app.services.research_artifact_budget import plain_path
from app.services.unified_run_artifacts import durable_bytes, sha256_bytes
from app.services.unified_snapshot_contract import ContractModel, digest, encoded
from app.services.vnext_execution_profile import SOL_HIGH_V1, profile_from_contract
from app.services.analysis_execution_policy import runtime_policy_for_profile

SHA = r'^[0-9a-f]{64}$'


class SourceReference(ContractModel):
    path: str
    logical_sha256: str = Field(pattern=SHA)
    byte_sha256: str = Field(pattern=SHA)
    byte_length: int = Field(gt=0)


class StockRenderContextV1(ContractModel):
    contract: Literal['stock-render-context-v1'] = 'stock-render-context-v1'
    market: Literal['kr', 'us']
    ticker: str
    security_id: str
    generation: str
    source_generation: str
    cutoff: str
    completed: str
    snapshot_sha256: str = Field(pattern=SHA)
    pass_b_stage_sha256: str = Field(pattern=SHA)
    slot_id: str = Field(pattern=SHA)
    request_sha256: str = Field(pattern=SHA)
    request_file_digest: str = Field(pattern=SHA)
    authorization_sha256: str = Field(pattern=SHA)
    source: SourceReference
    plan: dict
    entry_context: dict
    market_guard: dict


@dataclass(frozen=True)
class SavedRenderContext:
    prepared: PreparedStockRender
    request: dict
    authorization: ProductionB2ExecutionAuthorizationV2
    current_binding: dict
    snapshot_sha256: str
    slot_id: str
    descriptor_sha256: str


def _read(path):
    return json.loads(plain_path(path).read_bytes())


def _store(path, raw, role):
    path = plain_path(path)
    if path.exists():
        if path.read_bytes() != raw:
            raise ValueError('render_context_immutable_conflict')
        return
    durable_bytes(path, raw, role=role, exclusive=True)


def _context_path(directory, ticker):
    if not isinstance(ticker, str) or not ticker or Path(ticker).name != ticker or ticker in {'.', '..'}:
        raise ValueError('render_context_ticker_path')
    return plain_path(directory / 'render-context' / (ticker + '.context.json'))


def _bound_inputs(prepared, auth, request, *, envelope_sha256, archived=False):
    base = prepared.base.base if isinstance(prepared.base, KrForwardMessagePlan) else prepared.base
    binding = dict(generation_id=base.execution_generation_id, source_generation_id=base.source_generation_id,
        owner_sha256=base.source_stock_sha256, source_envelope_sha256=envelope_sha256,
        core_sha256=digest(base.core), pass_a_sha256=digest(base.pass_a),
        pass_b_sha256=digest(base.accepted_calibration.decision))
    if (prepared.packet.ticker != auth.ticker or base.valuation.security_id != auth.security_id
            or digest(prepared.entry_context) != semantic_input(request)['authority_digests']['context']):
        raise ValueError('render_context_accepted_scope')
    verify_authorization(request, auth, **binding, archived=archived)
    return binding


def _store_prepared(directory, prepared, *, request, authorization, slot_id,
                    snapshot_sha256, pass_b_stage_sha256, cutoff, completed, archived=False):
    wrapped = isinstance(prepared.base, KrForwardMessagePlan)
    base = prepared.base.base if wrapped else prepared.base
    _bound_inputs(prepared, authorization, request, envelope_sha256=authorization.source_envelope_sha256,
                  archived=archived)
    original = encoded(base.source_stock)
    source_digest = base.source_stock_sha256
    if sha256_bytes(original) != source_digest:
        raise ValueError('render_context_source_logical_drift')
    source_bytes = original + b'\n'
    source_ref = SourceReference(path=f'sources/{source_digest}.json', logical_sha256=source_digest,
        byte_sha256=sha256_bytes(source_bytes), byte_length=len(source_bytes))
    path = _context_path(directory, base.ticker)
    descriptor = StockRenderContextV1(market=prepared.packet.market, ticker=base.ticker,
        security_id=authorization.security_id, generation=base.execution_generation_id,
        source_generation=base.source_generation_id, cutoff=cutoff, completed=completed,
        slot_id=slot_id, snapshot_sha256=snapshot_sha256, pass_b_stage_sha256=pass_b_stage_sha256,
        request_sha256=authorization.request_sha256, request_file_digest=digest(request),
        authorization_sha256=digest(authorization.model_dump(mode='json')), source=source_ref,
        plan=prepared.base.model_dump(mode='json', exclude={'base': {'source_stock'}} if wrapped else {'source_stock'}),
        entry_context=prepared.entry_context, market_guard=prepared.market_guard)
    value = descriptor.model_dump(mode='json')
    _store(path.parent/source_ref.path, source_bytes, 'source')
    _store(path, encoded(value)+b'\n', 'result')
    return digest(value)


def persist_render_context(directory, session, ticker, **scope):
    return _store_prepared(directory, prepare_stock_message(session, ticker), **scope)


def finalize_render_index(directory, saved, omitted, *, snapshot_sha256, pass_b_stage_sha256):
    index = dict(contract='retained-stock-render-index-v1', snapshot_sha256=snapshot_sha256,
        pass_b_stage_sha256=pass_b_stage_sha256, subjects={t: saved[t] for t, row in omitted.items()
            if t in saved and row['status'] == 'B2_UNISSUED_TIMEOUT'})
    _store(directory/'render-context'/'index.json', encoded(index)+b'\n', 'result')
    return digest(index)


def cleanup_render_contexts(directory, *, index_sha256):
    root = plain_path(directory/'render-context')
    index = _read(root/'index.json')
    if digest(index) != index_sha256 or index.get('contract') != 'retained-stock-render-index-v1':
        raise ValueError('render_context_index_drift')
    keep, discarded = set(), []
    for t, pin in index['subjects'].items():
        value = _read(_context_path(directory, t))
        if digest(value) != pin:
            raise ValueError('render_context_retained_drift')
        keep.add(StockRenderContextV1.model_validate(value).source.logical_sha256)
    for path in root.glob('*.context.json'):
        ctx = StockRenderContextV1.model_validate(_read(path))
        if path != _context_path(directory, ctx.ticker) or ctx.ticker in index['subjects']:
            continue
        discarded.append((path, ctx.source.logical_sha256))
    for path, source_pin in discarded:
        path.unlink()
        if source_pin not in keep:
            plain_path(root/'sources'/(source_pin+'.json')).unlink(missing_ok=True)


def load_render_context(directory, ticker, *, descriptor_sha256, request, authorization,
                        snapshot_sha256, pass_b_stage_sha256, slot_id, cutoff, completed, archived=False):
    path = _context_path(directory, ticker)
    value = _read(path)
    if digest(value) != descriptor_sha256:
        raise ValueError('render_context_descriptor_drift')
    ctx = StockRenderContextV1.model_validate(value)
    expected = (ticker, authorization.security_id, authorization.generation_id, authorization.source_generation_id,
                cutoff, completed, snapshot_sha256, pass_b_stage_sha256, slot_id, authorization.request_sha256,
                digest(request), digest(authorization.model_dump(mode='json')))
    if ((ctx.ticker, ctx.security_id, ctx.generation, ctx.source_generation, ctx.cutoff, ctx.completed,
            ctx.snapshot_sha256, ctx.pass_b_stage_sha256, ctx.slot_id, ctx.request_sha256,
            ctx.request_file_digest, ctx.authorization_sha256) != expected
            or ctx.source.logical_sha256 != authorization.owner_sha256
            or ctx.source.path != f'sources/{authorization.owner_sha256}.json'):
        raise ValueError('render_context_original_scope')
    raw = plain_path(path.parent/ctx.source.path).read_bytes()
    if len(raw) != ctx.source.byte_length or sha256_bytes(raw) != ctx.source.byte_sha256:
        raise ValueError('render_context_source_bytes')
    source = json.loads(raw)
    if digest(source) != ctx.source.logical_sha256:
        raise ValueError('render_context_source_logical_drift')
    packet = DecisionEvidencePacket.model_validate(source['evidence_packet'])
    if packet.market != ctx.market or packet.ticker != ticker:
        raise ValueError('render_context_packet_scope')
    if ctx.market == 'kr':
        plan = KrForwardMessagePlan.model_validate(dict(ctx.plan, base=dict(ctx.plan['base'], source_stock=source)))
        render_kr(packet, plan)
    else:
        plan = DetailedStockMessagePlan.model_validate(dict(ctx.plan, source_stock=source))
        detailed_render(packet, plan)
    prepared = PreparedStockRender(packet, plan, ctx.entry_context, ctx.market_guard)
    binding = _bound_inputs(prepared, authorization, request, envelope_sha256=authorization.source_envelope_sha256,
                           archived=archived)
    return SavedRenderContext(prepared, request, authorization, binding, snapshot_sha256, slot_id, descriptor_sha256)


def _stage_response(root, terminal, stage, snapshot_pin):
    receipt, = [r for r in terminal['stage_receipts'] if r['stage'] == stage]
    response = _read(root/stage.lower()/'response.json')
    generation = terminal['child_binding']['run_id']
    if (receipt['status'] != 'PASS' or digest(response) != receipt['response_sha256']
            or response['status'] != 'PASS' or response['stage'] != stage or response['errors']
            or response['run_id'] != generation or response['generation_id'] != generation
            or response['snapshot_sha256'] != snapshot_pin
            or response['request_sha256'] != receipt['logical_request_sha256']):
        raise ValueError('render_context_stage_binding')
    return response


def read_legacy_accepted_subject(sealed, *, stage, batch, ticker):
    """Read the original acceptance layout, including subject partitions.

    The stage's bound partition receipt chooses the path. This never reruns a
    validator, creates an acceptance, or relaxes the caller's authorization pin.
    """
    if (stage not in ('CORE', 'A', 'B') or not isinstance(ticker, str) or not ticker
            or Path(ticker).name != ticker or ticker in {'.', '..'} or ticker not in batch['subjects']):
        raise ValueError('render_context_legacy_subject_scope')
    directory = plain_path(sealed / 'validated' / stage / str(int(batch['batch'])))
    if 'subject_validation_sha256' in batch:
        report = _read(directory / 'subject-validation.json')
        if (digest(report) != batch['subject_validation_sha256']
                or report.get('contract') != 'subject-output-validation-v1'
                or report.get('stage') != stage or report.get('batch') != int(batch['batch'])
                or report.get('request_sha256') != batch['payload_sha256']
                or report.get('requested_subjects') != batch['subjects']
                or ticker not in report.get('accepted_subjects', ())
                or ticker in report.get('rejected', {})):
            raise ValueError('render_context_legacy_subject_acceptance')
        original = _read(directory / 'subjects' / ticker / 'accepted.json')
    else:
        original = _read(directory / 'accepted.json')
    if stage == 'A':
        row, = [value for value in original if value['ticker'] == ticker]
    else:
        row = original[ticker]
    return row


def legacy_render_context(consumer_dir, *, snapshot, terminal, ticker, request, authorization, archived=False,
                          failed_validate_snapshot_sha256=None):
    """Rebuild the pure builder's inputs from the original cohort's accepted artifacts.

    A final language rejection has no published message from which to read the
    snapshot pin. That narrowly scoped recovery must prove its original failed
    terminal and accepted B2 stage instead; it grants no new invocation rights.
    """
    binding = terminal['child_binding']
    if failed_validate_snapshot_sha256 is None:
        snapshot_pin = terminal['messages'][0]['snapshot_sha256']
    else:
        if (archived is not True or terminal.get('status') != 'FAILED_NO_SEND'
                or (terminal.get('first_failure') or {}).get('stage') != 'VALIDATE'
                or terminal.get('normal_messages_sent') is not False
                or terminal.get('failure_notifications_sent') is not False
                or terminal.get('messages') or any(row.get('stage') in {'VALIDATE', 'RENDER'}
                    and row.get('status') == 'PASS' for row in terminal.get('stage_receipts', ()))):
            raise ValueError('render_context_failed_validate_scope')
        snapshot_pin = failed_validate_snapshot_sha256
        _stage_response(consumer_dir, terminal, 'B2', snapshot_pin)
    if snapshot['child_binding'] != binding or digest(snapshot) != snapshot_pin:
        raise ValueError('render_context_legacy_snapshot')
    market = binding['market']
    collection = snapshot['collection']
    source = collection['monitoring_input']
    stock = source['stocks'][ticker]
    packet = DecisionEvidencePacket.model_validate(stock['evidence_packet'])
    d = source['prepared'][ticker]
    if (digest(collection['production_envelope']) != authorization.source_envelope_sha256
            or digest(stock) != authorization.owner_sha256 or stock['ticker'] != ticker
            or d['mode'] != 'EVIDENCE_BASED' or d['view_receipt']['raw_source_sha256'] != authorization.owner_sha256):
        raise ValueError('render_context_legacy_ownership')
    accepted = {}
    sealed = consumer_dir/'b2'/'canonical'/'sealed'
    for stage, pin in [('CORE', authorization.core_sha256), ('A', authorization.pass_a_sha256),
                       ('B', authorization.pass_b_sha256)]:
        response = _stage_response(consumer_dir, terminal, stage, snapshot_pin)
        batch, = [r for r in response['output']['rows'] if ticker in r['subjects']]
        batch_id = int(batch['batch'])
        row = read_legacy_accepted_subject(sealed, stage=stage, batch=batch, ticker=ticker)
        if digest(row) != pin:
            raise ValueError('render_context_legacy_accepted_drift')
        accepted[stage] = row
    core, a, b = accepted['CORE'], accepted['A'], accepted['B']
    request_folder = sealed/'requests'/'pass-b'/market/f'batch-{batch_id:02d}'
    saved = _read(request_folder/'request-receipt.json')
    if (digest(saved['payload']) != batch['payload_sha256'] or saved['subjects'] != batch['subjects']
            or saved.get('wire_projection_sha256') != batch.get('wire_projection_sha256')
            or saved['stage'] != 'pass-b' or saved['market'] != market
            or saved['execution_generation_id'] != binding['run_id']
            or saved['source_generation_id'] != binding['source_generation']):
        raise ValueError('render_context_legacy_pass_b_input')
    if 'wire_projection_sha256' in saved:
        from app.services.production_monitoring_session import verify_model_input_files

        schema = _read(request_folder/'internal-semantic-schema.json')
        if digest(schema) != saved['internal_schema_sha256']:
            raise ValueError('render_context_pass_b_semantic_schema_drift')
        bctx = verify_model_input_files(request_folder, saved, schema)[ticker]
    else:
        # Recover full context using the archived B wire transform.
        wire = saved['payload']['input'][ticker]
        bctx = dict(wire)
        ids = [r['ref_id'] for r in wire['decision_evidence']]
        refs = dict(wire['source_evidence_binding'])
        for key in ('emitted_ref_ids', 'ordered_retained_refs'):
            if refs.get(key) == {'same_ordered_values_as': 'decision_evidence[].ref_id'}:
                refs[key] = ids
        bctx['source_evidence_binding'] = refs
        if 'native_technical_context' in wire:
            bctx['native_technical_context'] = domain.pre.native_technical_context(d['view'], bctx)
        if model_wire_context('pass-b', {ticker: bctx})[ticker] != wire:
            raise ValueError('render_context_legacy_pass_b_projection_drift')
    if (bctx['r2_core_effects'] != core['effects']
            or bctx['r2_policy_capability']['source_binding_sha256'] !=
                bctx['source_evidence_binding']['source_use_binding_sha256']):
        raise ValueError('render_context_legacy_pass_b_input')
    valuation = bctx['r2_valuation']
    entries = domain.materialize_ranges(valuation, bctx['r2_eligible_range_catalog'], b['tactical_choice'])
    accepted_plan = bind_accepted_stock(ticker=ticker, packet=packet, generation=binding['run_id'],
        source_generation=binding['source_generation'], core=core, decision=b, entries=entries,
        policy=domain.c.policy, capability=bctx['r2_policy_capability'], ranges=valuation,
        detail=(a, bctx, stock))
    prepared = prepare_accepted_stock(packet=packet, accepted=accepted_plan, source=stock,
        core=core, pass_a=a, pass_b_context=bctx, forward=(source.get('forward_views') or {}).get(ticker),
        valuation_context=source['valuation_contexts'].get(ticker), market_context=source['markets'][market]['context'])
    _bound_inputs(prepared, authorization, request, envelope_sha256=digest(collection['production_envelope']),
                  archived=archived)
    return prepared


def load_saved_render_context(*, run_root, base, ticker, cache_root, expected_descriptor_sha256=None):
    try:
        if not base.is_current or base.status != 'PARTIAL' or ticker not in base.subjects:
            raise ValueError('render_context_ineligible_base')
        root = plain_path(base.consumer_dir)
        if not root.is_relative_to(plain_path(run_root)):
            raise ValueError('render_context_base_root')
        _context_path(root/'b2', ticker)
        terminal = base.terminal
        omission = base.omitted[ticker]
        snapshot_pin = base.snapshot_pin
        stage = _stage_response(root, terminal, 'B2', snapshot_pin)['output']
        directory = root/'b2'
        if (stage['unissued'][ticker] != omission or omission['status'] != 'B2_UNISSUED_TIMEOUT'
                or type(omission['attempts']) is not int or not 1 <= omission['attempts'] <= 3
                or ticker in stage['rows'] or _read(directory/ticker/'unissued.json') != omission
                or plain_path(directory/ticker/'accepted.json').exists()):
            raise ValueError('render_context_missing_original_timeout')
        request = _read(directory/ticker/'request.json')
        auth_value = _read(directory/ticker/'authorization.json')
        try:
            profile = profile_from_contract(auth_value.get('execution_profile', SOL_HIGH_V1.contract))
            auth = parse_authorization(auth_value, execution_profile=profile)
            if omission['attempts'] > runtime_policy_for_profile(profile).timeout_retry_limit + 1:
                raise ValueError('render_context_attempt_policy_drift')
        except (TypeError, ValueError) as exc:
            raise ValueError('BASE_REQUEST_CONTRACT_INCOMPATIBLE') from exc
        if (auth.ticker != ticker or auth.generation_id != base.generation_id
                or auth.source_generation_id != base.source_generation_id
                or auth.request_sha256 != omission['request_sha256']):
            raise ValueError('render_context_original_request_scope')
        for ordinal in range(1, omission['attempts']+1):
            receipt = _read(directory/ticker/f'attempt-{ordinal}'/'receipt.json')
            if (receipt['ordinal'] != ordinal or receipt['generation_id'] != auth.generation_id
                    or receipt['classification'] != 'TRANSPORT_FAILURE'
                    or receipt['authorization_sha256'] != digest(auth_value)
                    or receipt['request_sha256'] != auth.request_sha256):
                raise ValueError('render_context_original_attempt_drift')
        bpin = digest(_stage_response(root, terminal, 'B', snapshot_pin))
        scope = dict(request=request, authorization=auth, snapshot_sha256=snapshot_pin, pass_b_stage_sha256=bpin,
                     slot_id=omission['slot_id'], cutoff=terminal['child_binding']['cutoff'], completed=base.session.isoformat())
        # Check current policy/schema before expensive preparation or any invocation.
        original_binding = {k:getattr(auth,k) for k in ('generation_id', 'source_generation_id', 'source_envelope_sha256',
                            'owner_sha256', 'core_sha256', 'pass_a_sha256', 'pass_b_sha256')}
        try:
            verify_authorization(request, auth, **original_binding, archived=True)
        except (ValueError, TypeError, KeyError) as exc:
            raise ValueError('BASE_REQUEST_CONTRACT_INCOMPATIBLE') from exc
        index_pin = stage.get('retained_context_index_sha256')
        if (stage.get('retained_context_status') == 'UNAVAILABLE'
                or ticker in stage.get('render_context_unavailable', {})
                or terminal.get('retained_context_index_sha256') != index_pin):
            raise ValueError('render_context_unavailable')
        if index_pin is not None:
            index = _read(directory/'render-context'/'index.json')
            if (digest(index) != index_pin or index['snapshot_sha256'] != snapshot_pin or index['pass_b_stage_sha256'] != bpin
                    or index['contract'] != 'retained-stock-render-index-v1'):
                raise ValueError('render_context_index_drift')
            pin = index['subjects'][ticker]
            if expected_descriptor_sha256 is not None and expected_descriptor_sha256 != pin:
                raise ValueError('render_context_retained_drift')
        else:
            directory = plain_path(Path(cache_root)/'legacy'/snapshot_pin)
            if expected_descriptor_sha256 is None:
                prepared = legacy_render_context(root, snapshot=base.source_snapshot(),
                    terminal=terminal, ticker=ticker, request=request, authorization=auth, archived=True)
                pin = _store_prepared(directory, prepared, **scope, archived=True)
                receipt = dict(snapshot_sha256=snapshot_pin, terminal_sha256=digest(terminal),
                    stage_receipts_sha256=digest(terminal['stage_receipts']), request_sha256=digest(request),
                    authorization_sha256=digest(auth_value), descriptor_sha256=pin)
                _store(_context_path(directory,ticker).with_suffix('.receipt.json'), encoded(receipt)+b'\n', 'result')
                return SavedRenderContext(prepared, request, auth, original_binding, snapshot_pin, omission['slot_id'], pin)
            pin = expected_descriptor_sha256
        return load_render_context(directory, ticker, descriptor_sha256=pin, **scope, archived=True)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
        if str(exc) == 'BASE_REQUEST_CONTRACT_INCOMPATIBLE':
            raise
        raise ValueError('BASE_RENDER_INPUT_UNAVAILABLE') from exc


def finish_saved_render_context(context, accepted):
    from app.services.analysis_report_service import telegram_render_parts

    message = finish_stock_message(context.prepared, context.request, context.authorization,
                                  accepted, include_summary=True)
    message.update(snapshot_sha256=context.snapshot_sha256, NO_SEND=True, telegram_parts=telegram_render_parts(message['text']))
    return message
