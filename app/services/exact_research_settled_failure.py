"""Prove that an interrupted local B2 validator has no unfinished external work."""
import json
from pathlib import Path
import re

from app.services.model_invocation_journal import read_invocation_journal, running_slots
from app.services.research_artifact_budget import plain_path
from app.services.research_request_storage import load_stage_request, load_stage_response
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import digest


def _raw(path):
    return plain_path(Path(path)).read_bytes()


def _json(path):
    return json.loads(_raw(path))


def _campaign(raw):
    if not raw.endswith(b'\n'):
        raise ValueError('settlement_torn_campaign')
    rows = [json.loads(line) for line in raw.splitlines()]
    previous, identity = None, rows[0]['identity']
    for index, row in enumerate(rows):
        if ((row['sequence'], row['previous'], row['identity']) != (index, previous, identity)
                or digest({k:v for k,v in row.items() if k != 'sha256'}) != row['sha256']):
            raise ValueError('settlement_campaign_chain')
        previous = row['sha256']
    return rows, identity


def prove_local_b2_failure(directory, terminal, scope):
    """Return only accounting/failure proof; do not resume, accept or publish."""
    root = plain_path(Path(directory))
    failure = terminal['first_failure']
    binding = terminal['child_binding']
    generation = binding['run_id']
    if (not re.fullmatch(r'[A-Za-z0-9_.:-]{1,160}', generation) or generation in ('.', '..')
            or terminal['status'] != 'FAILED_NO_SEND' or terminal.get('messages')
            or terminal['normal_messages_sent'] is not False or terminal['failure_notifications_sent'] is not False
            or failure['stage'] != 'B2' or failure['type'] not in {'ImportError','ModuleNotFoundError'}):
        raise ValueError('settlement_not_local_b2_validator_failure')
    ticker, market = scope['ticker'], scope['market'].lower()
    cycle = root/'unified-snapshot-runs'/generation
    terminal_raw = _raw(cycle/'terminal.json')
    if json.loads(terminal_raw) != terminal or _json(cycle/'first-failure.json') != failure:
        raise ValueError('settlement_failed_terminal_drift')
    raw = _raw(root/'campaign.jsonl')
    rows, identity = _campaign(raw)
    def events(name):
        return [row['value'] for row in rows if row['event'] == name]
    source, = events('SOURCE')
    if (identity['purpose'] != 'EXACT_RESEARCH_NO_SEND' or identity['send'] is not False
            or identity['children'][market]['execution_generation'] != generation
            or identity['children'][market]['subjects'] != [ticker] or 'DB_OPEN' in {r['event'] for r in rows}
            or rows[-1]['event'] != 'STOP' or source['market'] != market or not re.fullmatch('[a-f0-9]{64}',source['sha256'])
            or len(events('MODEL_PLAN')) != 1 or events('MODEL_PLAN')[0]['sha256'] != binding['plan_sha256']):
        raise ValueError('settlement_campaign_scope_mismatch')
    physical = {row['attempt_id']:row for row in events('PHYSICAL_INTENT')}
    if len(physical) != len(events('PHYSICAL_INTENT')):
        raise ValueError('settlement_duplicate_source_attempt')
    dispatch = [r['attempt_id'] for r in events('PHYSICAL_DISPATCH')]
    results = {row['attempt_id']:row for row in events('PHYSICAL_RESULT')}
    if (len(dispatch) != len(events('PHYSICAL_RESULT')) or len(dispatch) != len(set(dispatch))
            or set(dispatch) != physical.keys() or physical.keys() != results.keys()
            or any(row['outcome'] == 'TRANSPORT_UNKNOWN' for row in results.values())):
        raise ValueError('settlement_source_activity_unknown')
    providers = dict(identity['exact_research_limits']['identity_http'])
    for item in physical.values():
        providers[item['provider']] = providers.get(item['provider'],0)+1

    runtime = _json(root/'model-runtime-preflight.json')
    runtime_root, journal = map(lambda k: plain_path(Path(runtime[k])), ('runtime_root','invocation_journal'))
    if (journal != runtime_root/'invocation-ledger'/generation/'events.jsonl'
            or runtime['plan_sha256'] != binding['plan_sha256'] or runtime['NO_SEND'] is not True):
        raise ValueError('settlement_model_runtime_scope')
    journal_raw = _raw(journal)
    journal_identity = json.loads(journal_raw.splitlines()[0])['identity']
    state = read_invocation_journal(journal_raw, journal_identity)
    pending, = running_slots(state,journal_identity.get('b2_retry_policy'))
    if (not state['stopped'] or journal_identity['plan_sha256'] != binding['plan_sha256']
            or state['bound'][pending]['stage'] != 'B2' or state['bound'][pending]['subjects'] != [ticker]):
        raise ValueError('settlement_model_activity_unknown')
    intents = [r for r in events('INTENT') if r['kind'] == 'MODEL']
    if ({r['slot'] for r in intents} != state['used'] or len(intents) != state['physical_calls']
            or not intents or intents[-1]['slot'] != pending or len(intents) > scope['max_model_attempts']):
        raise ValueError('settlement_model_accounting_drift')
    receipts = terminal['stage_receipts']
    if [(r['stage'],r['status']) for r in receipts] != [
            ('MARKET','PASS'),('CORE','PASS'),('A','PASS'),('B','PASS'),('B2','INTENT')]:
        raise ValueError('settlement_stage_receipts_changed')
    for record in receipts[:-1]:
        stage = record['stage'].lower()
        request = load_stage_request(cycle/stage/'request.json', expected_logical_sha256=record['logical_request_sha256'],
            expected_storage_sha256=record['storage_record_sha256'])
        response = load_stage_response(cycle/stage/'response.json', request)
        if (response['status'] != 'PASS' or digest(response) != record['response_sha256']
                or request['snapshot']['child_binding'] != binding
                or digest(request['snapshot']['collection']['monitoring_input']) != binding['consumed_source_sha256']):
            raise ValueError('settlement_upstream_stage_changed')
    expected_attempts = [(slot,a) for slot,values in state['attempts'].items() for a in values]
    if len(expected_attempts) != len(intents):
        raise ValueError('settlement_model_attempt_plan_mismatch')
    proof = {}
    for slot, attempt in expected_attempts:
        run_id = attempt['attempt_id']
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,160}',run_id) or run_id in proof:
            raise ValueError('settlement_model_attempt_scope')
        path = runtime_root/run_id
        auth = _json(path/'production-authorization.json')
        receipt = _json(path/'transport-receipt.json')
        ended = _json(path/'parent-exit.json')
        provider = receipt['transport']
        raw_output = _raw(path/'raw-output.json')
        pin = sha256_bytes(raw_output)
        if (auth['request_id'] != run_id or auth['run_id'] != generation or auth['slot_scope']['slot_id'] != slot
                or auth['stage'] != state['bound'][slot]['stage'] or receipt['status'] != 'PASS'
                or provider['request_id'] != run_id or provider['cli_returncode'] != 0
                or provider['transport_attempts'] != 1 or ended['status'] != 'WORKER_EXITED'
                or ended['returncode'] != 0 or ended['child_reaped'] is not True
                or ended['worker_group_reaped'] is not True or ended['execution_integrity'] != 'CONFIRMED'
                or not 0 < len(raw_output) <= 128*1024 or ended['raw_bytes'] != len(raw_output)
                or ended['raw_sha256'] != pin or provider.get('raw_sha256',pin) != pin
                or (slot == pending and provider.get('raw_sha256') != pin)
                or any(attempt[k] != auth[k] or attempt[k] != provider[k]
                    or sha256_bytes(_raw(path/'approved-input'/filename)) != attempt[k]
                    for k,filename in (('schema_sha256','provider-wire-schema.json'),('prompt_sha256','prompt.txt')))):
            raise ValueError('settlement_model_transport_unproven')
        proof[run_id] = dict(stage=auth['stage'],raw_sha256=pin)
        if slot == pending and _raw(cycle/'b2'/ticker/f"attempt-{attempt['ordinal']}"/'response.raw') != raw_output:
            raise ValueError('settlement_original_b2_response_drift')
    return dict(terminal_sha256=sha256_bytes(terminal_raw),campaign_sha256=sha256_bytes(raw),
        model_journal_sha256=sha256_bytes(journal_raw),model_workers=proof,
        accounting=dict(financial_http=sum(providers.values()),providers=providers,model_invocations=len(intents)),
        disposition='LOCAL_B2_VALIDATOR_FAILED_AFTER_CONFIRMED_TRANSPORT')
