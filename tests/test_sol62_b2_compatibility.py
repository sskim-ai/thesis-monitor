"""New B2 identity compatibility, simulated worker bytes and immutable readback."""
import asyncio
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import socket
import sqlite3

import pytest

from app.services import production_model_transport as wire
from app.services import production_b2_execution as b2
from app.services.official_codex_shadow_transport_service import command_prefix
from app.services.unified_run_artifacts import durable_json, sha256_bytes
from app.services.unified_snapshot_contract import digest, encoded
from app.services.vnext_execution_profile import SOL_HIGH_V1, SOL_HIGH_V2, SOL_62_HIGH_V1
from tests.test_c22aq_runtime_parity import installed
from tests.test_model_retry_v2 import fake_pacing
from tests.test_sol62_transport_binding import new_binding
from tests.test_production_b2_execution import request_and_auth, body, Transport


@pytest.fixture(autouse=True)
def no_external_work(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('B2 compatibility tests forbid network, DB and actual model workers')
    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.setattr(sqlite3, 'connect', denied)
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', denied)


@pytest.mark.parametrize(('profile', 'cls'), [
    (SOL_HIGH_V1, b2.ProductionB2ExecutionAuthorizationV2),
    (SOL_HIGH_V2, b2.ProductionB2ExecutionAuthorizationV3),
    (SOL_62_HIGH_V1, b2.ProductionB2ExecutionAuthorizationV4),
])
def test_exact_authorization_roundtrip_preserves_each_profile(profile, cls):
    request, _, current = request_and_auth()
    auth = b2.authorize_b2(request, **current, execution_profile=profile)
    before = auth.model_dump_json()
    assert type(auth) is cls and b2._authorization_profile(auth) == profile
    b2.verify_authorization(request, auth, **current)
    b2.verify_authorization(request, auth, **current, archived=True)
    assert b2.parse_authorization(auth.model_dump(mode='json'), execution_profile=profile) == auth
    assert auth.model_dump_json() == before and auth.transport_form_retries == 0
    for wrong in (p for p in (SOL_HIGH_V1, SOL_HIGH_V2, SOL_62_HIGH_V1) if p != profile):
        with pytest.raises(ValueError):
            b2.parse_authorization(auth.model_dump(mode='json'), execution_profile=wrong)
    with pytest.raises(ValueError):
        b2.parse_authorization(auth.model_dump(mode='json'), execution_profile='unregistered-model')


class Sol62Worker:
    """Fictional process result; real frame/proof/journal verification surrounds it."""
    returncode = 0
    pid = 987654321

    def __init__(self, outcome, frames):
        self.outcome, self.frames = outcome, frames

    async def communicate(self, raw):
        frame = json.loads(raw)
        bound = wire.request_from_frame(frame)
        assert wire.request_profile(bound) == SOL_62_HIGH_V1
        self.frames.append(frame)
        folder = Path(frame['directory'])
        if self.outcome == 'timeout':
            (folder/'events.jsonl').write_bytes(b'{"type":"thread.started"}\n{"type":"turn.started"}\n')
            durable_json(folder/'market-cli-dispatch.json', dict(timeout_seconds=300, sandbox='read-only',
                model=SOL_62_HIGH_V1.model, effort='high', dispatched_at='2026-12-10T16:00:00+00:00'), exclusive=True)
            durable_json(folder/'market-cli-exit.json', dict(timed_out=True, process_started=True,
                cli_returncode=-9, event_scan_truncated=False, completed_turns=0,
                first_event='thread.started', last_event='turn.started', elapsed_seconds=300,
                ended_at='2026-12-10T16:05:00+00:00'), exclusive=True)
            durable_json(folder/'transport-receipt.json', dict(status='FAIL', error_code='TRANSPORT_TIMEOUT',
                process_started=True, cli_returncode=-9), exclusive=True)
        else:
            output = folder/'raw-output.json'
            output.write_bytes(self.outcome)
            inputs = folder/'approved-input'
            verified = dict(execution_policy=frame['execution_policy'], request_id=frame['request_id'],
                command=[str(bound.binding.executable), *command_prefix(SOL_62_HIGH_V1), '--output-schema',
                         str(inputs/'provider-wire-schema.json'), '-o', str(output), '-'],
                qualification_sha256=bound.binding.qualification_sha256,
                prompt_sha256=bound.prompt_sha256, schema_sha256=bound.schema_sha256,
                model_plan_scope=bound.model_plan_scope, transport_attempts=1,
                raw_sha256=sha256_bytes(output.read_bytes()), raw_bytes=output.stat().st_size,
                cli_returncode=0, input_boundary={'state': 'DECLARED_INPUT_WITH_DOCUMENTED_RUNTIME_LIMITS'})
            durable_json(folder/'market-cli-exit.json', dict(process_started=True, cli_returncode=0,
                timed_out=False), exclusive=True)
            durable_json(folder/'transport-receipt.json', dict(status='PASS', transport=verified), exclusive=True)
        return b'', b''

    async def wait(self):
        return self.returncode


def saved_fixture(installed, tmp_path, monkeypatch, last='pass'):
    current_binding, _, _ = new_binding(installed, tmp_path)
    request, _, current = request_and_auth()
    auth = b2.authorize_b2(request, **current, execution_profile=SOL_62_HIGH_V1)
    model = wire.saved_b2_transport(binding=json.loads(json.dumps(asdict(current_binding), default=str)),
        runtime_root=tmp_path/'runtime', market='us', opening_session='2026-12-11',
        invocation_run_id='saved-sol62', base_terminal_sha256=digest('fictional-preserved-terminal'),
        candidates=[(request, auth, current)], collection_end=datetime.now(timezone.utc)+timedelta(seconds=1200))
    _, sleeps = fake_pacing(monkeypatch)
    model.collection_deadline = 2200.
    frames = []
    outcomes = iter(('timeout', 'timeout', body(request) if last == 'pass' else 'timeout'))

    async def worker(*args, **kwargs):
        return Sol62Worker(next(outcomes), frames)

    model.worker_factory = worker
    return model, request, auth, current, frames, sleeps


@pytest.mark.parametrize('last', ['pass', 'timeout'])
def test_saved_v4_confirmed_timeout_three_attempts_and_exact_recovery(installed, tmp_path, monkeypatch, last):
    model, request, auth, current, frames, sleeps = saved_fixture(installed, tmp_path, monkeypatch, last)
    directory = tmp_path/'output'
    task = b2.execute_b2(request, auth, current_binding=current, transport=model, directory=directory)
    if last == 'pass':
        result = asyncio.run(task)
        assert [row['ordinal'] for row in result['attempts']] == [1, 2, 3]
        original = {str(p): p.read_bytes() for p in directory.rglob('*') if p.is_file()}
        assert b2.verify_accepted_artifact(directory, result, auth.model_dump(mode='json'), archived=True) == request
        assert original == {str(p): p.read_bytes() for p in directory.rglob('*') if p.is_file()}
        # Exercise the pre-existing readback repair only on this fictional test's
        # own completed third attempt; there is no reuse of operating authority.
        (directory/'accepted.json').unlink()
        assert b2.recover_saved_b2(request, auth, current_binding=current, directory=directory) == result
        (directory/'accepted.json').unlink()
        (directory/'attempt-3/receipt.json').unlink()
        (directory/'attempt-3/response.raw').unlink()
        assert b2.recover_saved_b2(request, auth, current_binding=current, directory=directory,
            runtime_root=model.runtime_root, invocation_run_id='saved-sol62') == result
    else:
        with pytest.raises(b2.ModelTransportError, match='TRANSPORT_TIMEOUT'):
            asyncio.run(task)
        assert not (directory/'accepted.json').exists()
    assert len(frames) == model.total == 3 and sleeps == [15., 15.]
    assert all(f['execution_policy']['profile'] == SOL_62_HIGH_V1.contract for f in frames)
    proofs = list(model.call_budget.journal.root.glob('*.timeout.json'))
    assert len(proofs) == (2 if last == 'pass' else 3)
    assert all(json.loads(p.read_bytes())['model'] == 'gpt-6.2-sol' for p in proofs)
    with pytest.raises(ValueError, match='budget_exhausted'):
        model.call_budget.journal.reserve(auth.ticker, 'fourth-attempt')


def test_saved_worker_rejects_old_timeout_proof_inside_new_profile_plan(installed, tmp_path, monkeypatch):
    model, request, auth, current, frames, _ = saved_fixture(installed, tmp_path, monkeypatch)
    asyncio.run(b2.execute_b2(request, auth, current_binding=current, transport=model, directory=tmp_path/'output'))
    root = model.call_budget.journal.root
    next(root.glob('*.outcome.json')).unlink()  # Only this completed fictional fixture's marker.
    assert wire.request_profile(wire.request_from_frame(frames[-1])) == SOL_62_HIGH_V1
    path = next(root.glob('*.attempt-1.timeout.json'))
    value = json.loads(path.read_bytes())
    for key in ('execution_profile', 'model', 'effort'):
        value.pop(key)
    path.write_bytes(encoded(value)+b'\n')
    with pytest.raises(ValueError, match='timeout_execution_profile_mismatch'):
        wire.request_from_frame(frames[-1])


def test_new_v4_real_renderer_preserves_no_send_and_typed_readback(monkeypatch, tmp_path):
    from tests.test_integrated_runtime import accepted_decision_fixture, fictional_render_source
    from app.services.production_message_renderer import prepare_stock_message
    from app.services.detailed_stock_message_v2 import (
        DetailedStockMessagePlanV2, build_detailed_plan_v2, render_detailed_v2,
    )
    session, ticker, _, _, _ = accepted_decision_fixture(monkeypatch)
    packet = fictional_render_source(session, ticker)
    request = session.integrated_decisions[ticker]['b2_request']
    prepared = prepare_stock_message(session, ticker)
    base = prepared.base
    current = dict(generation_id=session.gen, source_generation_id=session.source_gen,
        source_envelope_sha256=digest('fictional-source'), owner_sha256=digest('fictional-owner'),
        core_sha256=digest(base.core), pass_a_sha256=digest(base.pass_a),
        pass_b_sha256=digest(base.accepted_calibration.decision))
    auth = b2.authorize_b2(request, **current, execution_profile=SOL_62_HIGH_V1)
    wire_output = session.integrated_decisions[ticker]['b2_accepted']['wire_output']
    result = asyncio.run(b2.execute_b2(request, auth, current_binding=current,
        transport=Transport([encoded(wire_output)]), directory=tmp_path/'new-b2'))
    plan = build_detailed_plan_v2(packet=packet, base=base, b2_request=request,
        b2_result=result, authorization=auth, entry_context=prepared.entry_context)
    reloaded = DetailedStockMessagePlanV2.model_validate_json(plan.model_dump_json())
    assert type(reloaded.authorization) is b2.ProductionB2ExecutionAuthorizationV4
    message = render_detailed_v2(packet, reloaded, entry_context=prepared.entry_context)
    assert message['NO_SEND'] is True and message['status'] == 'PASS'
    assert b2.verify_accepted_artifact(tmp_path/'new-b2', result, auth.model_dump(mode='json'), archived=True) == request


@pytest.mark.parametrize(('profile', 'attempts', 'allowed'), [
    (SOL_HIGH_V1, 2, True),
    (SOL_HIGH_V1, 3, False),
    (SOL_HIGH_V2, 3, True),
    (SOL_62_HIGH_V1, 3, True),
])
def test_saved_render_context_observes_exact_profile_attempt_policy(monkeypatch, tmp_path,
                                                                  profile, attempts, allowed):
    from datetime import date
    from types import SimpleNamespace
    from app.services import stock_render_context as saved
    from app.services.production_message_renderer import prepare_stock_message
    from tests.test_integrated_runtime import accepted_decision_fixture, fictional_render_source
    from tests.test_saved_stock_render_context import _stage

    session, ticker, _, _, _ = accepted_decision_fixture(monkeypatch)
    fictional_render_source(session, ticker)
    request = session.integrated_decisions[ticker]['b2_request']
    prepared = prepare_stock_message(session, ticker)
    plan = prepared.base
    current = dict(generation_id=plan.execution_generation_id, source_generation_id=plan.source_generation_id,
        source_envelope_sha256=digest('fictional-source'), owner_sha256=plan.source_stock_sha256,
        core_sha256=digest(plan.core), pass_a_sha256=digest(plan.pass_a),
        pass_b_sha256=digest(plan.accepted_calibration.decision))
    auth = b2.authorize_b2(request, **current, execution_profile=profile)
    snapshot = digest('fictional-retained-snapshot')
    original_b = _stage('B', auth.generation_id, snapshot, {'rows': []})
    scope = dict(request=request, authorization=auth, slot_id=digest('fictional-slot'),
        cutoff='2026-10-01T16:00:00+00:00', completed='2026-10-01', snapshot_sha256=snapshot,
        pass_b_stage_sha256=digest(original_b))
    directory = tmp_path/'b2'
    descriptor_pin = saved._store_prepared(directory, prepared, **scope)
    omission = dict(status='B2_UNISSUED_TIMEOUT', attempts=attempts,
        request_sha256=auth.request_sha256, slot_id=scope['slot_id'])
    index_pin = saved.finalize_render_index(directory, {ticker:descriptor_pin}, {ticker:omission},
        snapshot_sha256=snapshot, pass_b_stage_sha256=scope['pass_b_stage_sha256'])
    output = dict(unissued={ticker:omission}, rows={}, retained_context_index_sha256=index_pin)
    terminal = dict(child_binding={'run_id':auth.generation_id, 'cutoff':scope['cutoff']},
        retained_context_index_sha256=index_pin, stage_receipts=[])
    for response in (original_b, _stage('B2', auth.generation_id, snapshot, output)):
        saved._store(tmp_path/response['stage'].lower()/'response.json', encoded(response), 'result')
        terminal['stage_receipts'].append(dict(status='PASS', stage=response['stage'],
            logical_request_sha256=response['request_sha256'], response_sha256=digest(response)))
    for name, value in (('request', request), ('authorization', auth.model_dump(mode='json')),
                        ('unissued', omission)):
        saved._store(directory/ticker/(name+'.json'), encoded(value), 'result')
    for ordinal in range(1, attempts+1):
        receipt = dict(ordinal=ordinal, generation_id=auth.generation_id, classification='TRANSPORT_FAILURE',
            authorization_sha256=digest(auth.model_dump(mode='json')), request_sha256=auth.request_sha256)
        saved._store(directory/ticker/f'attempt-{ordinal}'/'receipt.json', encoded(receipt), 'result')
    base = SimpleNamespace(is_current=True, status='PARTIAL', subjects=(ticker,), consumer_dir=tmp_path,
        omitted={ticker:omission}, snapshot_pin=snapshot, terminal=terminal, generation_id=auth.generation_id,
        source_generation_id=auth.source_generation_id, session=date.fromisoformat(scope['completed']),
        source_snapshot=lambda: pytest.fail('retained context must not open a legacy source'))
    before = {str(p):p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    arguments = dict(run_root=tmp_path, base=base, ticker=ticker, cache_root=tmp_path/'unused-cache',
        expected_descriptor_sha256=descriptor_pin)
    if allowed:
        result = saved.load_saved_render_context(**arguments)
        assert result.prepared == prepared and result.authorization == auth
        assert result.authorization.execution_profile == profile.contract
        # A valid request from another profile cannot reuse the retained descriptor.
        foreign = b2.authorize_b2(request, **current,
            execution_profile=SOL_HIGH_V1 if profile != SOL_HIGH_V1 else SOL_62_HIGH_V1)
        with pytest.raises(ValueError, match='render_context_original_scope'):
            saved.load_render_context(directory, ticker, descriptor_sha256=descriptor_pin,
                **dict(scope, authorization=foreign), archived=True)
    else:
        with pytest.raises(ValueError, match='BASE_REQUEST_CONTRACT_INCOMPATIBLE'):
            saved.load_saved_render_context(**arguments)
    assert before == {str(p):p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
