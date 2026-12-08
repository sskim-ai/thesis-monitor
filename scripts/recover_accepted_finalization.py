"""Recover already accepted messages into a separate, strictly NO_SEND review.

Read original unredacted artifacts. Never run Source/models, update the original
terminal, publish a research result, write a monitoring DB or send a message.
"""
from argparse import ArgumentParser
from hashlib import sha256
from pathlib import Path
import re
import sys
from types import SimpleNamespace

from app.services.accepted_calibration_message_service import AcceptedCalibrationRenderError
from app.services.monitoring_summary import summary_message, telegram_message_parts, verify_summary_message
from app.services.new_buyer_request_owner import semantic_input
from app.services.preopen_roster import roster_projection
from app.services.production_b2_execution import parse_authorization, verify_accepted_artifact
from app.services.production_message_renderer import finish_stock_message, market_message
from app.services.regular_summary_presentation import REGULAR_ACTION_SUMMARIES, project_regular_summary
from app.services.research_artifact_budget import plain_path
from app.services.research_request_storage import load_stage_request
from app.services.stock_render_context import _stage_response, legacy_render_context
from app.services.unified_run_artifacts import durable_bytes, durable_json, load_json
from app.services.unified_snapshot_contract import digest
from app.services.vnext_execution_profile import SOL_HIGH_V1, profile_from_contract
from scripts.m12ds_r4_r4_schemas import normalize_decision

CONTRACT = 'accepted-finalization-recovery-no-send-v1'
MODEL_STAGES = ('MARKET', 'CORE', 'A', 'B', 'B2')


def _error(exc):
    row = {'type': type(exc).__name__}
    label = str(exc).split(':', 1)[0]
    if re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,95}', label):
        row['code'] = label
    if isinstance(exc, AcceptedCalibrationRenderError):
        row.update(code=exc.code, diagnostics=exc.diagnostics)
    return row


def _validate_request_receipt(terminal):
    receipts = [row for row in terminal.get('stage_receipts', ()) if row.get('stage') == 'VALIDATE']
    if (len(receipts) != 1 or receipts[0].get('status') != 'INTENT'
            or any(not isinstance(receipts[0].get(key), str)
                   or re.fullmatch(r'[a-f0-9]{64}', receipts[0][key]) is None
                   for key in ('logical_request_sha256', 'storage_record_sha256'))):
        raise ValueError('recovery_original_validate_intent_required')
    return receipts[0]


def _verify_terminal(root, expected_terminal_sha256):
    raw = plain_path(root/'terminal.json').read_bytes()
    if sha256(raw).hexdigest() != expected_terminal_sha256:
        raise ValueError('recovery_original_terminal_hash_changed')
    terminal = load_json(root/'terminal.json')
    if (terminal.get('status') != 'FAILED_NO_SEND'
            or terminal.get('normal_messages_sent') is not False
            or terminal.get('failure_notifications_sent') is not False
            or (terminal.get('first_failure') or {}).get('stage') != 'VALIDATE'
            or terminal.get('messages')):
        raise ValueError('recovery_requires_failed_validate_no_send')
    receipts = terminal.get('stage_receipts', ())
    if ([r['stage'] for r in receipts if r.get('status') == 'PASS'] != list(MODEL_STAGES)
            or any(r.get('status') == 'PASS' and r['stage'] in {'VALIDATE', 'RENDER'} for r in receipts)):
        raise ValueError('recovery_requires_all_original_model_stages_accepted')
    _validate_request_receipt(terminal)
    return terminal


def _original_inputs(root, terminal):
    # This existing loader checks exact byte/logical hashes, scope and paths.
    # Redacted handoff copies are deliberately rejected, never re-signed here.
    receipt = _validate_request_receipt(terminal)
    request = load_stage_request(root/'validate'/'request.json',
        expected_logical_sha256=receipt['logical_request_sha256'],
        expected_storage_sha256=receipt['storage_record_sha256'])
    snapshot = request['snapshot']
    binding = terminal['child_binding']
    if (request['stage'] != 'VALIDATE' or request['run_id'] != root.name
            or snapshot['child_binding'] != binding
            or request['run_id'] != binding['run_id']):
        raise ValueError('recovery_original_scope_changed')
    for stage in MODEL_STAGES:
        if _stage_response(root, terminal, stage, request['snapshot_sha256']) != request['inputs'][stage]:
            raise ValueError('recovery_original_stage_changed')
    b2 = request['inputs']['B2']['output']
    subjects = snapshot['collection']['production_envelope']['subjects']
    if (not subjects or any(not isinstance(t, str) or Path(t).name != t or t in {'.', '..'} for t in subjects)
            or b2.get('unissued') or b2.get('limitation_decisions') or len(set(subjects)) != len(subjects)
            or set(b2['rows']) != set(subjects)):
        raise ValueError('recovery_requires_complete_accepted_b2_cohort')
    return request


