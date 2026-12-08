"""Private, explicitly published review of a failed finalization; never an accepted generation.

The operator supplies the exact locally recovered receipt (not a chat attachment).
The existing recovery tool is responsible for semantic rendering validation. This
reader verifies custody/lineage, not a new VALIDATE or acceptance decision.
"""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat

from app.services.research_artifact_budget import plain_path
from app.services.unified_run_artifacts import durable_bytes
from app.services.unified_snapshot_contract import encoded, digest

CONTRACT = 'tm-recovered-research-review-v1'
RECOVERY_CONTRACT = 'accepted-finalization-recovery-no-send-v1'
REFERENCE = re.compile(r'MODEL_RECOVERED_[A-F0-9]{20}')
JOB_REFERENCE = re.compile(r'MODEL_JOB_[A-F0-9]{20}')
REQUEST_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}')
TICKER = re.compile(r'(?:[0-9]{6}|[A-Z][A-Z.\-]{0,11})')
SHA = re.compile(r'[a-f0-9]{64}')
STAGES = ('MARKET', 'CORE', 'A', 'B', 'B2')
STORE = 'recovered-results'
LIMIT = 2 * 1024**2


def _require(condition, code):
    if not condition:
        raise ValueError(code)


def _hash(raw):
    return sha256(raw).hexdigest()


def _directory(path):
    path = plain_path(path)
    info = path.stat()
    _require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
             and not info.st_mode & 0o077, 'recovery_private_directory_required')
    return path


