"""Index valuation and DART origins and confirmed timeouts in an offline review package."""
import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path


def _read(path):
    return json.loads(path.read_bytes())


def _quality_file(root, name):
    from app.services.research_artifact_budget import plain_path

    relative = Path(name)
    if relative.is_absolute() or '..' in relative.parts:
        raise ValueError('Quality evidence must point inside the packaged tree')
    return plain_path(root / relative)


def _quality_ref(root, path, raw=None):
    path = _quality_file(root, path.relative_to(root))
    return dict(path=path.relative_to(root).as_posix(),
                sha256=hashlib.sha256(path.read_bytes() if raw is None else raw).hexdigest())


def _quality_projection(root, request_path, request):
    from app.services.model_input_projection import projection_receipt
    from app.services.unified_snapshot_contract import digest

    if 'wire_projection_sha256' not in request:
        return None
    directory = request_path.parent
    projection = _quality_file(root, (directory / 'wire-projection.json').relative_to(root))
    ctx = _quality_file(root, (directory / 'subject-context.json').relative_to(root))
    wire = _quality_file(root, (directory / 'wire-context.json').relative_to(root))
    schema = _quality_file(root, (directory / 'internal-semantic-schema.json').relative_to(root))
    receipt = _read(projection)
    expected = projection_receipt(request['stage'], request['subjects'], _read(ctx), request['payload'],
                                  validation_schema=_read(schema))
    if (digest(receipt) != request['wire_projection_sha256']
            or receipt != expected or request['payload_sha256'] != expected['payload_sha256']
            or _read(wire) != request['payload']['input']):
        raise ValueError('Packaged model projection differs from the frozen request')
    return dict(request=_quality_ref(root, request_path), projection=_quality_ref(root, projection),
                full_context=_quality_ref(root, ctx), wire_context=_quality_ref(root, wire),
                prompt_sha256=expected['prompt_sha256'], wire_schema_sha256=expected['wire_schema_sha256'])


def _quality_b2(root, path, request, rows):
    from app.services.new_buyer_request_owner import is_compact, provider_payload
    from app.services.production_b2_execution import verify_accepted_artifact

    if not is_compact(request):
        return None
    provider_payload(request, expected_request_sha256=request['request_sha256'])
    result = dict(request=_quality_ref(root, path), input_projection='/input_projection',
                  full_input='/semantic_input', request_sha256=request['request_sha256'],
                  semantic_input_sha256=request['semantic_input_sha256'],
                  prompt_sha256=request['input_projection']['prompt_sha256'],
                  wire_schema_sha256=request['input_projection']['wire_schema_sha256'])
    accepted_path = _quality_file(root, path.with_name('accepted.json').relative_to(root))
    if not accepted_path.exists():
        if any(row.get('outcome', row.get('classification')) == 'ACCEPTED' for row in rows):
            raise ValueError('Accepted compact B2 artifact missing from package')
        return result
    accepted = _read(accepted_path)
    authorization = _quality_file(root, path.with_name('authorization.json').relative_to(root))
    verify_accepted_artifact(path.parent, accepted, _read(authorization), archived=True)
    attempt = accepted['attempts'][-1]
    raw_path = _quality_file(root, (path.parent / f"attempt-{attempt['ordinal']}" / 'response.raw').relative_to(root))
    result.update(authorization=_quality_ref(root, authorization), accepted=_quality_ref(root, accepted_path),
                  raw=_quality_ref(root, raw_path),
                  wire_output='/wire_output', wire_output_sha256=accepted['wire_output_sha256'],
                  expanded_output='/output', expanded_output_sha256=accepted['output_sha256'],
                  expansion_receipt='/expansion_receipt')
    return result


