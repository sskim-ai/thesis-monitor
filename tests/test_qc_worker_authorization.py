"""Run the real worker and input preflight over retained frames, with a fake CLI."""
from copy import deepcopy
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import socket
from types import SimpleNamespace

import pytest

from app.jobs import production_model_worker as worker
from app.services import official_codex_production_executor as executor
from app.services import production_model_transport as transport
from app.services.model_execution_plan import ModelExecutionPlan
from app.services.model_invocation_journal import ModelInvocationJournal, read_invocation_journal, running_slots, _apply
from app.services.official_transport_input_preflight import PREFLIGHT_REJECT_EXIT
from app.services.quality_comparison_failure import (WORKER_PRE_CLI_REJECTED,
    pre_cli_failure_proof, validate_local_model_failure)
from app.services.quality_comparison_resume import map_retained_bindings
from app.services.selected_run_lifecycle import SelectedRunLedger
from app.services.unified_snapshot_contract import encoded


def read(path):
    return json.loads(path.read_bytes())


@pytest.fixture
def local_cli(monkeypatch):
    calls = []

    class CLI:
        returncode = 0

        def __init__(self, args, *, stdout, **_):
            calls.append(args)
            assert args[args.index('-m')+1] == 'gpt-6.2-sol'
            assert 'model_reasoning_effort="high"' in args
            self.stdout = stdout
            self.output = Path(args[args.index('-o')+1])

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def communicate(self, body, *, timeout):
            assert body and timeout == 300
            self.output.write_bytes(b'{}')
            self.stdout.write(b'{"type":"thread.started"}\n{"type":"turn.completed"}\n')
            self.stdout.flush()

    def denied(*args, **kwargs):
        raise AssertionError('test must not use a network or an unobserved CLI')

    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.setattr(executor.subprocess, 'Popen', CLI)
    monkeypatch.setattr(executor.subprocess, 'run', denied)
    return calls


def call_worker(frame, monkeypatch):
    monkeypatch.setattr(worker.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(encoded(frame))))
    return worker.main()


def write_auth(frame, auth):
    raw = encoded(auth) + b'\n'
    (Path(frame['directory'])/'production-authorization.json').write_bytes(raw)
    frame['authorization_sha256'] = sha256(raw).hexdigest()


@pytest.fixture
def packet(tmp_path):
    manifest = os.getenv('TM_WORKER_FRAME_REVIEW')
    if not manifest:
        pytest.skip('TM_WORKER_FRAME_REVIEW not supplied')
    cases = read(Path(manifest))

    def materialize(mode, *, corrected=True):
        entry = cases[mode]
        runtime = Path(entry['runtime'])
        plan = ModelExecutionPlan.from_dict(read(Path(entry['plan']))['model_plan'])
        journal = runtime/'invocation-ledger'/plan.cohort.run_id/'events.jsonl'
        lines = journal.read_bytes().splitlines(keepends=True)
        i, item = next((i, row) for i, line in enumerate(lines)
                       if (row := json.loads(line))['event'] == 'CONSUME')
        attempt = item['value']['attempt']
        pin = attempt['attempt_id']
        original = runtime/pin
        raw = (original/'production-authorization.json').read_bytes()
        auth = json.loads(raw)
        assert auth['stage'] == ('INVESTMENT_DECISION' if mode == 'resume' else 'MARKET')
        scope = auth['slot_scope']
        if mode == 'resume':
            assert scope['subjects'] == ['CORZ']
            proof = read(Path(entry['terminal']))['quality_comparison']['resume']
            slots = map_retained_bindings(plan, proof['models'])
            assert len(slots) == 8
        else:
            slots = {}
        # Expected test identity from the trusted plan and retained approval, not the journal rows.
        identity = dict(contract='model-invocation-journal-v1', plan_sha256=plan.sha256,
            maximum=auth['maximum'], b2_retry_policy=auth['b2_retry_policy'])
        if mode != 'regular':
            identity['quality_comparison'] = True
        if slots:
            identity['retained_slots'] = slots
        native_budget = SimpleNamespace(journal=SimpleNamespace(identity=identity), retained_slots=slots)
        root = tmp_path.resolve()/(mode + ('-fixed' if corrected else '-original'))
        dest = root/pin
        (dest/'approved-input').mkdir(parents=True)
        for file in ('prompt.txt','provider-wire-schema.json'):
            (dest/'approved-input'/file).write_bytes((original/'approved-input'/file).read_bytes())
        copied = root/journal.relative_to(runtime)
        copied.parent.mkdir(parents=True)
        if mode == 'full':
            # The preserved full run predates QC identity. Make a fresh FULL journal
            # using the current producer and the preserved MARKET request.
            current = ModelInvocationJournal(copied, plan_sha256=plan.sha256, maximum=auth['maximum'],
                b2_retry_policy=auth['b2_retry_policy'], quality_comparison=True)
            for line in lines[:i+1]:
                event = json.loads(line)
                current.transact(event['event'], **event['value'])
        else:
            copied.write_bytes(b''.join(lines[:i+1]))
        frame = dict(directory=str(dest), execution_plan=plan.to_dict(),
            binding=read(Path(cases['binding'])),
            **{k:auth[k] for k in ('contract','request_id','prompt_sha256','schema_sha256','execution_policy','slot_scope')})
        if corrected:
            auth.update(transport._qc_journal_authorization(native_budget))
            write_auth(frame, auth)
        else:
            (dest/'production-authorization.json').write_bytes(raw)
            frame['authorization_sha256'] = sha256(raw).hexdigest()
        return SimpleNamespace(frame=frame, auth=auth, scope=scope, attempt=attempt, directory=dest,
                               journal=copied, identity=identity, entry=entry)

    return materialize


