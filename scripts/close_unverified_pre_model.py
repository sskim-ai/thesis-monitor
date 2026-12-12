"""Explicitly close one abandoned, proven zero-model research; never replay it.

The default inspection is read-only. Execution requires the exact inspection
input hash, the existing worker lock and shared lease, two process observations,
and the unchanged original evidence. The default requires a proven zero-model
ledger. The explicitly selected pre-intent case closes only the local dispatch;
historical external usage and the execution outcome remain unverified.
The separate unverified-outcome mode never asserts that the child did not start.
"""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import subprocess

from app.services.dated_research_model import digest, encoded
from app.services.research_artifact_budget import plain_path
from app.services.research_jobs import ResearchJobs, private_file
from app.services.stock_chart_saved_research import read_pinned
from app.services.unified_run_artifacts import durable_json


CLOSURE_FILE = 'OPERATOR_PRE_MODEL_CLOSURE.json'
CLOSURE_CODE = 'OPERATOR_CLOSED_PRE_MODEL_CAUSE_UNAVAILABLE'
PRE_INTENT_CODE = 'OPERATOR_CLOSED_PRE_INTENT_OUTCOME_UNVERIFIED'
PRE_INTENT_CONTRACT = 'tm-operator-pre-intent-closure-v1'
PRE_INTENT_KIND = 'BEFORE_PROCESS_INTENT_EVIDENCE_ONLY'
UNVERIFIED_CODE = 'OPERATOR_CLOSED_LOCAL_DISPATCH_OUTCOME_UNVERIFIED'
UNVERIFIED_CONTRACT = 'tm-operator-local-dispatch-unverified-closure-v1'
UNVERIFIED_KIND = 'LEGACY_TRANSPORT_LOCAL_DISPATCH_ONLY'
_FILES = ('PLAN.json', 'COMMON_TRANSPORT.json', 'common/campaign.jsonl',
          'common/source-seal.json', 'common/model-window.json')
_EVENTS = {'OPEN', 'EXACT_RESEARCH_ADMITTED', 'PLAN', 'INTENT', 'PHYSICAL_INTENT',
           'PHYSICAL_DISPATCH', 'PHYSICAL_RESULT', 'RESULT', 'CAPTURE', 'SOURCE', 'MODEL_PLAN', 'STOP'}


def _read(path):
    path = plain_path(path)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o077 or not 0 < info.st_size <= 64 * 1024**2):
            raise ValueError('closure_private_original_required')
        raw = stream.read(64 * 1024**2 + 1)
        if len(raw) != info.st_size:
            raise ValueError('closure_original_changed_during_read')
        return raw