def _stock(root, request, terminal, ticker, *, private_transport=None):
    collection = request['snapshot']['collection']
    binding = terminal['child_binding']
    directory = plain_path(root/'b2'/ticker)
    if Path(ticker).name != ticker or ticker in {'.', '..'}:
        raise ValueError('recovery_invalid_ticker_path')
    row = request['inputs']['B2']['output']['rows'][ticker]
    profile = profile_from_contract(row['authorization'].get('execution_profile', SOL_HIGH_V1.contract))
    auth = parse_authorization(row['authorization'], execution_profile=profile)
    result = row['result']
    b2_request = verify_accepted_artifact(directory, result, row['authorization'], archived=True)
    if (auth.ticker != ticker or auth.generation_id != binding['run_id']
            or auth.source_generation_id != binding['source_generation']):
        raise ValueError('recovery_original_b2_scope_changed')
    prepared = legacy_render_context(root, snapshot=request['snapshot'], terminal=terminal,
        ticker=ticker, request=b2_request, authorization=auth, archived=True,
        failed_validate_snapshot_sha256=request['snapshot_sha256'])
    private = semantic_input(b2_request).get('personal_holder_context')
    holder = None
    if private is not None:
        if private_transport is None or binding.get('include_summary') or len(collection['production_envelope']['subjects']) != 1:
            raise ValueError('recovery_original_private_holder_transport_required')
        projection = private_transport.get('holder_context')
        stock = private_transport.get('stock_reference')
        if projection is None or digest(projection) != private['projection_sha256']:
            raise ValueError('recovery_original_private_holder_projection_changed')
        holder = (projection, stock)
    message = finish_stock_message(prepared, b2_request, auth, result,
        include_summary=binding.get('include_summary') is True,
        **({'private_holder': holder} if holder is not None else {}))
    return dict(message, snapshot_sha256=request['snapshot_sha256'], NO_SEND=True)


def _market(request):
    source = request['snapshot']['collection']['monitoring_input']
    market = request['snapshot']['child_binding']['market']
    row, = request['inputs']['MARKET']['output']['rows']
    session = SimpleNamespace(market=market, projected=source['markets'],
        markets={market: row['output']}, fresh_stocks=source['stocks'],
        gen=request['run_id'])
    include_summary = request['snapshot']['child_binding'].get('include_summary') is True
    if market == 'kr' and include_summary:
        raise ValueError('recovery_regular_kr_retained_display_options_not_supplied')
    return dict(market_message(session, allow_partition=include_summary, include_preopen=include_summary),
        snapshot_sha256=request['snapshot_sha256'], NO_SEND=True)


def _summary(request, messages, subjects):
    binding = request['snapshot']['child_binding']
    market = binding['market']
    source = request['snapshot']['collection']['monitoring_input']
    completed = source['markets'][market]['packet']['market_context']['session']['latest_completed_regular_session_date']
    presentation = binding.get('summary_presentation_version')
    context = None
    if presentation in REGULAR_ACTION_SUMMARIES:
        def rows(stage, key):
            return {t: value for batch in request['inputs'][stage]['output']['rows']
                    for t, value in batch['output'][key].items()}
        market_row, = request['inputs']['MARKET']['output']['rows']
        context = project_regular_summary(market=market, generation=request['run_id'], subjects=subjects,
            roster=roster_projection(request['snapshot'], request['snapshot_sha256']),
            market_decision=market_row['output'], cores=rows('CORE', 'cores'),
            decisions={t: normalize_decision(value) for t, value in rows('B', 'decisions').items()},
            b2_rows=request['inputs']['B2']['output']['rows'], presentation_version=presentation)
    value = summary_message(market=market, generation=request['run_id'], subjects=subjects,
        messages=messages[1:], omitted={}, completed=completed, cutoff=binding['cutoff'],
        market_message=messages[0], presentation_version=presentation, regular_context=context)
    return dict(value, snapshot_sha256=request['snapshot_sha256'], NO_SEND=True)