@pytest.mark.parametrize('mode', ['regular', 'full', 'resume'])
def test_real_worker_and_preflight_only_final_cli_synthetic(packet, mode, local_cli, monkeypatch):
    case = packet(mode)
    assert call_worker(case.frame, monkeypatch) is None
    assert len(local_cli) == 1
    assert read(case.directory/'market-cli-exit.json')['completed_turns'] == 1
    receipt = read(case.directory/'transport-receipt.json')
    assert receipt['status'] == 'PASS' and receipt['transport']['model_plan_scope'] == case.scope
    assert case.auth.get('quality_comparison') is (None if mode == 'regular' else True)
    assert len(case.auth.get('retained_slots', {})) == (8 if mode == 'resume' else 0)


def test_exact_historical_corz_wire_fails_before_cli(packet, local_cli, monkeypatch):
    case = packet('resume', corrected=False)
    with pytest.raises(ValueError, match='model_journal_identity_or_chain_drift'):
        transport.request_from_frame(case.frame)
    assert call_worker(case.frame, monkeypatch) == PREFLIGHT_REJECT_EXIT
    receipt = read(case.directory/'transport-receipt.json')
    assert receipt['boundary'] == 'WORKER_AUTHORIZATION'
    assert receipt['reason'] == 'model_journal_identity_or_chain_drift'
    assert not local_cli


@pytest.mark.parametrize('change,reason', [
    ('auth_bytes','production_worker_authorization_drift'),
    ('approval_missing','production_worker_qc_retained_plan_scope'),
    ('journal_identity','model_journal_identity_or_chain_drift'),
    ('input','PROMPT_DRIFT'),
])
def test_negative_worker_cases_remain_pre_cli(packet, local_cli, monkeypatch, change, reason):
    case = packet('resume')
    if change == 'auth_bytes':
        p = case.directory/'production-authorization.json'
        p.write_bytes(p.read_bytes()+b' ')
    elif change == 'approval_missing':
        del case.auth['retained_slots'][next(k for k,v in case.auth['retained_slots'].items()
                                            if v['stage']=='BUSINESS_CORE')]
        write_auth(case.frame, case.auth)
    elif change == 'journal_identity':
        # The changed approval still maps to the identical scope, but not the stored identity.
        next(iter(case.auth['retained_slots'].values()))['output_sha256'] = 'a'*64
        write_auth(case.frame, case.auth)
    else:
        (case.directory/'approved-input/prompt.txt').write_bytes(b'changed')
    assert call_worker(case.frame, monkeypatch) == PREFLIGHT_REJECT_EXIT
    receipt = read(case.directory/'transport-receipt.json')
    assert receipt['reason'] == reason and not local_cli
    assert receipt['boundary'] == ('INPUT_PREFLIGHT' if change == 'input' else 'WORKER_AUTHORIZATION')