def prove_pre_model_ledger(raw, transport):
    """Verify the original chain and every pending HTTP pair; reject model work."""
    if not raw.endswith(b'\n'):
        raise ValueError('closure_torn_ledger')
    previous = identity = None
    logical, physical, dispatched, complete = set(), {}, set(), set()
    markers, worker_pids = {}, set()
    scope = transport['request_scope']
    for index, line in enumerate(raw.splitlines()):
        row = json.loads(line)
        pin = row.pop('sha256')
        if (row['sequence'] != index or row['previous'] != previous or digest(encoded(row)) != pin
                or identity is not None and identity != row['identity'] or row['event'] not in _EVENTS):
            raise ValueError('closure_ledger_chain_or_event_changed')
        identity = row['identity']
        previous = pin
        event, value = row['event'], row['value']
        markers[event] = markers.get(event, 0) + 1
        if event == 'INTENT':
            if value.get('kind') != 'HTTP' or value['key'] in logical:
                raise ValueError('closure_not_proven_zero_model')
            logical.add(value['key'])
        elif event == 'RESULT':
            if value['key'] not in logical or value.get('ok') is not True:
                raise ValueError('closure_logical_http_unsettled')
            logical.remove(value['key'])
        elif event == 'PHYSICAL_INTENT':
            key = value['attempt_id']
            if key in physical or value.get('phase') != 'SOURCE':
                raise ValueError('closure_physical_http_scope_changed')
            physical[key] = value['provider']
            if type(value.get('worker_pid')) is int:
                worker_pids.add(value['worker_pid'])
        elif event == 'PHYSICAL_DISPATCH':
            key = value['attempt_id']
            if key not in physical or key in dispatched:
                raise ValueError('closure_physical_http_scope_changed')
            dispatched.add(key)
        elif event == 'PHYSICAL_RESULT':
            key = value['attempt_id']
            if (key not in dispatched or key in complete or value.get('outcome') != 'HTTP_RESPONSE'
                    or type(value.get('status')) is not int):
                raise ValueError('closure_physical_http_unsettled')
            complete.add(key)
        elif event == 'EXACT_RESEARCH_ADMITTED':
            admitted = value['receipt']
            bound = admitted['scope']
            keys = ('request_id', 'run_id', 'ticker', 'market', 'exchange')
            if (digest(encoded(admitted)) != identity['source_admission_sha256']
                    or any(bound[key] != scope[key] for key in keys)
                    or any(bound[key] != transport[key] for key in (
                        'request_sha256', 'approval_plan_sha256', 'configuration_sha256'))):
                raise ValueError('closure_ledger_transport_binding_changed')
    if (identity is None or identity.get('purpose') != 'EXACT_RESEARCH_NO_SEND'
            or identity.get('send') is not False or identity.get('database_identity') is not None
            or logical or set(physical) != dispatched or dispatched != complete
            or any(markers.get(key) != 1 for key in ('EXACT_RESEARCH_ADMITTED', 'SOURCE', 'MODEL_PLAN'))
            or event != 'STOP' or value.get('reason') != 'ORIGINAL_BACKEND_AUTHORITY_REVOKED'):
        raise ValueError('closure_pre_model_completion_unproven')
    children = identity['children']
    market = scope['market']
    if set(children) != {market} or children[market]['subjects'] != [scope['ticker']]:
        raise ValueError('closure_ledger_subject_changed')
    providers = {provider: list(physical.values()).count(provider) for provider in sorted(set(physical.values()))}
    return dict(ledger_sha256=digest(raw), rows=index+1, last_at=row['recorded_at'],
        model_invocations=0, physical_http=len(dispatched), providers=providers,
        pending_logical_http=0, pending_physical_http=0, source_worker_pids=sorted(worker_pids),
        execution_generation=children[market]['execution_generation'])


def observe_processes(scope, ledger):
    """Inspect live commands, retaining only hashes and matching process metadata."""
    completed = subprocess.run(['/bin/ps', '-ww', '-axo', 'pid=,ppid=,lstart=,command='],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, env={**os.environ, 'LC_ALL':'C'}, timeout=20)
    processes = []
    for line in completed.stdout.decode('utf-8', errors='replace').splitlines():
        parts = line.strip().split(None, 7)
        if len(parts) != 8 or not parts[0].isdigit() or not parts[1].isdigit():
            raise ValueError('closure_process_snapshot_unreadable')
        started = datetime.strptime(' '.join(parts[2:7]), '%a %b %d %H:%M:%S %Y').astimezone()
        processes.append((int(parts[0]), int(parts[1]), started, parts[7]))
    parents = {pid: ppid for pid, ppid, _, _ in processes}
    control, current = set(), os.getpid()
    while current > 0 and current not in control:
        control.add(current)
        current = parents.get(current, 0)
    last_at = datetime.fromisoformat(ledger['last_at']) if ledger is not None else None
    matches = []
    for pid, ppid, started, command in processes:
        if pid in control:
            continue
        if (scope['run_id'] in command or 'app.jobs.exact_research' in command
                or ledger is not None and (ledger['execution_generation'] in command
                    or pid in ledger['source_worker_pids'] and started <= last_at)):
            matches.append(dict(pid=pid, ppid=ppid, started_at=started.isoformat(),
                                command_sha256=digest(command.encode())))
    if matches:
        raise ValueError('closure_associated_process_still_present')
    return dict(observed_at=datetime.now(timezone.utc).isoformat(), snapshot_sha256=digest(completed.stdout),
                matched_processes=[], inspected_process_count=len(processes))