def recover(root, output, *, expected_terminal_sha256, holder_transport=None):
    root, output = plain_path(Path(root)), plain_path(Path(output))
    if output.is_relative_to(root) or root.is_relative_to(output) or output.exists():
        raise ValueError('recovery_fresh_external_output_directory_required')
    terminal = _verify_terminal(root, expected_terminal_sha256)
    request = _original_inputs(root, terminal)
    transport = load_json(plain_path(Path(holder_transport))) if holder_transport is not None else None
    subjects = request['snapshot']['collection']['production_envelope']['subjects']
    binding = terminal['child_binding']
    output.mkdir(parents=True, mode=0o700)
    messages, failures, rows = [], [], []
    try:
        messages.append(_market(request))
    except Exception as exc:
        failures.append(dict(message_id='MARKET_'+binding['market'].upper(), **_error(exc)))
    for ticker in subjects:
        try:
            message = _stock(root, request, terminal, ticker, private_transport=transport)
            durable_json(output/'subjects'/(ticker+'.json'), message, exclusive=True)
            durable_bytes(output/'subjects'/(ticker+'.txt'), (message['text']+'\n').encode(), exclusive=True)
            # A failed artifact write is not a recovered subject. A partially
            # written file is review evidence only unless progress says RENDERED_NO_SEND.
            messages.append(message)
            row = dict(ticker=ticker, status='RENDERED_NO_SEND', content_sha256=digest(message))
        except Exception as exc:
            failure = dict(message_id=ticker, **_error(exc))
            failures.append(failure)
            row = dict(ticker=ticker, status='FAILED', error=failure)
        rows.append(row)
        durable_json(output/'progress'/(ticker+'.json'), row, exclusive=True)
    if not failures and binding.get('include_summary') is True:
        try:
            candidate = [dict(message) for message in messages]
            candidate.insert(1, _summary(request, candidate, subjects))
            for message in candidate:
                message['telegram_parts'] = telegram_message_parts(message)
            source = request['snapshot']['collection']['monitoring_input']
            completed = source['markets'][binding['market']]['packet']['market_context']['session']['latest_completed_regular_session_date']
            verify_summary_message(messages=candidate, market=binding['market'], subjects=subjects, omitted={},
                expected_cutoff=binding['cutoff'], expected_generation=binding['run_id'],
                expected_completed=completed, expected_presentation=binding.get('summary_presentation_version'))
            messages = candidate
        except Exception as exc:
            failures.append(dict(message_id='SUMMARY_'+binding['market'].upper(), **_error(exc)))
    if not failures and [m['message_id'] for m in messages] != binding['message_ids']:
        failures.append({'message_id': 'COHORT', 'code': 'recovery_final_message_coverage_changed'})
    if sha256(plain_path(root/'terminal.json').read_bytes()).hexdigest() != expected_terminal_sha256:
        raise ValueError('recovery_original_terminal_changed_during_read')
    receipt = dict(contract=CONTRACT, status='RECOVERY_INCOMPLETE_NO_SEND' if failures else 'RECOVERED_MESSAGES_NO_SEND',
        original_run_id=binding['run_id'], original_terminal_sha256=expected_terminal_sha256,
        original_terminal_status=terminal['status'], snapshot_sha256=request['snapshot_sha256'],
        validate_request_sha256=digest(request), messages=messages, messages_sha256=digest(messages),
        subjects=rows, failures=failures, original_artifacts_changed=False, original_status_changed=False,
        financial_http=0, model_calls=0, operating_db_writes=0, normal_messages_sent=False,
        failure_notifications_sent=False, monitoring_registration=False, NO_SEND=True,
        publication_status='SEPARATE_EXPLICIT_RECONCILIATION_REQUIRED')
    durable_json(output/'recovery.json', receipt, exclusive=True)
    return receipt


def _offline_audit(event, args):
    if event.startswith(('socket.', 'subprocess.', 'sqlite3.connect', 'os.system', 'os.posix_spawn')):
        raise RuntimeError('recovery_external_io_forbidden')


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('consumer_dir', type=Path)
    parser.add_argument('output_dir', type=Path)
    parser.add_argument('--expected-terminal-sha256', required=True)
    parser.add_argument('--holder-transport', type=Path,
        help='Original unredacted COMMON_TRANSPORT.json, required when B2 consumed private holder context')
    args = parser.parse_args()
    sys.dont_write_bytecode = True
    sys.addaudithook(_offline_audit)
    receipt = recover(args.consumer_dir, args.output_dir,
        expected_terminal_sha256=args.expected_terminal_sha256, holder_transport=args.holder_transport)
    print(receipt['status'])
    raise SystemExit(0 if receipt['status'] == 'RECOVERED_MESSAGES_NO_SEND' else 2)


if __name__ == '__main__':
    main()
