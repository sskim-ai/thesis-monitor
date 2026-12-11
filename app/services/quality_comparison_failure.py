"""QC-only local evidence for a usage-limit exit or a pre-CLI rejection.

No retry or remote billing conclusion. Read already retained local evidence only.
"""
from hashlib import sha256
import json
from pathlib import Path
import re

USAGE_LIMIT = 'MODEL_USAGE_LIMIT_EXHAUSTED'
WORKER_PRE_CLI_REJECTED = 'MODEL_WORKER_REJECTED_PRE_CLI'
_EMPTY_SHA = sha256(b'').hexdigest()
_LIMIT = re.compile(r"^(?:you['’]ve|you have) hit your usage limit(?:[.!\s]|$)", re.I)
_SHA = re.compile(r'[a-f0-9]{64}')
_REASON = re.compile(r'(?:(?:model|production|qc)_|[A-Z]+_)[A-Za-z0-9_]{1,88}')
_PRE_CLI_BOUNDARIES = {'WORKER_AUTHORIZATION', 'INPUT_PREFLIGHT'}
_PRE_CLI_FILES = ('production-authorization.json', 'transport-receipt.json',
                  'parent-exit.json', 'worker-observation.json')


def usage_limit_event(raw):
    """Recognize only explicit error/turn.failed records, never assistant prose."""
    if not isinstance(raw, bytes) or len(raw) > 4 * 1024 * 1024 or not raw.endswith(b'\n'):
        return False
    try:
        rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
    except (ValueError, UnicodeError):
        return False
    if not rows or any(not isinstance(row, dict) for row in rows):
        return False
    if any(row.get('type') == 'turn.completed' for row in rows) or rows[-1].get('type') != 'turn.failed':
        return False
    failed = rows[-1].get('error')
    return isinstance(failed, dict) and isinstance(failed.get('message'), str) and bool(_LIMIT.match(failed['message']))


def _read(path):
    path = Path(path)
    if not path.is_absolute() or any(p.is_symlink() for p in (path, *path.parents)) or not path.is_file():
        raise ValueError('qc_failure_original_file_required')
    before = path.stat()
    if before.st_size > 4 * 1024 * 1024:
        raise ValueError('qc_failure_evidence_too_large')
    raw = path.read_bytes()
    after = path.stat()
    if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
        raise ValueError('qc_failure_evidence_changed')
    return raw


def usage_limit_proof(directory, *, scope, attempt, observation):
    """Return a local closure only for the exact dispatched, reaped attempt."""
    try:
        directory = Path(directory)
        if directory.name != attempt['attempt_id']:
            return None
        raw = {name: _read(directory/name) for name in ('events.jsonl', 'transport-receipt.json',
            'parent-exit.json', 'market-cli-exit.json', 'worker-observation.json')}
        transport, exited, cli, observed = (json.loads(raw[name]) for name in ('transport-receipt.json',
            'parent-exit.json', 'market-cli-exit.json', 'worker-observation.json'))
        if (observed != observation or observed.get('invocation') != attempt['attempt_id']
                or observed.get('attempt') != attempt['ordinal'] or observed.get('stage') != scope['stage']
                or observed.get('subjects') != scope['subjects']
                or observed.get('request_sha256') != scope['payload_sha256']
                or any(observed.get(key) != attempt[key] for key in ('prompt_sha256', 'schema_sha256'))
                or observed.get('worker_dispatched') is not True or observed.get('cli_started') is not True
                or observed.get('worker_reaped') is not True or observed.get('worker_group_reaped') is not True
                or observed.get('execution_integrity') != 'CONFIRMED' or observed.get('timeout_layer') is not None
                or observed.get('completed_turns') != 0 or observed.get('raw_bytes') != 0
                or observed.get('raw_sha256') != _EMPTY_SHA
                or observed.get('remote_completion_and_billing') != 'UNOBSERVED'
                or exited.get('status') != 'WORKER_EXITED' or exited.get('child_reaped') is not True
                or exited.get('worker_group_reaped') is not True or exited.get('returncode') != 0
                or exited.get('raw_bytes') != 0 or exited.get('raw_sha256') != _EMPTY_SHA
                or cli.get('process_started') is not True or cli.get('event_scan_truncated') is not False
                or cli.get('completed_turns') != 0 or cli.get('last_event') != 'turn.failed'
                or type(cli.get('cli_returncode')) is not int or cli['cli_returncode'] == 0
                or observed.get('cli_returncode') != cli['cli_returncode']
                or transport.get('status') != 'FAIL' or transport.get('error_code') != 'PROCESS_NONZERO'
                or transport.get('cli_returncode') != cli['cli_returncode']
                or (transport.get('execution_observation') or {}).get('timed_out') is not False
                or not usage_limit_event(raw['events.jsonl'])):
            return None
        output = directory/'raw-output.json'
        if output.is_symlink() or output.exists():
            if _read(output):
                return None
        return dict(classification=USAGE_LIMIT, slot_id=scope['slot_id'], attempt_id=attempt['attempt_id'],
            ordinal=attempt['ordinal'], stage=scope['stage'], subjects=list(scope['subjects']),
            payload_sha256=scope['payload_sha256'], prompt_sha256=attempt['prompt_sha256'],
            schema_sha256=attempt['schema_sha256'], cli_returncode=cli['cli_returncode'],
            local_worker_reaped=True, completed_model_output=False, timeout=False,
            remote_completion_and_billing='UNOBSERVED', automatic_retry=False,
            evidence_sha256={name: sha256(body).hexdigest() for name,body in raw.items()})
    except (OSError, ValueError, KeyError, TypeError, UnicodeError):
        return None