def _inputs(jobs, record, state, scope, *, closed_dispatch_sha256=None):
    from scripts.research_job_worker import DISPATCH_RECEIPT, _dispatch_receipt
    root = plain_path(jobs.runs / record['execution']['run_id'])
    active_path = jobs.root / DISPATCH_RECEIPT
    if closed_dispatch_sha256 is not None and not active_path.exists():
        active_sha = closed_dispatch_sha256
    else:
        active_raw = private_file(active_path)
        if json.loads(active_raw) != _dispatch_receipt(record, scope):
            raise ValueError('closure_active_dispatch_changed')
        active_sha = digest(active_raw)
    if any((root/name).exists() for name in ('RESULT.json', 'common/RESULT.json',
            'common/model-runtime-preflight.json', 'common/unified-snapshot-runs')):
        raise ValueError('closure_existing_model_or_result_requires_original_reconciliation')
    originals = {name:_read(root/name) for name in _FILES}
    transport, plan = json.loads(originals['COMMON_TRANSPORT.json']), json.loads(originals['PLAN.json'])
    if (transport['approval_plan_sha256'] != scope or digest(encoded(plan)) != scope
            or plan['request_sha256'] != digest(encoded(record['execution']))):
        raise ValueError('closure_original_plan_changed')
    ledger = prove_pre_model_ledger(originals['common/campaign.jsonl'], transport)
    pins = dict(request_sha256=digest(private_file(jobs.requests/(record['selection']['request_id']+'.json'))),
        state_sha256=digest(private_file(jobs.states/(record['selection']['request_id']+'.json'))),
        dispatch_sha256=active_sha, files={name:digest(raw) for name,raw in originals.items()})
    return root, transport, ledger, pins


def _pre_intent_inputs(jobs, record, state, scope, *, closed_dispatch_sha256=None, recovering=False):
    """Strictly inspect the pre-intent shape; missing ledger alone is never sufficient."""
    from app.services.common_research_policy import COMMON_ENGINE
    from app.services.research_stock_transport_limits import decode_common_transport
    from scripts.common_research_execution import common_transport
    from scripts.research_job_worker import DISPATCH_RECEIPT, _dispatch_receipt

    request = record['execution']
    root = plain_path(jobs.runs / request['run_id'])
    info = root.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError('closure_private_original_required')
    required = {'PLAN.json', 'COMMON_TRANSPORT.json'}
    allowed = required | {'DISPATCH_FAILURE.json'}
    if recovering:
        allowed.add(CLOSURE_FILE)
    actual = {p.name for p in root.iterdir()}
    # Reject every additional artifact, even a symlink, empty common directory,
    # pending temporary write, process intent/exit, or partial result.
    if not required <= actual or not actual <= allowed:
        raise ValueError('closure_pre_intent_artifact_set_changed')
    active_path = jobs.root / DISPATCH_RECEIPT
    if closed_dispatch_sha256 is not None and not os.path.lexists(active_path):
        active_sha = closed_dispatch_sha256
    else:
        active_raw = private_file(active_path)
        if active_raw != encoded(_dispatch_receipt(record, scope)) + b'\n':
            raise ValueError('closure_active_dispatch_changed')
        active_sha = digest(active_raw)
    originals = {name: _read(root / name) for name in sorted(actual - {CLOSURE_FILE})}
    plan = json.loads(originals['PLAN.json'])
    transport = decode_common_transport(originals['COMMON_TRANSPORT.json'])
    if (plan.get('engine_version') != COMMON_ENGINE or request.get('engine_version') != COMMON_ENGINE
            or plan.get('NO_SEND') is not True or digest(encoded(plan)) != scope
            or plan['request_sha256'] != digest(encoded(request))
            or state.get('NO_SEND') is not True or state.get('admitted_plan_sha256') != scope
            or record['public'].get('research_reference') != request['run_id']
            or state.get('research_reference') != request['run_id']
            or (state.get('missing') != [PRE_INTENT_CODE]
                and (state.get('status') != 'FAILED'
                     or state.get('missing') != ['EXECUTION_OUTCOME_UNVERIFIED']
                     or (state.get('queue_approval') or {}).get('request_sha256') != plan['request_sha256']))):
        raise ValueError('closure_original_plan_changed')
    lane = transport['request_scope']['kiwoom_lane_start_sequence']
    if transport != common_transport(request, plan, scope, lane):
        raise ValueError('closure_original_transport_changed')
    if 'DISPATCH_FAILURE.json' in originals:
        failure = json.loads(originals['DISPATCH_FAILURE.json'])
        if (failure.get('contract') != 'tm-research-dispatch-first-error-v1'
                or failure.get('request_id') != record['selection']['request_id']
                or failure.get('run_id') != request['run_id'] or failure.get('admitted_plan_sha256') != scope
                or failure.get('NO_SEND') is not True
                or not isinstance(failure.get('observed_artifacts'), list)
                or set(failure['observed_artifacts']) != required):
            raise ValueError('closure_pre_intent_prior_process_evidence')
    catalog, _ = jobs.catalog_snapshot(strict=True)
    if request['run_id'] in catalog['research'].get(request['ticker'], {}):
        raise ValueError('closure_existing_model_or_result_requires_original_reconciliation')
    state_raw = private_file(jobs.states / (record['selection']['request_id'] + '.json'))
    if state_raw != encoded(state) + b'\n':
        raise ValueError('closure_original_state_changed')
    request_raw = private_file(jobs.requests / (record['selection']['request_id'] + '.json'))
    if json.loads(request_raw) != record:
        raise ValueError('closure_original_request_changed')
    pins = dict(proof_kind=PRE_INTENT_KIND,
        request_sha256=digest(request_raw),
        state_sha256=digest(state_raw), dispatch_sha256=active_sha,
        files={name: digest(raw) for name, raw in originals.items()})
    # No synthetic ledger, observed usage counts, source seal or ModelPlan.
    return root, transport, None, pins


