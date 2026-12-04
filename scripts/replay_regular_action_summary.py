"""Replay only a dated regular Summary from a preserved NO_SEND cycle."""
from argparse import ArgumentParser
from hashlib import sha256
from pathlib import Path

from app.services.monitoring_summary import summary_message, telegram_message_parts, verify_summary_message
from app.services.preopen_roster import roster_projection
from app.services.regular_summary_presentation import (
    REGULAR_ACTION_SUMMARY, REGULAR_ACTION_SUMMARIES, project_regular_summary,
)
from app.services.research_no_send_run import PARTIAL, TERMINAL
from app.services.research_request_storage import load_stage_request
from app.services.unified_run_artifacts import durable_json, load_json
from app.services.unified_snapshot_contract import digest
from scripts.m12ds_r4_r4_schemas import normalize_decision


def _rows(inputs, stage, key):
    return {ticker: item for batch in inputs[stage]['output']['rows'] for ticker, item in batch['output'][key].items()}


def _redacted_request(cycle, review_root, receipt, binding):
    """Read exact response hashes when the review package redacted an input snapshot."""
    from app.services.research_artifact_budget import plain_path

    path = plain_path(cycle / 'render' / 'request.json')
    record = load_json(path)
    header = record['header']
    snapshot_pin = header['snapshot_sha256']
    relative = f'snapshots/{snapshot_pin}.json'
    if (sha256(path.read_bytes()).hexdigest() != receipt['storage_record_sha256']
            or record['logical_request_sha256'] != receipt['logical_request_sha256']
            or record['snapshot_ref'] != relative or header['stage'] != 'RENDER'
            or header['run_id'] != binding['run_id']):
        raise ValueError('regular_summary_redacted_request_pin_changed')
    snapshot_path = plain_path(cycle / relative)
    review_root = plain_path(review_root)
    redactions = load_json(review_root / 'review' / 'RAW_PACKAGE_SCOPE.json')['redacted']
    redacted = redactions[snapshot_path.relative_to(review_root).as_posix()]
    if (sha256(snapshot_path.read_bytes()).hexdigest() != redacted['packaged_sha256']
            or not redacted['original_sha256'] or set(redacted['reasons']) != {'credential_query'}):
        raise ValueError('regular_summary_redacted_snapshot_file_changed')
    snapshot = load_json(snapshot_path)
    if (snapshot['child_binding'] != binding
            or snapshot['collection']['monitoring_input']['source_generation_id'] != binding['source_generation']):
        raise ValueError('regular_summary_redacted_child_scope_changed')
    inputs = {}
    if set(record['upstream']) != {'MARKET', 'CORE', 'A', 'B', 'B2', 'VALIDATE'}:
        raise ValueError('regular_summary_redacted_upstream_scope_changed')
    for stage, endpoint in record['upstream'].items():
        expected = f'{stage.lower()}/response.json'
        if endpoint['ref'] != expected:
            raise ValueError('regular_summary_redacted_stage_path_changed')
        path = plain_path(cycle / expected)
        response = load_json(path)
        if (sha256(path.read_bytes()).hexdigest() != endpoint['sha256'] or response['stage'] != stage
                or response['run_id'] != binding['run_id'] or response['generation_id'] != binding['run_id']
                or response['status'] != 'PASS' or response['snapshot_sha256'] != snapshot_pin or response['errors']):
            raise ValueError('regular_summary_redacted_stage_pin_changed')
        inputs[stage] = response
    return dict(**header, snapshot=snapshot, inputs=inputs)