def test_proved_rejection_closes_both_pending_ledgers_without_retry(packet, local_cli, monkeypatch):
    case = packet('resume')
    path = case.directory
    (path/'approved-input/prompt.txt').write_bytes(b'changed')
    assert call_worker(case.frame, monkeypatch) == PREFLIGHT_REJECT_EXIT
    empty = sha256(b'').hexdigest()
    (path/'parent-exit.json').write_bytes(encoded(dict(status='WORKER_EXITED', child_reaped=True,
        worker_group_reaped=True, execution_integrity='CONFIRMED', returncode=PREFLIGHT_REJECT_EXIT,
        raw_bytes=0, raw_sha256=empty)))
    observed = dict(invocation=case.attempt['attempt_id'], attempt=case.attempt['ordinal'],
        stage=case.scope['stage'], subjects=case.scope['subjects'], request_sha256=case.scope['payload_sha256'],
        **{k:case.attempt[k] for k in ('prompt_sha256','schema_sha256')},
        worker_dispatched=True, worker_reaped=True, worker_group_reaped=True, execution_integrity='CONFIRMED',
        worker_returncode=PREFLIGHT_REJECT_EXIT, cli_started=False,
        raw_bytes=0, raw_sha256=empty, remote_completion_and_billing='UNOBSERVED')
    (path/'worker-observation.json').write_bytes(encoded(observed))
    evidence = dict(scope=case.scope, attempt=case.attempt, observation=observed)
    assert not local_cli
    proof = pre_cli_failure_proof(path, **evidence)
    assert proof['classification'] == WORKER_PRE_CLI_REJECTED and proof['reason'] == 'PROMPT_DRIFT'
    assert not proof['automatic_retry'] and proof['remote_completion_and_billing'] == 'UNOBSERVED'
    validate_local_model_failure(proof, case.scope, case.attempt)
    with pytest.raises(ValueError, match='qc_pre_cli_failure_binding'):
        validate_local_model_failure(dict(proof, ordinal=2), case.scope, case.attempt)
    assert pre_cli_failure_proof(path, **dict(evidence, observation=dict(observed, worker_reaped=False))) is None
    (path/'market-cli-dispatch.json').touch()
    assert pre_cli_failure_proof(path, **evidence) is None

    state = read_invocation_journal(case.journal.read_bytes(), case.identity)
    _apply(state, 'STOP', dict(local_failure=proof), case.identity)
    assert state['stopped'] and state['physical_calls'] == 1 and len(state['inherited']) == 8
    assert not running_slots(state, case.identity['b2_retry_policy']) and not state['timeouts']
    rows = [json.loads(l) for l in Path(case.entry['campaign']).read_bytes().splitlines()]
    call = next(r['value'] for r in rows if r['event']=='INTENT' and r['value'].get('attempt')==case.attempt)
    ledger = object.__new__(SelectedRunLedger)
    ledger.identity = rows[0]['identity']
    key = call['key']
    campaign = dict(active_markets=['us'], state='MODEL_BUDGETED', pending=key, used={key:call},
                    completed=[], runtime=None, model_total=1, model_outputs={})
    with pytest.raises(ValueError):
        ledger._apply(deepcopy(campaign), 'RESULT', dict(key=key, ok=False, model_failure=dict(proof, timeout=True)))
    ledger._apply(campaign, 'RESULT', dict(key=key, ok=False, model_failure=proof))
    assert campaign['pending'] is None and campaign['state'] == 'STOPPED_NO_SEND'
    assert campaign['model_total'] == 1 and campaign['local_model_failures'][key] == proof