def _unverified_inputs(jobs, record, state, scope, *, closed_dispatch_sha256=None, recovering=False):
    """Bind original legacy evidence without rebuilding a modern transport."""
    from app.services.common_research_policy import COMMON_ENGINE, STANDING_RESEARCH
    from app.services.research_holder_context import bound_common_holder_context
    from app.services.research_stock_transport_limits import decode_common_transport
    from scripts.common_research_execution import REQUEST_CONTRACT
    from scripts.on_demand_research_execution import _stock
    from scripts.research_job_worker import DISPATCH_RECEIPT, _dispatch_receipt, UNVERIFIED_OUTCOME

    request = record['execution']
    request_id, run_id = request['request_id'], request['run_id']
    root = plain_path(jobs.runs / run_id)
    st = root.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError('closure_private_original_required')
    required = {'PLAN.json', 'COMMON_TRANSPORT.json'}
    if {p.name for p in root.iterdir()} != required | ({CLOSURE_FILE} if recovering else set()):
        # Any additional evidence belongs in the ordinary reconciliation path.
        raise ValueError('closure_unverified_artifact_set_changed')
    active = jobs.root / DISPATCH_RECEIPT
    if closed_dispatch_sha256 is not None and not os.path.lexists(active):
        active_sha = closed_dispatch_sha256
    else:
        raw = private_file(active)
        if raw != encoded(_dispatch_receipt(record, scope)) + b'\n':
            raise ValueError('closure_active_dispatch_changed')
        active_sha = digest(raw)
    request_raw = private_file(jobs.requests / (request_id + '.json'))
    state_raw = private_file(jobs.states / (request_id + '.json'))
    if json.loads(request_raw) != record or state_raw != encoded(state) + b'\n':
        raise ValueError('closure_original_request_or_state_changed')
    originals = {name: _read(root / name) for name in sorted(required)}
    plan = json.loads(originals['PLAN.json'])
    transport = decode_common_transport(originals['COMMON_TRANSPORT.json'])
    req_sha = digest(encoded(request))
    if (request_id != record['selection']['request_id'] or state.get('status') != 'FAILED'
            or state.get('NO_SEND') is not True or plan.get('NO_SEND') is not True
            or state.get('admitted_plan_sha256') != scope or digest(encoded(plan)) != scope
            or plan.get('request_sha256') != req_sha or plan.get('run_id') != run_id
            or state.get('research_reference') != run_id
            or record['public'].get('research_reference') != run_id
            or plan.get('engine_version') != COMMON_ENGINE or request.get('engine_version') != COMMON_ENGINE
            or (not recovering or state.get('missing') != [UNVERIFIED_CODE])
            and (state.get('missing') != [UNVERIFIED_OUTCOME]
                 or (state.get('queue_approval') or {}).get('request_sha256') != req_sha)):
        raise ValueError('closure_original_plan_changed')
    if (transport.get('contract') != REQUEST_CONTRACT
            or transport.get('approval_plan_sha256') != scope or transport.get('request_sha256') != req_sha
            or transport.get('configuration_sha256') != digest(encoded(request['common_research']))):
        raise ValueError('closure_unverified_transport_binding_changed')
    wire = transport['request_scope']
    providers = plan['maximum_provider_physical_http']
    expected = {k: request[k] for k in ('request_id','run_id','ticker','market','exchange','analysis_as_of')}
    expected.update(execution_window=plan['execution_window'], provider_caps=providers,
        max_http=None if plan['model_internal_usage'] == STANDING_RESEARCH else sum(providers.values()),
        identity_discovery=plan['identity_discovery'], max_model_attempts=plan['maximum_model_attempts'],
        stock_receipt_sha256=plan['stock_receipt_sha256'], context_sha256=plan['research_context_sha256'])
    lane = wire.get('kiwoom_lane_start_sequence')
    from scripts.research_execution_request import requires_kiwoom_sequence
    if not (type(lane) is int and lane >= 0 if requires_kiwoom_sequence(providers) else lane is None):
        raise ValueError('closure_unverified_lane_binding_changed')
    if wire != dict(expected, kiwoom_lane_start_sequence=lane):
        # Not a compatibility conversion; the original wire must be legacy-shaped.
        raise ValueError('closure_unverified_transport_binding_changed')
    if set(transport) != {'contract','request_scope','approval_plan_sha256','request_sha256',
                           'configuration_sha256','stock_reference','holder_context'}:
        raise ValueError('closure_unverified_transport_binding_changed')
    stock = _stock(request)
    context = bound_common_holder_context(request, stock)
    if (transport['stock_reference'] != stock or transport['holder_context'] != context
            or (digest(encoded(stock)) if stock is not None else None) != wire['stock_receipt_sha256']
            or (context['sha256'] if context is not None else None) != wire['context_sha256']):
        raise ValueError('closure_unverified_stock_or_context_changed')
    catalog, _ = jobs.catalog_snapshot(strict=True)
    if run_id in catalog['research'].get(request['ticker'], {}):
        raise ValueError('closure_existing_model_or_result_requires_original_reconciliation')
    return root, transport, None, dict(proof_kind=UNVERIFIED_KIND,
        request_sha256=digest(request_raw), state_sha256=digest(state_raw),
        dispatch_sha256=active_sha, recorded_policy_sha256=record['policy_sha256'],
        files={name: digest(raw) for name, raw in originals.items()})