def _quality_summary(root):
    from app.services.monitoring_summary import SUMMARY_PRESENTATIONS
    from app.services.unified_snapshot_contract import digest

    path = _quality_file(root, 'terminal.json')
    if not path.exists():
        return None
    terminal = _read(path)
    child = terminal.get('child_binding') or {}
    version = child.get('summary_presentation_version')
    if version is None or not terminal.get('messages'):
        return None
    if version not in SUMMARY_PRESENTATIONS:
        raise ValueError('Packaged Summary presentation version is unsupported')
    messages = terminal['messages']
    matches = [i for i, row in enumerate(messages) if row['message_id'] == 'SUMMARY_' + child['market'].upper()]
    if len(matches) != 1 or digest(messages) != terminal.get('messages_sha256'):
        raise ValueError('Packaged Summary lacks verified message coverage')
    index, = matches
    message = messages[index]
    binding = message['summary_binding']
    if (binding.get('presentation_version') != version or digest(binding) != message['plan_sha256']
            or digest(message['text']) != message['content_sha256']):
        raise ValueError('Packaged Summary differs from the frozen presentation binding')
    return dict(terminal=_quality_ref(root, path), pointer=f'/messages/{index}', version=version,
                binding_sha256=message['plan_sha256'], content_sha256=message['content_sha256'])


def _quality_cash_flow(root):
    from app.services.bounded_financial_projection import dart_cash_flow_context

    plan_path = _quality_file(root, 'source/production-frozen-source-plan.json')
    if not plan_path.is_file():
        return None
    plans = _read(plan_path).get('candidate', {}).get('financial_plans', {})
    kr_plans = {ticker: plan for ticker, plan in plans.items()
                if plan.get('market') == 'kr' and plan.get('provider') == 'opendart'}
    if not kr_plans:
        return None
    outcome = _quality_file(root, 'source/acquisition-outcome.json')
    cutoff = _read(outcome)['completed_at']
    reconciliations = []
    for ticker, plan in sorted(kr_plans.items()):
        acquisition = _quality_file(root, f'source/financial/{ticker}/owner-acquisition.json')
        receipts = _quality_file(root, f'source/financial/{ticker}/owner-receipts.json')
        context = dart_cash_flow_context(plan, _read(acquisition), acquisition.parent, _read(receipts),
                                         availability_cutoff=cutoff)
        reconciliations.append(dict(ticker=ticker, acquisition=_quality_ref(root, acquisition),
                                    receipts=_quality_ref(root, receipts), **context))
    return dict(frozen_plan=_quality_ref(root, plan_path), outcome=_quality_ref(root, outcome),
                cutoff=cutoff, reconciliations=reconciliations)


def quality_provenance(root, models):
    """Index new evidence using already packaged records and their existing bindings."""
    indexed = {}
    grouped = {}
    for stage, rows in models.items():
        for row in rows:
            request_name = 'full_provider_request' if stage == 'B2' else 'request-receipt.json'
            name = row.get('request_or_build_receipt') or row.get('request', {}).get(request_name)
            if name:
                grouped.setdefault((stage, name), []).append(row)
    for (stage, name), rows in grouped.items():
        path = _quality_file(root, name)
        request = _read(path)
        evidence = _quality_b2(root, path, request, rows) if stage == 'B2' else _quality_projection(root, path, request)
        if evidence is not None:
            attempts = []
            for row in rows:
                if 'prompt' in row and 'wire_schema' in row:
                    sent = {key: _quality_ref(root, _quality_file(root, row[key])) for key in ('prompt', 'wire_schema')}
                    if any(value['sha256'] != evidence[key + '_sha256'] for key, value in sent.items()):
                        raise ValueError('Packaged model wire bytes differ from the projection')
                    attempts.append(dict(invocation=row['invocation'], **sent))
            if attempts:
                evidence['sent_attempts'] = attempts
            indexed.setdefault('model_projections', []).append(dict(stage=stage, **evidence))
    summary = _quality_summary(root)
    if summary is not None:
        indexed['summary'] = summary
    if indexed:
        cash_flow = _quality_cash_flow(root)
        if cash_flow is not None:
            indexed['dart_cash_flow'] = cash_flow
        return dict(contract='integrated-quality-provenance-v1', **indexed)
    return None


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


