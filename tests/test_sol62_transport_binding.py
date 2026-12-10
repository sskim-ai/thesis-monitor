"""Explicit new profile through real binding/worker/pacing contracts; no live calls."""
import asyncio
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import socket
from types import SimpleNamespace

import pytest

from app.services import codex_runtime_binding as binding
from app.services import official_codex_production_executor as executor
from app.services import production_model_transport as wire
from app.services import quality_comparison_run as qc
from app.services import research_no_send_run as research
from app.services.analysis_execution_policy import runtime_policy_for_profile
from app.services.official_codex_shadow_transport_service import command_prefix
from app.services.official_transport_input_preflight import preflight_official_input
from app.services.production_model_profile import ModelCallSlot, SolHighCallBudget, SolHighWirePolicy
from app.services.unified_run_artifacts import durable_json, sha256_bytes
from app.services.unified_snapshot_contract import digest
from app.services.vnext_execution_profile import SOL_HIGH_V1, SOL_HIGH_V2, SOL_62_HIGH_V1
from scripts.prepare_model_policy_v2 import prepare
from tests.test_c22aq_runtime_parity import installed
from tests.test_c22y_sol_high_contract import payload


@pytest.fixture(autouse=True)
def no_external_ports(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('offline profile tests cannot contact a provider or start a real model')
    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', denied)


def new_binding(installed, tmp_path):
    old, _, _ = installed
    path = tmp_path/'previous-binding.json'
    path.write_text(json.dumps(asdict(old), default=str))
    result = prepare(path, expected_sha256=sha256_bytes(path.read_bytes()), output=tmp_path/'new-profile',
                     execution_profile=SOL_62_HIGH_V1.contract)
    current = binding.binding_from_json(json.loads(Path(result['model_binding']['path']).read_bytes()))
    return current, result, path


def test_new_binding_uses_same_installation_and_auth_but_does_not_migrate_old_review(installed, tmp_path):
    old, _, _ = installed
    original = old.qualification_path.read_bytes()
    current, result, path = new_binding(installed, tmp_path)
    binding.validate_binding(current, str(current.executable), profile=SOL_62_HIGH_V1)
    binding.validate_binding(old, str(old.executable), profile=SOL_HIGH_V1)
    assert old.qualification_path.read_bytes() == original
    assert json.loads(path.read_bytes())['qualification_sha256'] == old.qualification_sha256
    assert current.executable_sha256 == old.executable_sha256 and current.auth_source == old.auth_source
    assert result['actual_generation_compatibility'] == 'UNOBSERVED'
    assert not result['installed'] and result['actual_model_calls'] == result['financial_calls'] == 0
    assert result['runtime_policy'] == runtime_policy_for_profile(SOL_62_HIGH_V1).to_dict()
    for wrong in (SOL_HIGH_V1, SOL_HIGH_V2):
        with pytest.raises(ValueError, match='PROFILE_OR_OPTIONS_DRIFT'):
            binding.validate_binding(current, str(current.executable), profile=wrong)


def test_worker_executor_uses_explicit_62_high_300_and_exact_wire_receipt(installed, tmp_path, monkeypatch):
    current, _, _ = new_binding(installed, tmp_path)
    calls = []

    def local_process(command, **kwargs):
        calls.append(command)
        assert command[command.index('-m')+1] == 'gpt-6.2-sol'
        assert 'model_reasoning_effort="high"' in command
        assert kwargs['timeout'] == 300
        assert '--ignore-user-config' in command and 'web_search="disabled"' in command
        Path(command[command.index('-o')+1]).write_bytes(b'{}')
        kwargs['stdout'].write(b'{"type":"thread.started"}\n{"type":"turn.completed"}\n')
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(executor.subprocess, 'run', local_process)
    # The real runtime helper makes only local credential-reference symlinks.
    class LocalWorker:
        pid = 987654321
        returncode = 0

        async def communicate(self, raw):
            self.frame = json.loads(raw)
            request = wire.request_from_frame(self.frame)
            assert wire.request_profile(request) == SOL_62_HIGH_V1
            root = Path(self.frame['directory'])
            inputs = root/'approved-input'
            preflight_official_input(prompt=inputs/'prompt.txt', schema=inputs/'provider-wire-schema.json',
                                     cwd=inputs, request=request)
            proof = executor.invoke_official_bound(codex_bin=str(request.binding.executable),
                prompt=inputs/'prompt.txt', schema=inputs/'provider-wire-schema.json', output=root/'raw-output.json',
                log=root/'events.jsonl', cwd=inputs, timeout=request.execution_policy.timeout_seconds,
                state_namespace=request.request_id, request=request, receipt_contract=self.frame['contract'])
            durable_json(root/'transport-receipt.json', dict(status='PASS', transport=proof), exclusive=True)
            return b'', b''

        async def wait(self):
            return self.returncode

    process = LocalWorker()
    async def spawn(*args, **kwargs):
        return process
    data = payload('MARKET')
    budget = SolHighCallBudget([ModelCallSlot('KR_MARKET', 'MARKET', digest(data), 'market')])
    model = wire.OfficialProductionModelTransport(binding=json.loads(json.dumps(asdict(current), default=str)),
        runtime_root=tmp_path/'wire', spacing_root=tmp_path/'shared', worker_factory=spawn,
        execution_profile=SOL_62_HIGH_V1, call_budget=budget)
    model.bind_cycle(market='kr', run_id='offline-new-profile')
    assert asyncio.run(model.request(data, model=SOL_62_HIGH_V1.model, effort='high', timeout=300,
                                    stage='MARKET', panel='KR_MARKET')) == b'{}'
    assert len(calls) == model.total == 1
    assert wire.request_from_frame(process.frame).execution_policy == SolHighWirePolicy.for_profile(SOL_62_HIGH_V1)
    assert (model.spacing_root/'model-call-spacing-v2.json').is_file()
    assert model._spacing_lock is None and model._worker_group_stop is False


@pytest.mark.parametrize('first,second', [(SOL_HIGH_V2, SOL_62_HIGH_V1), (SOL_62_HIGH_V1, SOL_HIGH_V2)])
def test_models_share_one_pacing_lane_and_cancel_releases_it(tmp_path, monkeypatch, first, second):
    clock, sleeps = [100.0], []
    monkeypatch.setattr(wire, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(research, 'current_stage_timer', lambda: None)
    async def sleep(delay):
        sleeps.append(delay)
        clock[0] += delay
    monkeypatch.setattr(wire.asyncio, 'sleep', sleep)
    def transport(profile, run):
        result = object.__new__(wire.OfficialProductionModelTransport)
        result.execution_profile, result.runtime_root, result.spacing_root = profile, tmp_path/run, tmp_path/'shared'
        result._spacing_lock = result.collection_deadline = None
        return result
    before, after = transport(first, 'old'), transport(second, 'new')
    asyncio.run(before._wait_spacing()); before._release_spacing(completed=True)
    clock[0] += 4
    asyncio.run(after._wait_spacing()); after._release_spacing(completed=True)
    assert sleeps == [11.0]
    assert sorted(p.name for p in (tmp_path/'shared').iterdir()) == [
        'model-call-spacing-v2.json', 'model-call-spacing-v2.lock']
    async def cancelled(delay):
        raise asyncio.CancelledError
    monkeypatch.setattr(wire.asyncio, 'sleep', cancelled)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(before._wait_spacing())
    assert before._spacing_lock is None


def test_isolated_override_is_explicit_bound_and_preserves_regular_configuration(installed, tmp_path):
    current, receipt, _ = new_binding(installed, tmp_path)
    config = SimpleNamespace(model_execution_policy='ALL_MODEL_STAGE_TWO_RETRY_V2')
    frozen = deepcopy(vars(config))
    choice = dict(analysis_topology='INTEGRATED_ANALYSIS_V1', execution_override=dict(
        execution_profile=SOL_62_HIGH_V1.contract, runtime_policy=runtime_policy_for_profile(SOL_62_HIGH_V1).to_dict(),
        model_binding=dict(**receipt['model_binding'], purpose='PROTOCOL_CONTROL')))
    profile, file = qc._execution_choice(choice, config)
    assert profile == SOL_62_HIGH_V1 and json.loads(file.read())['qualification_sha256'] == current.qualification_sha256
    assert vars(config) == frozen
    assert qc._execution_choice({}, config) == (SOL_HIGH_V2, None)
    for altered in (dict(choice, analysis_topology='CANONICAL_PRODUCTION'),
                    dict(choice, execution_override=dict(choice['execution_override'], execution_profile='unknown'))):
        with pytest.raises(ValueError):
            qc._execution_choice(altered, config)
    changed = deepcopy(choice)
    changed['execution_override']['runtime_policy']['business_batch_size'] = 3
    with pytest.raises(ValueError, match='policy_drift'):
        qc._execution_choice(changed, config)
    Path(file.path).write_bytes(file.read() + b' ')
    with pytest.raises(ValueError, match='hash_mismatch'):
        qc._execution_choice(choice, config)


def test_pre_dispatch_failure_keeps_prior_cleanup_witness_without_claiming_missing_workers():
    ledger = SimpleNamespace(state=lambda: dict(model_total=1, http_total=0, db_connection_attempts=0,
                                                pending=None, runtime=None, state='STOPPED_NO_SEND'))
    previous = dict(invocation='original-market', worker_dispatched=True, worker_group_reaped=True)
    model = SimpleNamespace(_worker_group_stop=False, observations={}, worker_observations={'original-market': previous})
    assert qc._cleanup_observation(ledger, SimpleNamespace(model=model))['worker_cleanup'] == 'CONFIRMED_REAPED'
    model.observations['new-panel'] = dict(worker_dispatched=None, worker_group_reaped=None)
    assert qc._cleanup_observation(ledger, SimpleNamespace(model=model))['worker_cleanup'] == 'UNCONFIRMED'
    model.observations.clear(); model.worker_observations.clear()
    assert qc._cleanup_observation(ledger, SimpleNamespace(model=model))['worker_cleanup'] == 'UNCONFIRMED'