def replay(cycle, *, review_root=None, presentation_version=REGULAR_ACTION_SUMMARY):
    terminal = load_json(cycle / 'terminal.json')
    originals = terminal['messages']
    if (terminal['status'] not in {PARTIAL, TERMINAL} or terminal['normal_messages_sent'] is not False
            or terminal['failure_notifications_sent'] is not False or digest(originals) != terminal['messages_sha256']):
        raise ValueError('regular_summary_replay_requires_preserved_no_send')
    binding = terminal['child_binding']
    market, generation = binding['market'], binding['run_id']
    subjects, omitted = binding['message_ids'][2:], terminal.get('unissued', {})
    render_receipt, = (item for item in terminal['stage_receipts'] if item['stage'] == 'RENDER' and item['status'] == 'PASS')
    if review_root is not None:
        request = _redacted_request(cycle, review_root, render_receipt, binding)
    else:
        request = load_stage_request(cycle / 'render' / 'request.json',
            expected_logical_sha256=render_receipt['logical_request_sha256'],
            expected_storage_sha256=render_receipt['storage_record_sha256'])
    if request['snapshot']['child_binding'] != binding:
        raise ValueError('regular_summary_replay_child_binding_changed')
    old = originals[1]
    completed = old['summary_binding']['completed']
    verify_summary_message(messages=originals, market=market, subjects=subjects, omitted=omitted,
        expected_cutoff=binding['cutoff'], expected_generation=generation, expected_completed=completed,
        expected_presentation=binding.get('summary_presentation_version'))
    market_row, = request['inputs']['MARKET']['output']['rows']
    roster = roster_projection(request['snapshot'], request['snapshot_sha256'])
    if terminal.get('preopen_roster', roster if review_root is None else None) != roster:
        raise ValueError('regular_summary_replay_roster_changed')
    context = project_regular_summary(market=market, generation=generation, subjects=subjects, roster=roster,
        market_decision=market_row['output'], cores=_rows(request['inputs'], 'CORE', 'cores'),
        decisions={key: normalize_decision(value) for key, value in _rows(request['inputs'], 'B', 'decisions').items()},
        b2_rows=request['inputs']['B2']['output']['rows'], presentation_version=presentation_version)
    new = summary_message(market=market, generation=generation, subjects=subjects, messages=originals[2:],
        omitted=omitted, completed=completed, cutoff=binding['cutoff'], market_message=originals[0],
        presentation_version=presentation_version, regular_context=context)
    new.update(NO_SEND=True, snapshot_sha256=old['snapshot_sha256'], telegram_parts=telegram_message_parts(new))
    messages = [originals[0], new, *originals[2:]]
    verify_summary_message(messages=messages, market=market, subjects=subjects, omitted=omitted,
        expected_cutoff=binding['cutoff'], expected_generation=generation, expected_completed=completed,
        expected_presentation=presentation_version)
    scope = originals[:1] + originals[2:]
    if digest(scope) != digest(messages[:1] + messages[2:]):
        raise ValueError('regular_summary_replay_changed_market_or_detail')
    for message in scope:
        if message['telegram_parts'] != telegram_message_parts(message):
            raise ValueError('regular_summary_replay_changed_detail_partition')
    rows = new['summary_binding']['rows']
    proof = dict(market=market, completed=completed, generation=generation, NO_SEND=True, model_invocations=0,
        input_scope=('REDACTED_SNAPSHOT_WITH_EXACT_RESPONSE_PINS' if review_root else 'EXACT_LOGICAL_REQUEST'),
        complete=sum(row['status'] == 'COMPLETE' for row in rows), subjects=subjects, omitted=omitted,
        before_summary_sha256=old['content_sha256'], after_summary_sha256=new['content_sha256'],
        unchanged_market_and_details_sha256=digest(scope),
        unchanged_detail_part_hashes={m['message_id']: digest(m['telegram_parts']) for m in scope},
        after_parts_utf16=[len(part.encode('utf-16-le')) // 2 for part in new['telegram_parts']],
        presentation_binding_sha256=new['plan_sha256'], source_snapshot_sha256=request['snapshot_sha256'],
        accepted_statuses={r['ticker']: {k: r[k] for k in ('status', 'overall', 'holder', 'economic', 'action_class') if k in r}
                           for r in rows})
    return old, new, proof


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('cycle', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--review-root', type=Path, help='Review package root for its documented credential-query redaction')
    parser.add_argument('--presentation-version', choices=sorted(REGULAR_ACTION_SUMMARIES),
                        default=REGULAR_ACTION_SUMMARY)
    args = parser.parse_args()
    old, new, proof = replay(args.cycle, review_root=args.review_root, presentation_version=args.presentation_version)
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / 'before.txt').write_text(old['text'] + '\n', encoding='utf-8')
    (args.output / 'after.txt').write_text(new['text'] + '\n', encoding='utf-8')
    durable_json(args.output / 'receipt.json', proof)


if __name__ == '__main__':
    main()
