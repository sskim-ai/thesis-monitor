"""Index valuation and DART origins and confirmed timeouts in an offline review package."""
import argparse
from datetime import datetime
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


def valuation_provenance(root):
    """Index the exact optional valuation inputs preserved in the source package."""
    annuals, archives = [], []
    for folder in sorted((root / 'source/financial').glob('*')):
        ticker = folder.name
        acquisition = folder / 'owner-acquisition.json'
        if acquisition.is_file():
            annual = _read(acquisition).get('dart_prior_annual') or {}
            if annual.get('status') == 'RETAINED':
                annuals.append(_annual_provenance(root, ticker, acquisition, annual))
        archive = folder / 'kr-pit-archive-input.json'
        if archive.is_file():
            entry = _archive_provenance(root, ticker, archive)
            if entry:
                archives.append(entry)
    return dict(retained_annual=annuals, archive=archives)


def night_provenance(root):
    """Index the already copied and replayable normal night source corpus."""
    from app.services.production_source_context import POLICY
    from app.services.regular_kis_night import night_source_policy, replay_regular_night
    from app.services.unified_snapshot_contract import digest

    source = root / 'source'
    admission = source / 'kis-night-rest/admission.json'
    if not admission.is_file():
        return None
    frozen = _read(source / 'production-frozen-source-plan.json')
    outcome = _read(source / 'acquisition-outcome.json')
    stage = outcome['phases']['kis-night-rest']
    if stage['status'] != 'CAPTURED_NOT_QUALIFIED' or stage != _read(source/'phase-kis-night-rest.json'):
        raise ValueError('Regular Korean night phase differs from the sealed outcome')
    start = datetime.fromisoformat(frozen['frozen_at'])
    run = frozen['generation_id']
    result = replay_regular_night(root=source, plan_value=frozen['plan']['kis_night_rest'],
        value=stage['value'], observed_at=start, run_id=run, acquisition_id=run+':night',
        expected_value_sha256=digest(stage['value']), policy=night_source_policy(POLICY), run_started_at=start,
        acquisition_cutoff=datetime.fromisoformat(outcome['completed_at']))
    value = result['value']
    index = dict(source_kind='EXACT_REGULAR_KR_NIGHT_REST', run_id=result['original_run_id'],
        value_sha256=result['value_sha256'], observed_at=result['observed_at'], cutoff=value['cutoff'],
        admission=admission.relative_to(root).as_posix(), receipts=result['original_receipts'],
        coverage=value['coverage'], conflicts=value.get('conflicts', []),
        sessions=[{key:row.get(key) for key in ('product','provider','session_date','provider_raw_bas_dd',
            'contract_code','contract_isin','comparison_reason','retrieved_at')} for row in value['observations']])
    if value.get('kis_night_policy') == 'KIS_CM_ONLY':
        index['provider_policy'] = value['kis_night_policy']
        index['period_only'] = value.get('period_only', {})
        if 'physical_accounting' in value:
            expected = sum(len(row['attempts']) for row in outcome['logical_results'].values()) + value['physical_http']
            if outcome['provider_attempts'] != expected:
                raise ValueError('Regular Korean night dispatch count differs from Source')
            index.update(physical_accounting=value['physical_accounting'], physical_http=value['physical_http'],
                         maximum_physical_http=len(frozen['plan']['kis_night_rest']['chart']['slots']))
        for row, observation in zip(index['sessions'], value['observations'], strict=True):
            row.update({key: observation.get(key) for key in (
                'session_start_at', 'session_end_at', 'value', 'change_pct', 'comparison_semantic',
                'reference_session', 'reference_date', 'reference_price', 'reference_night_proof',
            )})
    return index


def _annual_provenance(root, ticker, acquisition, annual):
    from app.services.dart_report_artifact import extract_dart_xml
    from app.services.research_artifact_budget import plain_path
    from app.services.retained_dart_reports import check_origin

    filing, origin = annual['filing'], annual['origin']
    if (filing['ticker'] != ticker or filing['report_code'] != '11011'
            or filing['role'] != 'fiscal_operand'):
        raise ValueError(f'Annual DART identity differs from source directory: {ticker}')
    artifact = acquisition.with_name('dart-prior-annual.zip')
    raw = plain_path(artifact).read_bytes()
    receipt = check_origin(filing, origin, raw)
    xml, member = extract_dart_xml(raw, filing['receipt_no'], corp_code=filing['corp_code'], report_code='11011')
    return dict(ticker=ticker, filing=filing, path=artifact.relative_to(root).as_posix(),
                raw_sha256=origin['pin']['raw_sha256'], member=member, xml_sha256=hashlib.sha256(xml).hexdigest(),
                origin=acquisition.relative_to(root).as_posix() + '#/dart_prior_annual/origin',
                origin_sha256=origin['pin']['origin_sha256'], retrieved_at=receipt['finished_at'])


def _archive_provenance(root, ticker, path):
    from app.services.historical_valuation_service import read_frozen_kr_history
    from app.services.unified_snapshot_contract import digest

    compact_path = path.with_name('prior-multiple-history.json')
    audit_path = path.with_name('kr-pit-weekly-audit.json')
    if not compact_path.is_file():
        return None
    history = _read(compact_path)
    owners = [i for i, series in enumerate(history['series']) if series.get('archive')]
    if not owners:  # An optional input file can exist even if the archive was not admitted.
        return None
    if len(owners) != 1 or read_frozen_kr_history(path.parent, ticker=ticker, session=history['session']) is None:
        raise ValueError(f'PIT archive identity or hash differs from frozen history: {ticker}')
    archive = _read(path)
    payload = archive['payload']
    if archive['sha256'] != digest(payload) or payload['identity']['ticker'] != ticker:
        raise ValueError(f'PIT archive identity or hash differs from frozen input: {ticker}')
    result = dict(ticker=ticker, source_kind='RECONSTRUCTED_DART_PIT', archive_sha256=archive['sha256'],
                  dataset_frozen_at=payload['dataset_frozen_at'], input=path.relative_to(root).as_posix(),
                  filings=path.relative_to(root).as_posix() + '#/payload/filings',
                  prices=path.relative_to(root).as_posix() + '#/payload/prices')
    for key, source in (('weekly_audit', audit_path), ('compact_history', compact_path)):
        result[key] = dict(path=source.relative_to(root).as_posix(),
                           sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    result['archive_binding'] = result['compact_history']['path'] + f'#/series/{owners[0]}/archive'
    return result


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
    provenance = valuation_provenance(root)
    if any(provenance.values()):
        files['review/VALUATION_PROVENANCE_INDEX.json'] = provenance
    night = night_provenance(root)
    if night is not None:
        files['review/KR_NIGHT_PROVENANCE_INDEX.json'] = night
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
