"""Fill DART origins and confirmed timeout subjects in the next offline review package."""
import argparse
import hashlib
import json
from pathlib import Path


def _read(path):
    return json.loads(path.read_bytes())


def dart_origins(root, rows):
    for row in rows:
        if row['status'] != 'RETAINED':
            continue
        artifact = Path(row['path'])
        path = artifact.with_suffix('.receipt.json')
        receipt = _read(root / path)
        origin = receipt['retained_dart_origin']
        if (receipt['artifact'] != artifact.name or receipt['filing'] != row['filing']
                or origin['filing']['ticker'] != row['ticker']
                or origin['filing']['receipt_no'] != row['filing']['receipt_no']
                or origin['raw_sha256'] != receipt['raw_sha256'] or receipt['raw_sha256'] != row['raw_sha256']):
            raise ValueError(f'DART retained receipt differs from index: {path}')
        row['origin'] = f'{path.as_posix()}#/retained_dart_origin'
    return rows


def _attempt_subjects(root, rows, intent, b2_slots):
    """Match the frozen request, even when independent batches have the same ordinal."""
    stage, attempt = intent['stage'], intent['attempt']
    matches = []
    for row in rows:
        if row['ordinal'] != attempt['ordinal']:
            continue
        files = row['request']
        if stage == 'B2':
            if row['slot'] != b2_slots[intent['slot']]:
                continue
            name = files['full_provider_request']
            request = _read(root / name)
            subjects = [request['provider_request']['input']['ticker']]
            if subjects != [row['slot']]:
                raise ValueError(f'B2 ticker differs from frozen slot: {name}')
            request_hash = request['request_sha256']
            pointer = name + '#/provider_request/input/ticker'
        else:
            if hashlib.sha256((root / files['prompt.txt']).read_bytes()).hexdigest() != attempt['prompt_sha256']:
                continue
            name = files['request-receipt.json']
            request = _read(root / name)
            subjects = request['subjects']
            request_hash = request['payload_sha256']
            pointer = name + '#/subjects'
        receipt = _read(root / row['receipt'])
        observation = receipt.get('execution_observation')
        if observation and observation['invocation'] != attempt['attempt_id']:
            continue
        if (receipt['request_sha256'] != request_hash or receipt['ordinal'] != attempt['ordinal']
                or not isinstance(subjects, list) or (stage != 'MARKET' and not subjects)):
            raise ValueError(f'Attempt differs from its request: {name}')
        if observation and observation['subjects'] != subjects:
            raise ValueError(f'Attempt observation differs from its intent: {name}')
        matches.append((row, subjects, pointer))
    if len(matches) != 1:
        raise ValueError(f'Expected one indexed request for {stage} attempt {attempt["attempt_id"]}')
    return matches[0]


def timeout_subjects(root, index, ledger):
    model = [r for r in ledger if r['event'] == 'INTENT' and r['value']['kind'] == 'MODEL']
    confirmed = {r['value']['key'] for r in ledger if r['event'] == 'MODEL_CONFIRMED_TIMEOUT'}
    slots = {r['value']['slot'] for r in model if r['value']['key'] in confirmed}
    b2_slots = next((r['value'].get('b2_retry_binding', {}).get('b2_slots', {})
                     for r in ledger if r['event'] == 'MODEL_PLAN'), {})
    result = {}
    for record in model:
        intent = record['value']
        if intent['slot'] not in slots:
            continue
        stage, ordinal = intent['stage'], intent['attempt']['ordinal']
        row, subjects, pointer = _attempt_subjects(root, index[stage], intent, b2_slots)
        fields = dict(slot_id=intent['slot'], subjects=subjects, subjects_source=pointer)
        row.update(fields)
        result[stage, ordinal, record['recorded_at']] = dict(
            **fields, outcome='CONFIRMED_TIMEOUT' if intent['key'] in confirmed else row['classification'])
    return result


def export_indexes(root, output, verification=None):
    """Read a previously assembled review tree and write only the new package metadata."""
    root, output = root.resolve(), output.resolve()
    if root.is_relative_to(output) or output.is_relative_to(root):
        raise ValueError('Use a separate output directory for the review indexes')
    dart = dart_origins(root, _read(root / 'review/DART_INDEX.json'))
    models = _read(root / 'review/MODEL_ARTIFACT_INDEX.json')
    with (root / 'campaign.jsonl').open() as ledger:
        events = [json.loads(line) for line in ledger]
    timeouts = timeout_subjects(root, models, events)
    files = {'review/DART_INDEX.json': dart, 'review/MODEL_ARTIFACT_INDEX.json': models}
    if verification is not None:
        if verification.resolve() == output / 'VERIFICATION.json':
            raise ValueError('Use a separate result metadata output')
        report = _read(verification)
        for row in report['model']['retry_and_timeout_receipts']:
            fields = timeouts.get((row['stage'], row['attempt'], row['started']))
            if fields is not None:
                row.update(fields)
            elif row['timeout']:
                raise ValueError('Timeout summary has no matching confirmed ledger attempt')
        files['VERIFICATION.json'] = report
    for name, value in files.items():
        path = output / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return timeouts


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('raw_package', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--verification', type=Path, help='Existing message package VERIFICATION.json')
    args = parser.parse_args()
    for (stage, attempt, _), review in export_indexes(args.raw_package, args.output, args.verification).items():
        subjects = ', '.join(review['subjects']) or '시장'
        print(f"{stage} · {subjects} · 시도 {attempt} · {review['outcome']}")