def validate_usage_limit_proof(proof, scope, attempt):
    """Replay the exact stored failure binding in the two existing ledgers."""
    expected = dict(classification=USAGE_LIMIT, slot_id=scope['slot_id'], attempt_id=attempt['attempt_id'],
        ordinal=attempt['ordinal'], stage=scope['stage'], subjects=scope['subjects'],
        payload_sha256=scope['payload_sha256'], prompt_sha256=attempt['prompt_sha256'],
        schema_sha256=attempt['schema_sha256'], local_worker_reaped=True,
        completed_model_output=False, timeout=False, remote_completion_and_billing='UNOBSERVED',
        automatic_retry=False)
    evidence = proof.get('evidence_sha256', {})
    if (set(proof) != set(expected) | {'cli_returncode','evidence_sha256'}
            or any(proof.get(k) != v for k,v in expected.items())
            or type(proof.get('cli_returncode')) is not int or proof['cli_returncode'] == 0
            or set(evidence) != {'events.jsonl','transport-receipt.json','parent-exit.json',
                                'market-cli-exit.json','worker-observation.json'}
            or any(not isinstance(v,str) or not re.fullmatch('[a-f0-9]{64}', v) for v in evidence.values())):
        raise ValueError('qc_usage_limit_failure_binding')


def worker_pre_cli_receipt(frame, boundary, exc):
    """The worker may record this only before it enters the CLI executor."""
    path = frame.get('directory')
    attempt_id = frame.get('request_id')
    fields = ('authorization_sha256', 'prompt_sha256', 'schema_sha256')
    if (boundary not in _PRE_CLI_BOUNDARIES or not isinstance(path, str)
            or not Path(path).is_absolute() or Path(path).name != attempt_id
            or any(not isinstance(frame.get(k),str) or not _SHA.fullmatch(frame[k]) for k in fields)):
        return None
    reason = str(exc) if isinstance(exc, ValueError) else ''
    return dict(status='FAIL', error_code=WORKER_PRE_CLI_REJECTED, process_started=False,
        boundary=boundary, reason=reason if _REASON.fullmatch(reason) else 'WORKER_BOUNDARY_ERROR',
        attempt_id=attempt_id, **{k:frame[k] for k in fields})


def _pre_cli_binding(scope, attempt):
    return dict(classification=WORKER_PRE_CLI_REJECTED, slot_id=scope['slot_id'],
        attempt_id=attempt['attempt_id'], ordinal=attempt['ordinal'], stage=scope['stage'],
        subjects=list(scope['subjects']), payload_sha256=scope['payload_sha256'],
        prompt_sha256=attempt['prompt_sha256'], schema_sha256=attempt['schema_sha256'],
        local_worker_reaped=True, cli_started=False, completed_model_output=False, timeout=False,
        remote_completion_and_billing='UNOBSERVED', automatic_retry=False)


