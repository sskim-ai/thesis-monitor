"""Proven no-model retirement never converts an unknown failure into research."""

from datetime import datetime, timezone
import fcntl
import json

import pytest

from app.services.dated_research_model import digest, encoded
from app.services.unified_run_artifacts import durable_bytes, durable_json
from scripts import close_unverified_pre_model as close
from scripts import research_job_worker as worker
from scripts.common_research_execution import common_transport
from scripts.on_demand_research_execution import compile_plan
from tests import test_common_research_bridge


def ledger_bytes(transport, *, model=False, pending=False):
    scope = transport['request_scope']
    admitted = dict(scope={**scope, **{key:transport[key] for key in (
        'request_sha256','approval_plan_sha256','configuration_sha256')}})
    identity = dict(purpose='EXACT_RESEARCH_NO_SEND', send=False, database_identity=None,
        source_admission_sha256=digest(encoded(admitted)),
        children={scope['market']:dict(subjects=[scope['ticker']], execution_generation='fixture-analysis')})
    events = [('OPEN', {}), ('EXACT_RESEARCH_ADMITTED', {'receipt':admitted}),
        ('PLAN', {}), ('INTENT', {'key':'HTTP:fixture','kind':'MODEL' if model else 'HTTP'}),
        ('PHYSICAL_INTENT', {'attempt_id':'one', 'provider':'sec_edgar', 'phase':'SOURCE'}),
        ('PHYSICAL_DISPATCH', {'attempt_id':'one'})]
    if not pending:
        events += [('PHYSICAL_RESULT', {'attempt_id':'one','outcome':'HTTP_RESPONSE','status':200}),
                   ('RESULT', {'key':'HTTP:fixture','ok':True})]
    events += [('SOURCE', {}), ('MODEL_PLAN', {}), ('STOP', {'reason':'ORIGINAL_BACKEND_AUTHORITY_REVOKED'})]
    raw, previous = [], None
    for index, (event, value) in enumerate(events):
        row = dict(identity=identity, sequence=index, previous=previous, event=event, value=value,
                   recorded_at=datetime.now(timezone.utc).isoformat())
        previous = row['sha256'] = digest(encoded(row))
        raw.append(encoded(row)+b'\n')
    return b''.join(raw)


@pytest.fixture
def common_jobs(tmp_path):
    return test_common_research_bridge.job_factory.__wrapped__(tmp_path)


@pytest.fixture
def abandoned(common_jobs, monkeypatch):
    jobs = common_jobs()
    subject = dict(ticker='ZZXQ', market='US', exchange='NYSE', request_id='abandoned-fixture')
    jobs.request(subject)
    record = jobs.request_record(subject['request_id'])
    request = record['execution']
    plan = compile_plan(request, output=jobs.runs)
    scope = digest(encoded(plan))
    transport = common_transport(request, plan, scope, 1)
    jobs.state(record, 'FAILED', admitted_plan_sha256=scope, missing=[worker.UNVERIFIED_OUTCOME])
    durable_json(jobs.root/worker.DISPATCH_RECEIPT, worker._dispatch_receipt(record, scope))
    root = jobs.runs/request['run_id']
    durable_json(root/'PLAN.json', plan)
    durable_json(root/'COMMON_TRANSPORT.json', transport)
    durable_json(root/'common/source-seal.json', {'fixture':'source-seal'})
    durable_json(root/'common/model-window.json', {'fixture':'model-window'})
    durable_bytes(root/'common/campaign.jsonl', ledger_bytes(transport))
    lease_path = jobs.root/'joint.lock'
    lease_path.touch(mode=0o600)
    lease = worker.SharedResearchLease(lease_path)
    monkeypatch.setattr(close, 'observe_processes', lambda *a: dict(
        observed_at=datetime.now(timezone.utc).isoformat(), snapshot_sha256='f'*64,
        matched_processes=[], inspected_process_count=1))
    return jobs, record, root, scope, transport, lease


def test_read_only_inspection_then_exact_closure_preserves_originals(abandoned):
    jobs, record, root, scope, transport, lease = abandoned
    originals = {path: path.read_bytes() for path in root.rglob('*') if path.is_file()}
    request_id = record['selection']['request_id']
    preview = close.close_pre_model(jobs, request_id, shared_lease=lease)
    assert preview['ledger']['model_invocations'] == 0
    assert not (root/close.CLOSURE_FILE).exists()
    result = close.close_pre_model(jobs, request_id, shared_lease=lease,
                                   expected_input_sha256=preview['input_sha256'])
    assert result['status'] == 'FAILED' and result['missing'] == [close.CLOSURE_CODE]
    assert 'operator_closure' not in jobs.status(record['selection'])
    assert not (jobs.root/worker.DISPATCH_RECEIPT).exists()
    assert not (root/'RESULT.json').exists() and not (root/'CATALOG.json').exists()
    assert all(path.read_bytes() == raw for path,raw in originals.items())
    receipt = json.loads((root/close.CLOSURE_FILE).read_bytes())
    assert receipt['original_cause'] == 'UNAVAILABLE' and not receipt['automatic_replay']
    assert close.close_pre_model(jobs, request_id, shared_lease=lease,
        expected_input_sha256=preview['input_sha256']) == result