def _write_closed_state(jobs, record, scope, receipt, path):
    from scripts.research_job_worker import _clear_dispatch
    result = jobs.state(record, 'FAILED', admitted_plan_sha256=scope, missing=[receipt['disposition']],
        operator_closure=dict(path=str(path), sha256=digest(encoded(receipt))))
    _clear_dispatch(jobs, record, scope)
    return result


def recover_operator_closure(jobs, record, state, scope, *, expected_input_sha256=None,
                             before_process_intent=None, unverified_outcome=None,
                             same_account_idle_confirmed=False):
    """Finish only an already-authorized immutable closure after a local crash."""
    path = jobs.runs/record['execution']['run_id']/CLOSURE_FILE
    if not path.exists():
        return None
    receipt = json.loads(private_file(path))
    pre_intent = receipt.get('contract') == PRE_INTENT_CONTRACT
    unverified = receipt.get('contract') == UNVERIFIED_CONTRACT
    disposition = UNVERIFIED_CODE if unverified else PRE_INTENT_CODE if pre_intent else CLOSURE_CODE
    if (receipt.get('contract') not in ('tm-operator-pre-model-closure-v1', PRE_INTENT_CONTRACT, UNVERIFIED_CONTRACT)
            or receipt.get('disposition') != disposition
            or receipt.get('request_id') != record['selection']['request_id']
            or receipt.get('run_id') != record['execution']['run_id']
            or receipt.get('admitted_plan_sha256') != scope or receipt.get('NO_SEND') is not True):
        raise ValueError('closure_saved_receipt_scope_changed')
    expected = receipt['input_pins']
    if (pre_intent or unverified) and (expected.get('proof_kind') != (UNVERIFIED_KIND if unverified else PRE_INTENT_KIND)
            or receipt.get('ledger') is not None
            or receipt.get('historical_usage') != 'UNVERIFIED_NO_LEDGER'
            or receipt.get('automatic_replay') is not False or receipt.get('accepted_research') is not False
            or digest(encoded(receipt.get('original_dispatch')) + b'\n') != expected['dispatch_sha256']
            or receipt.get('original_state', {}).get('status') != 'FAILED'
            or receipt['original_state'].get('missing') != ['EXECUTION_OUTCOME_UNVERIFIED']
            or digest(encoded(receipt['original_state']) + b'\n') != expected['state_sha256']):
        raise ValueError('closure_saved_pre_intent_evidence_changed')
    if unverified and (receipt.get('historical_execution_outcome') != 'UNVERIFIED'
                       or receipt.get('same_account_idle_confirmed') is not True):
        raise ValueError('closure_saved_unverified_evidence_changed')
    if before_process_intent is not None and pre_intent != before_process_intent:
        raise ValueError('closure_saved_receipt_mode_changed')
    if unverified_outcome is not None and unverified != unverified_outcome:
        raise ValueError('closure_saved_receipt_mode_changed')
    if expected_input_sha256 is not None and digest(encoded(expected)) != expected_input_sha256:
        raise ValueError('closure_inspected_inputs_changed')
    # The Consumer must not finish a new unverified closure in the background:
    # require the same approved hash and a fresh account-idle confirmation.
    if unverified and expected_input_sha256 is None:
        return state
    if unverified and not same_account_idle_confirmed:
        raise ValueError('closure_same_account_idle_confirmation_required')
    closed = (state.get('status') == 'FAILED' and state.get('missing') == [disposition]
              and state.get('operator_closure') == dict(path=str(path), sha256=digest(encoded(receipt))))
    read_inputs = _unverified_inputs if unverified else _pre_intent_inputs if pre_intent else _inputs
    root, transport, ledger, pins = read_inputs(jobs, record, state, scope,
        closed_dispatch_sha256=expected['dispatch_sha256'] if closed else None,
        **({'recovering': True} if pre_intent or unverified else {}))
    if (any(pins[key] != expected[key] for key in ('request_sha256','dispatch_sha256','files'))
            or unverified and pins['recorded_policy_sha256'] != expected['recorded_policy_sha256']
            or not closed and pins['state_sha256'] != expected['state_sha256']):
        raise ValueError('closure_saved_inputs_changed')
    observe_processes(transport['request_scope'], ledger)
    return _write_closed_state(jobs, record, scope, receipt, path)