def pre_cli_failure_proof(directory, *, scope, attempt, observation):
    from app.services.official_transport_input_preflight import PREFLIGHT_REJECT_EXIT

    try:
        directory = Path(directory)
        if directory.name != attempt['attempt_id']:
            return None
        raw = {name: _read(directory/name) for name in _PRE_CLI_FILES}
        auth, receipt, exited, observed = (json.loads(raw[name]) for name in _PRE_CLI_FILES)
        boundary, reason = receipt['boundary'], receipt['reason']
        if (boundary not in _PRE_CLI_BOUNDARIES or not _REASON.fullmatch(reason)
                or receipt != dict(status='FAIL', error_code=WORKER_PRE_CLI_REJECTED, process_started=False,
                    boundary=boundary, reason=reason, attempt_id=attempt['attempt_id'],
                    authorization_sha256=sha256(raw['production-authorization.json']).hexdigest(),
                    **{k:attempt[k] for k in ('prompt_sha256', 'schema_sha256')})
                or auth.get('quality_comparison') is not True or auth.get('attempt') != attempt
                or auth.get('slot_scope') != scope
                or observed != observation or observed.get('invocation') != attempt['attempt_id']
                or any(observed.get(k) != attempt[k] for k in ('prompt_sha256', 'schema_sha256'))
                or observed.get('attempt') != attempt['ordinal'] or observed.get('stage') != scope['stage']
                or observed.get('subjects') != scope['subjects']
                or observed.get('request_sha256') != scope['payload_sha256']
                or observed.get('worker_dispatched') is not True or observed.get('worker_reaped') is not True
                or observed.get('worker_returncode') != PREFLIGHT_REJECT_EXIT
                or observed.get('worker_group_reaped') is not True or observed.get('cli_started') is not False
                or observed.get('timeout_layer') is not None or observed.get('cli_returncode') is not None
                or observed.get('execution_integrity') != 'CONFIRMED'
                or observed.get('remote_completion_and_billing') != 'UNOBSERVED'
                or observed.get('raw_bytes') != 0 or observed.get('raw_sha256') != _EMPTY_SHA
                or exited.get('status') != 'WORKER_EXITED' or exited.get('child_reaped') is not True
                or exited.get('worker_group_reaped') is not True or exited.get('execution_integrity') != 'CONFIRMED'
                or exited.get('returncode') != PREFLIGHT_REJECT_EXIT
                or exited.get('raw_bytes') != 0 or exited.get('raw_sha256') != _EMPTY_SHA
                or any((directory/name).exists() or (directory/name).is_symlink()
                       for name in ('events.jsonl', 'events.jsonl.stderr', 'market-cli-dispatch.json',
                                    'market-cli-exit.json', 'raw-output.json', 'raw-output.json.invocation',
                                    'runtime-state'))):
            return None
        return dict(_pre_cli_binding(scope, attempt), boundary=boundary, reason=reason,
            evidence_sha256={name: sha256(body).hexdigest() for name, body in raw.items()})
    except (OSError, ValueError, KeyError, TypeError, UnicodeError):
        return None


def validate_local_model_failure(proof, scope, attempt):
    if proof.get('classification') != WORKER_PRE_CLI_REJECTED:
        return validate_usage_limit_proof(proof, scope, attempt)
    expected = _pre_cli_binding(scope, attempt)
    evidence = proof.get('evidence_sha256', {})
    if (set(proof) != set(expected) | {'boundary', 'reason', 'evidence_sha256'}
            or any(proof.get(k) != v for k, v in expected.items())
            or proof.get('boundary') not in _PRE_CLI_BOUNDARIES
            or not isinstance(proof.get('reason'), str) or not _REASON.fullmatch(proof['reason'])
            or not isinstance(evidence, dict) or set(evidence) != set(_PRE_CLI_FILES)
            or any(not isinstance(v, str) or not _SHA.fullmatch(v) for v in evidence.values())):
        raise ValueError('qc_pre_cli_failure_binding')