@pytest.mark.parametrize('change', ['model','pending','tampered','new-result','new-preflight'])
def test_unproven_or_already_modeled_work_stays_blocked(abandoned, change):
    jobs, record, root, scope, transport, lease = abandoned
    if change in ('model','pending'):
        durable_bytes(root/'common/campaign.jsonl', ledger_bytes(transport, **{change:True}))
    elif change == 'tampered':
        path = root/'common/campaign.jsonl'
        durable_bytes(path, path.read_bytes().replace(b'"status":200', b'"status":201'))
    else:
        durable_json(root/('common/RESULT.json' if change == 'new-result' else 'common/model-runtime-preflight.json'),
                     {'fixture':'unexpected'})
    with pytest.raises(ValueError):
        close.close_pre_model(jobs, record['selection']['request_id'], shared_lease=lease,
                              expected_input_sha256='0'*64)
    assert (jobs.root/worker.DISPATCH_RECEIPT).exists()
    assert jobs.read_state(record)['missing'] == [worker.UNVERIFIED_OUTCOME]


def test_busy_shared_lease_changed_inspection_and_live_process_each_block(abandoned, monkeypatch):
    jobs, record, root, scope, transport, lease = abandoned
    request_id = record['selection']['request_id']
    with lease.path.open('rb') as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ValueError, match='execution_still_active'):
            close.close_pre_model(jobs, request_id, shared_lease=lease)
    preview = close.close_pre_model(jobs, request_id, shared_lease=lease)
    with pytest.raises(ValueError, match='inspected_inputs_changed'):
        close.close_pre_model(jobs, request_id, shared_lease=lease, expected_input_sha256='0'*64)
    def active(*args):
        raise ValueError('closure_associated_process_still_present')
    monkeypatch.setattr(close, 'observe_processes', active)
    with pytest.raises(ValueError, match='process_still_present'):
        close.close_pre_model(jobs, request_id, shared_lease=lease,
                              expected_input_sha256=preview['input_sha256'])
    assert (jobs.root/worker.DISPATCH_RECEIPT).exists() and not (root/close.CLOSURE_FILE).exists()


@pytest.mark.parametrize('crash_after', ['receipt','state'])
def test_crash_after_durable_closure_finishes_without_a_replay(abandoned, monkeypatch, crash_after):
    jobs, record, root, scope, transport, lease = abandoned
    request_id = record['selection']['request_id']
    preview = close.close_pre_model(jobs, request_id, shared_lease=lease)
    original_state = jobs.state
    original_clear = worker._clear_dispatch
    def crash(*args, **kwargs):
        raise OSError('synthetic interruption')
    if crash_after == 'receipt':
        monkeypatch.setattr(jobs, 'state', crash)
    else:
        monkeypatch.setattr(worker, '_clear_dispatch', crash)
    with pytest.raises(OSError):
        close.close_pre_model(jobs, request_id, shared_lease=lease,
                              expected_input_sha256=preview['input_sha256'])
    assert (root/close.CLOSURE_FILE).exists() and (jobs.root/worker.DISPATCH_RECEIPT).exists()
    monkeypatch.setattr(jobs, 'state', original_state)
    monkeypatch.setattr(worker, '_clear_dispatch', original_clear)
    def forbidden(*args, **kwargs):
        pytest.fail('closure recovery must not execute or publish')
    result = worker.drain_queue_once(jobs, shared_lease=lease, executor=forbidden, publisher=forbidden)
    assert result['missing'] == [close.CLOSURE_CODE]
    assert not (jobs.root/worker.DISPATCH_RECEIPT).exists()


@pytest.mark.parametrize('kind', ['run_id','generation','engine','original_pid'])
def test_actual_process_filter_rejects_associated_command_or_older_worker(monkeypatch, kind):
    from datetime import timedelta
    from types import SimpleNamespace
    now = datetime.now().astimezone().replace(microsecond=0)
    command = {'run_id':'python --output /runs/MODEL_FIXTURE/common',
        'generation':'codex --input /private/fixture-generation/input',
        'engine':"python -c app.jobs.exact_research", 'original_pid':'python source-worker'}[kind]
    row = f"121212 1 {(now-timedelta(minutes=1)).strftime('%a %b %d %H:%M:%S %Y')} {command}\n"
    monkeypatch.setattr(close.subprocess, 'run', lambda *a,**k: SimpleNamespace(stdout=row.encode()))
    ledger = dict(last_at=now.isoformat(),execution_generation='fixture-generation',
                  source_worker_pids=[121212] if kind=='original_pid' else [])
    with pytest.raises(ValueError, match='associated_process_still_present'):
        close.observe_processes({'run_id':'MODEL_FIXTURE'}, ledger)


def test_reused_pid_with_later_start_is_not_the_old_source_worker(monkeypatch):
    from datetime import timedelta
    from types import SimpleNamespace
    now = datetime.now().astimezone().replace(microsecond=0)
    row = f"121212 1 {now.strftime('%a %b %d %H:%M:%S %Y')} unrelated-process\n"
    monkeypatch.setattr(close.subprocess, 'run', lambda *a,**k: SimpleNamespace(stdout=row.encode()))
    result = close.observe_processes({'run_id':'MODEL_FIXTURE'}, dict(
        last_at=(now-timedelta(minutes=1)).isoformat(),execution_generation='fixture-generation',
        source_worker_pids=[121212]))
    assert result['matched_processes']==[] and result['inspected_process_count']==1