def _private_bytes(path):
    with os.fdopen(os.open(plain_path(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
        info = os.fstat(f.fileno())
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                 and info.st_nlink == 1 and not info.st_mode & 0o077
                 and 0 < info.st_size <= LIMIT, 'recovery_private_file_required')
        raw = f.read(LIMIT + 1)
    _require(0 < len(raw) <= LIMIT, 'recovery_file_capacity')
    return raw


def _object(raw):
    value = json.loads(raw)
    _require(isinstance(value, dict), 'recovery_object_required')
    return value


def _receipt(recovery, *, ticker, market, cycle, snapshot):
    _require(recovery.get('contract') == RECOVERY_CONTRACT
             and recovery.get('status') == 'RECOVERED_MESSAGES_NO_SEND'
             and recovery.get('publication_status') == 'SEPARATE_EXPLICIT_RECONCILIATION_REQUIRED'
             and recovery.get('original_terminal_status') == 'FAILED_NO_SEND'
             and recovery.get('original_run_id') == cycle
             and recovery.get('snapshot_sha256') == snapshot
             and recovery.get('NO_SEND') is True and recovery.get('failures') == [],
             'recovery_complete_review_required')
    _require(all(recovery.get(key) is False for key in (
        'original_artifacts_changed', 'original_status_changed', 'normal_messages_sent',
        'failure_notifications_sent', 'monitoring_registration')) and all(
        type(recovery.get(key)) is int and recovery[key] == 0 for key in (
            'financial_http', 'model_calls', 'operating_db_writes')), 'recovery_no_send_accounting_required')
    messages = recovery['messages']
    _require(isinstance(messages, list) and [row['message_id'] for row in messages] == [
        'MARKET_' + market.upper(), ticker] and all(
            row.get('generation_id') == cycle and row.get('snapshot_sha256') == snapshot
            and row.get('NO_SEND') is True and isinstance(row.get('text'), str)
            and row['text'].strip() and 'summary_row' not in row for row in messages)
             and digest(messages) == recovery.get('messages_sha256'), 'recovery_messages_binding_changed')
    stock = messages[1]
    _require(stock.get('status') == 'PASS' and stock.get('content_sha256') == digest(stock['text'])
             and recovery.get('subjects') == [dict(ticker=ticker, status='RENDERED_NO_SEND',
                                                  content_sha256=digest(stock))],
             'recovery_stock_message_binding_changed')
    return stock


def _origin(root, request_id, recovery):
    """Recheck the local failed job and its original stage receipts. No catalog writes."""
    _require(isinstance(request_id, str) and REQUEST_ID.fullmatch(request_id), 'recovery_request_id_invalid')
    pins = {}

    def read(relative):
        raw = _private_bytes(root / relative)
        pins[relative] = _hash(raw)
        return _object(raw)

    record = read('requests/' + request_id + '.json')
    state = read('states/' + request_id + '.json')
    selection, execution = record['selection'], record['execution']
    ticker, market, exchange = (selection[key] for key in ('ticker', 'market', 'exchange'))
    reference = execution['run_id']
    _require(TICKER.fullmatch(ticker) and market in ('KR', 'US') and JOB_REFERENCE.fullmatch(reference)
             and 'monitoring_registration' not in record and selection['request_id'] == request_id
             and execution.get('engine_version') == 'TM_CANONICAL_EXACT_RESEARCH_V1'
             and record['public']['research_reference'] == reference
             and state.get('research_reference') == reference and state.get('status') == 'FAILED'
             and state.get('NO_SEND') is True and all(state.get(k) == selection[k] for k in (
                 'request_id', 'ticker', 'market', 'exchange')),
             'recovery_original_failed_job_required')
    prefix = 'runs/' + reference + '/'
    parent = read(prefix + 'RESULT.json')
    transport = read(prefix + 'COMMON_TRANSPORT.json')
    common = read(prefix + 'common/RESULT.json')
    plan = read(prefix + 'PLAN.json')
    scope = transport['request_scope']
    _require(transport.get('contract') == 'tm-exact-research-request-v1'
             and common.get('contract') == 'tm-exact-research-result-v1'
             and common.get('status') == parent.get('status') == 'PARTIAL'
             and common.get('NO_SEND') is parent.get('NO_SEND') is True
             and parent.get('monitoring_registration') == 'NOT_EXECUTED'
             and parent.get('ticker') == ticker and parent.get('engine_version') == execution['engine_version']
             and parent.get('common_terminal_sha256') == pins[prefix + 'common/RESULT.json']
             and parent.get('plan') == plan
             and digest(plan) == parent.get('plan_sha256') == state.get('admitted_plan_sha256') == transport.get('approval_plan_sha256')
             and all(common.get(key) == transport.get(key) for key in (
                 'request_scope', 'approval_plan_sha256', 'request_sha256', 'configuration_sha256'))
             and scope['run_id'] == reference and scope['request_id'] == request_id
             and scope['ticker'] == ticker and scope['market'] == market.lower() and scope['exchange'] == exchange
             and all(scope[k] == execution[k] for k in ('request_id', 'run_id', 'ticker', 'market', 'exchange', 'analysis_as_of'))
             and record['analysis_as_of'] == scope['analysis_as_of']
             and parent.get('missing') == common.get('missing')
             and state.get('missing') == ['PARTIAL', *common['missing']]
             and type(common['accounting']['model_invocations']) is int
             and common['accounting']['model_invocations'] >= len(STAGES)
             and parent.get('model_invocations') == common['accounting']['model_invocations']
             and parent.get('financial_http') == common['accounting']['financial_http'],
             'recovery_original_result_binding_changed')
    # Common Source derives this identifier from the original request + job ID.
    cycle = 'mcp-' + digest((request_id, reference))[:36] + '-analysis'
    child = prefix + 'common/unified-snapshot-runs/' + cycle + '/'
    terminal = read(child + 'terminal.json')
    binding = terminal['child_binding']
    failure = terminal.get('first_failure') or {}
    _require(terminal.get('status') == 'FAILED_NO_SEND' and not terminal.get('messages')
             and terminal.get('normal_messages_sent') is terminal.get('failure_notifications_sent') is False
             and failure.get('stage') == 'VALIDATE' and failure.get('code') in common['missing']
             and binding['run_id'] == cycle and binding['market'] == market.lower()
             and binding['message_ids'] == ['MARKET_' + market, ticker] and not binding.get('include_summary')
             and recovery.get('original_terminal_sha256') == pins[child + 'terminal.json'],
             'recovery_original_validate_failure_required')
    # Historical partial common results did not independently pin terminal bytes.
    # This is explicitly disclosed; an operator review is NOT canonical acceptance.
    independent = common.get('terminal_file')
    if independent is not None:
        _require(independent == dict(path='unified-snapshot-runs/' + cycle + '/terminal.json',
                                     sha256=pins[child + 'terminal.json']), 'recovery_terminal_pin_changed')
    receipts = terminal['stage_receipts']
    _require([row['stage'] for row in receipts if row['status'] == 'PASS'] == list(STAGES),
             'recovery_requires_all_model_stages_accepted')
    validate, = [row for row in receipts if row['stage'] == 'VALIDATE']
    _require(validate['status'] == 'INTENT' and validate['logical_request_sha256'] == recovery['validate_request_sha256'],
             'recovery_validate_intent_changed')
    request = read(child + 'validate/request.json')
    _require(pins[child + 'validate/request.json'] == validate['storage_record_sha256'],
             'recovery_validate_storage_changed')
    if request.get('storage_contract') == 'prepared-research-request-reference-v1':
        header = request['header']
        _require(request['logical_request_sha256'] == validate['logical_request_sha256']
                 and set(request['upstream']) == set(STAGES), 'recovery_validate_request_changed')
    else:
        header = request
        _require(digest(request) == validate['logical_request_sha256'] and set(request['inputs']) == set(STAGES),
                 'recovery_validate_request_changed')
    snapshot = header['snapshot_sha256']
    _require(header['run_id'] == cycle and header['stage'] == 'VALIDATE' and SHA.fullmatch(snapshot),
             'recovery_validate_scope_changed')
    responses = {}
    for row in receipts:
        stage = row['stage']
        if row['status'] != 'PASS':
            continue
        relative = stage.lower() + '/response.json'
        response = read(child + relative)
        _require(response['stage'] == stage and response['run_id'] == cycle
                 and response['snapshot_sha256'] == snapshot and response['status'] == 'PASS'
                 and digest(response) == row['response_sha256'], 'recovery_original_stage_changed')
        if 'upstream' in request:
            _require(request['upstream'][stage] == dict(ref=relative, sha256=pins[child + relative]),
                     'recovery_validate_upstream_changed')
        else:
            _require(request['inputs'][stage] == response, 'recovery_validate_upstream_changed')
        responses[stage] = response
    stock = _receipt(recovery, ticker=ticker, market=market, cycle=cycle, snapshot=snapshot)
    b2 = responses['B2']['output']
    _require(set(b2['rows']) == {ticker} and not b2.get('unissued') and not b2.get('limitation_decisions'),
             'recovery_complete_single_subject_required')
    result = b2['rows'][ticker]['result']
    projection = transport['holder_context']
    holder = stock.get('personal_holder')
    _require((holder is None) == (projection is None), 'recovery_private_context_coverage_changed')
    if holder is not None:
        context = projection['context']
        pin = context['stock'] or {}
        review = result['output']['new_buyer_shadow']['personal_holder_review']
        proof = holder['adjudication']
        _require(holder['state'] == 'CONSUMED' and holder['ticker'] == ticker
                 and holder['context_sha256'] == projection['sha256'] == scope['context_sha256'] == digest(context)
                 and record['personal_context']['sha256'] == scope['context_sha256']
                 and holder['projection_sha256'] == digest(projection)
                 and holder['canonical_plan_sha256'] == stock['plan_sha256']
                 and holder['canonical_b2_sha256'] == digest(result)
                 and holder['company_text_sha256'] == stock['content_sha256']
                 and proof['output'] == review and proof['review_sha256'] == digest(review)
                 and holder['review'] == review['review']
                 and holder['chart']['receipt_reference'] == pin.get('receipt_reference') == selection.get('stock_receipt_reference')
                 and holder['chart']['handoff_sha256'] == pin.get('handoff_sha256')
                 and holder['chart']['review_evidence_ids'] == pin.get('evidence_ids', [])
                 and holder['chart']['independent_view'] == context['independent_analysis'],
                 'recovery_private_context_binding_changed')
    return dict(request_id=request_id, research_reference=reference, ticker=ticker, market=market,
                exchange=exchange, analysis_as_of=scope['analysis_as_of'], original_status='FAILED',
                terminal_pin_basis=('COMMON_RESULT' if independent is not None else 'OPERATOR_RECOVERY_BYTE_PIN'),
                original_model_stages=list(STAGES), original_artifacts_sha256=pins)


def publish_recovered_review(root, *, request_id, recovery_file, expected_recovery_sha256):
    """Local operator only. Input must be the pinned output of the existing recovery tool."""
    root = _directory(root)
    raw = _private_bytes(Path(recovery_file))
    _require(SHA.fullmatch(expected_recovery_sha256) and _hash(raw) == expected_recovery_sha256,
             'recovery_receipt_byte_pin_changed')
    recovery = _object(raw)
    origin = _origin(root, request_id, recovery)
    envelope = dict(contract=CONTRACT, origin=origin, recovery_sha256=_hash(raw),
                    recovery_json=raw.decode('utf-8'), NO_SEND=True)
    data = encoded(envelope) + b'\n'
    _require(len(data) <= LIMIT, 'recovery_file_capacity')
    reference = 'MODEL_RECOVERED_' + _hash(data)[:20].upper()
    store = plain_path(root / STORE)
    store.mkdir(mode=0o700, exist_ok=True)
    _directory(store)
    path = store / (reference + '.json')
    try:
        durable_bytes(path, data, exclusive=True)
    except FileExistsError:
        _require(_private_bytes(path) == data, 'recovery_reference_conflict')
    return dict(status='RESEARCH_RECOVERY_PUBLISHED', research_reference=reference,
                original_research_reference=origin['research_reference'], ticker=origin['ticker'],
                review_sha256=_hash(data), recovery_sha256=_hash(raw),
                original_status='FAILED', NO_SEND=True)


def read_recovered_review(root, *, ticker, research_reference):
    def unavailable(reason):
        return dict(status='RESEARCH_NOT_READY', ticker=ticker, research_reference=research_reference,
                    missing=[reason], NO_SEND=True, new_model_executed=False,
                    model_executed_during_this_call=False)
    try:
        ticker = ticker.upper()
        _require(TICKER.fullmatch(ticker) and REFERENCE.fullmatch(research_reference), 'recovery_reference_invalid')
        root = _directory(root)
        raw = _private_bytes(_directory(root / STORE) / (research_reference + '.json'))
        _require(research_reference == 'MODEL_RECOVERED_' + _hash(raw)[:20].upper(), 'recovery_review_hash_changed')
        envelope = _object(raw)
        _require(envelope['contract'] == CONTRACT and envelope['NO_SEND'] is True
                 and envelope['origin']['ticker'] == ticker, 'recovery_review_subject_changed')
        recovered_raw = envelope['recovery_json'].encode('utf-8')
        _require(_hash(recovered_raw) == envelope['recovery_sha256'], 'recovery_receipt_byte_pin_changed')
        recovery = _object(recovered_raw)
        origin = _origin(root, envelope['origin']['request_id'], recovery)
        _require(origin == envelope['origin'], 'recovery_original_artifacts_changed')
    except FileNotFoundError:
        return unavailable('RECOVERED_REVIEW_NOT_AVAILABLE')
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return unavailable('RECOVERED_REVIEW_REJECTED')
    holder = recovery['messages'][1].get('personal_holder')
    private = (dict(research_context=dict(sha256=holder['context_sha256'], state='CONSUMED'),
                    stock=holder['chart']) if holder is not None else dict(stock=None))
    return dict(status='RESEARCH_RECOVERY_READY', result_contract=CONTRACT,
                ticker=ticker, research_reference=research_reference,
                original_research_reference=origin['research_reference'], original_request_id=origin['request_id'],
                original_status='FAILED', analysis_as_of=origin['analysis_as_of'],
                publication_scope='PRIVATE_REVIEW_ONLY', monitoring_eligible=False,
                recovery_status=recovery['status'], terminal_pin_basis=origin['terminal_pin_basis'],
                original_model_stages=origin['original_model_stages'],
                recovery_sha256=envelope['recovery_sha256'], review_sha256=_hash(raw),
                rendered=dict(messages=recovery['messages'], messages_sha256=recovery['messages_sha256']),
                model_executed_during_this_call=False, new_model_executed=False,
                actual_holdings='NOT_ACCESSED', monitoring='NOT_ACCESSED', missing=[], NO_SEND=True, **private)