def economic_method_provenance(root):
    """Index B proposals, deterministic arithmetic and the exact accepted B2 pick."""
    from app.services.new_buyer_request_owner import semantic_input, provider_payload, verify_accepted_output
    from app.services.valuation_method_owner import verify_semantic, projection, numeric_registry
    from app.services.unified_snapshot_contract import digest
    rows = []
    for path in sorted(root.glob('results/**/b2/*/request.json')):
        request = _read(path)
        context = semantic_input(request)
        if 'valuation_method_owner' not in context:
            continue
        provider_payload(request, expected_request_sha256=request['request_sha256'])
        verify_semantic(context)
        owner = context['valuation_method_owner']
        row = dict(ticker=context['ticker'], request=path.relative_to(root).as_posix(),
            owner='/semantic_input/valuation_method_owner', owner_sha256=owner['receipt_sha256'],
            catalog_sha256=context['valuation_method_catalog']['catalog_sha256'],
            proposed_catalog_sha256=owner['catalog']['catalog_sha256'],
            source_view_sha256=owner['inputs']['source_view_sha256'],
            accepted_b_sha256=owner['accepted_b_sha256'],
            proposal_count=len(owner['proposals']), candidate_count=len(context['valuation_method_catalog']['candidates']),
            input_classifications=['FACT', 'DERIVED', 'MODEL_ASSUMPTION', 'VERSIONED_POLICY_ASSUMPTION'],
            status='B2_UNACCEPTED', selected=None, numeric_registry=[])
        accepted_path = path.with_name('accepted.json')
        if accepted_path.is_file():
            accepted = _read(accepted_path)
            verify_accepted_output(accepted, request)
            value = projection(context, accepted['output']['new_buyer_shadow'])
            row.update(status='B2_ACCEPTED', accepted=accepted_path.relative_to(root).as_posix(),
                accepted_sha256=digest(accepted), selected=value, numeric_registry=numeric_registry(value))
        rows.append(row)
    return dict(contract='economic-method-provenance-index-v1', rows=rows) if rows else None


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
    from app.services.valuation_history_windows import summarize_kr_pit_windows
    result['completed_calendar_windows'] = summarize_kr_pit_windows(
        _read(audit_path), expected_audit_sha256=history['series'][owners[0]]['archive']['audit_sha256'])
    return result


def _attempt_subjects(root, rows, intent, b2_slots):
    """Match the frozen request, even when independent batches have the same ordinal."""
    stage, attempt = intent['stage'], intent['attempt']
    matches = []
    for row in rows:
        if row['ordinal'] != attempt['ordinal']:
            continue
        if 'request_or_build_receipt' in row:
            if row.get('invocation') == attempt['attempt_id']:
                subjects, pointer = _packaged_attempt(root, row, intent, b2_slots)
                matches.append((row, subjects, pointer))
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


def _packaged_attempt(root, row, intent, b2_slots):
    attempt = intent['attempt']
    stage = intent['stage']
    name = row['request_or_build_receipt']
    request = _read(_quality_file(root, name))
    authorization = _read(_quality_file(root, row['slot_authorization']))
    observation = _read(_quality_file(root, row['worker_observation']))
    if stage == 'B2':
        subjects = [request['provider_request']['input']['ticker']]
        request_hash = request['request_sha256']
        pointer = name + '#/provider_request/input/ticker'
        if subjects != [b2_slots[intent['slot']]]:
            raise ValueError('Packaged B2 subject differs from its frozen slot')
    else:
        subjects = request['subjects']
        request_hash = request['payload_sha256']
        pointer = name + '#/subjects'
    if (row['slot_id'] != intent['slot'] or row['subjects'] != subjects
            or authorization['attempt'] != attempt or authorization['payload_sha256'] != request_hash
            or authorization['slot_scope']['slot_id'] != intent['slot']
            or observation['invocation'] != attempt['attempt_id'] or observation['subjects'] != subjects
            or observation['request_sha256'] != request_hash or observation['attempt'] != attempt['ordinal']
            or any(_quality_ref(root, _quality_file(root, row[key]))['sha256'] != attempt[stamp]
                   for key, stamp in (('prompt', 'prompt_sha256'), ('wire_schema', 'schema_sha256')))):
        raise ValueError('Packaged attempt differs from its frozen physical intent')
    return subjects, pointer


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
            **fields, outcome='CONFIRMED_TIMEOUT' if intent['key'] in confirmed else row.get('classification', row.get('outcome')))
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
    methods = economic_method_provenance(root)
    if methods is not None:
        files['review/ECONOMIC_METHOD_PROVENANCE_INDEX.json'] = methods
    night = night_provenance(root)
    if night is not None:
        files['review/KR_NIGHT_PROVENANCE_INDEX.json'] = night
    quality = quality_provenance(root, models)
    if quality is not None:
        files['review/INTEGRATED_QUALITY_PROVENANCE_INDEX.json'] = quality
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