def close_pre_model(jobs, request_id, *, shared_lease, expected_input_sha256=None, before_process_intent=False,
                    unverified_outcome=False, same_account_idle_confirmed=False):
    from scripts.research_job_worker import UNVERIFIED_OUTCOME, _pinned_plan, _worker_lock, _dispatch_receipt
    if before_process_intent and unverified_outcome:
        raise ValueError('closure_modes_are_mutually_exclusive')
    if unverified_outcome and expected_input_sha256 is not None and not same_account_idle_confirmed:
        raise ValueError('closure_same_account_idle_confirmation_required')
    with _worker_lock(jobs), shared_lease.acquire() as acquired:
        if not acquired:
            raise ValueError('closure_shared_execution_still_active')
        record = jobs.request_record(request_id)
        state = jobs.read_state(record)
        _, scope = _pinned_plan(jobs, record)
        if expected_input_sha256 is not None:
            recovered = recover_operator_closure(jobs, record, state, scope,
                expected_input_sha256=expected_input_sha256, before_process_intent=before_process_intent,
                unverified_outcome=unverified_outcome, same_account_idle_confirmed=same_account_idle_confirmed)
            if recovered is not None:
                return recovered
        if state.get('status') != 'FAILED' or state.get('missing') != [UNVERIFIED_OUTCOME]:
            raise ValueError('closure_only_failed_unverified_pre_model')
        read_inputs = _unverified_inputs if unverified_outcome else _pre_intent_inputs if before_process_intent else _inputs
        root, transport, ledger, pins = read_inputs(jobs, record, state, scope)
        first = observe_processes(transport['request_scope'], ledger)
        input_sha = digest(encoded(pins))
        if expected_input_sha256 is None:
            return dict(status=('ELIGIBLE_FOR_EXPLICIT_UNVERIFIED_OUTCOME_CLOSURE' if unverified_outcome
                                else 'ELIGIBLE_FOR_EXPLICIT_PRE_INTENT_CLOSURE' if before_process_intent
                                else 'ELIGIBLE_FOR_EXPLICIT_PRE_MODEL_CLOSURE'), request_id=request_id,
                        input_sha256=input_sha, ledger=ledger, process_observation=first, NO_SEND=True,
                        **({'historical_usage': 'UNVERIFIED_NO_LEDGER'} if before_process_intent or unverified_outcome else {}),
                        **({'historical_execution_outcome': 'UNVERIFIED',
                            'same_account_idle_confirmation_required_at_close':True} if unverified_outcome else {}))
        if expected_input_sha256 != input_sha:
            raise ValueError('closure_inspected_inputs_changed')
        second = observe_processes(transport['request_scope'], ledger)
        _, _, _, current_pins = read_inputs(jobs, record, state, scope)
        if current_pins != pins:
            raise ValueError('closure_inputs_changed_after_process_observation')
        receipt = dict(contract=(UNVERIFIED_CONTRACT if unverified_outcome else
                                PRE_INTENT_CONTRACT if before_process_intent else 'tm-operator-pre-model-closure-v1'),
            request_id=request_id,
            run_id=record['execution']['run_id'], admitted_plan_sha256=scope,
            recorded_at=datetime.now(timezone.utc).isoformat(), input_pins=pins,
            original_state=state, original_cause='UNAVAILABLE',
            disposition=UNVERIFIED_CODE if unverified_outcome else PRE_INTENT_CODE if before_process_intent else CLOSURE_CODE,
            ledger=ledger, process_observations=[first,second], NO_SEND=True,
            automatic_replay=False, accepted_research=False,
            **({'historical_usage': 'UNVERIFIED_NO_LEDGER',
                'original_dispatch': _dispatch_receipt(record, scope)} if before_process_intent or unverified_outcome else {}),
            **({'historical_execution_outcome': 'UNVERIFIED',
                'same_account_idle_confirmed': True} if unverified_outcome else {}))
        path = root/CLOSURE_FILE
        durable_json(path, receipt, exclusive=True)
        return _write_closed_state(jobs, record, scope, receipt, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('job-root','policy','base-catalog','shared-lease'):
        parser.add_argument('--'+name, type=Path, required=True)
    for name in ('policy-sha256','base-catalog-sha256','request-id'):
        parser.add_argument('--'+name, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--before-process-intent', action='store_true',
        help='Explicit pre-intent evidence-only mode; operator must verify the original intent-before-spawn release. Never claims zero historical calls.')
    mode.add_argument('--unverified-outcome', action='store_true',
        help='Close only the local dispatch for an original legacy transport. Historical execution and usage remain unverified.')
    parser.add_argument('--same-account-idle-confirmed', action='store_true',
        help='Operator confirms non-concurrent use of the same account at explicit unverified-outcome closure.')
    parser.add_argument('--close-input-sha256', help='Exact hash returned by the preceding read-only inspection')
    args = parser.parse_args()
    if args.close_input_sha256 and not re.fullmatch(r'[a-f0-9]{64}', args.close_input_sha256):
        parser.error('--close-input-sha256 must be an exact SHA-256')
    if args.same_account_idle_confirmed and not (args.unverified_outcome and args.close_input_sha256):
        parser.error('--same-account-idle-confirmed is only for the approved unverified-outcome closure')
    from scripts.research_job_worker import SharedResearchLease
    policy = read_pinned(dict(path=str(args.policy), sha256=args.policy_sha256))
    jobs = ResearchJobs(args.job_root, policy=policy,
        base_catalog=dict(path=str(args.base_catalog), sha256=args.base_catalog_sha256))
    result = close_pre_model(jobs, args.request_id, shared_lease=SharedResearchLease(args.shared_lease),
                            expected_input_sha256=args.close_input_sha256, before_process_intent=args.before_process_intent,
                            unverified_outcome=args.unverified_outcome, same_account_idle_confirmed=args.same_account_idle_confirmed)
    print(encoded(result).decode())


if __name__ == '__main__':
    main()
