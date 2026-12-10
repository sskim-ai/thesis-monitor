"""Read-only provenance for isolated comparisons of completed monitoring runs.

An origin is evidence, never a reusable dispatch grant.  Only original source
seals, snapshot hashes, and append-only ledgers can issue the opaque handle.
Redacted exports have a separate audit API and can never issue that handle.
This module has no database, HTTP, model, delivery, or artifact-writing port.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
import csv
from hashlib import sha256
import io
import json
import os
from pathlib import Path
from weakref import WeakKeyDictionary

from app.services.unified_snapshot_contract import digest
from app.services.analysis_topology import BUSINESS, DECISION, INTEGRATED, LEGACY, research_stages

CONTRACT = 'isolated-quality-comparison-origin-v1'
EXPORT_CONTRACT = 'isolated-quality-comparison-export-audit-v1'
STAGES = ('MARKET', 'CORE', 'A', 'B', 'B2', 'VALIDATE', 'RENDER')
_COMPLETED = {'RENDER_VERIFIED_NO_SEND', 'RENDER_VERIFIED_PARTIAL_NO_SEND'}
_ORIGINS = WeakKeyDictionary()


class QualityComparisonOrigin:
    __slots__ = ('__weakref__',)

    def __init__(self):
        raise ValueError('quality_compare_verified_original_issuance_required')


def _require(condition, reason):
    if not condition:
        raise ValueError('quality_compare_' + reason)


def _path(value):
    path = Path(value)
    _require(path.is_absolute() and '..' not in path.parts, 'absolute_original_path_required')
    _require(not any(p.is_symlink() for p in (path, *path.parents)), 'symlink_denied')
    return path


def _inside(path, root):
    path, root = _path(path), _path(root)
    _require(path.is_relative_to(root), 'path_outside_original_root')
    return path


def _raw(path):
    path = _path(path)
    before = path.stat()
    _require(path.is_file(), 'original_file_required')
    raw = path.read_bytes()
    after = path.stat()
    _require((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) ==
             (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns),
             'original_changed_during_read')
    return raw


def _json(path):
    return json.loads(_raw(path))


def _pin(path):
    return sha256(_raw(path)).hexdigest()


def _chain(path):
    raw = _raw(path)
    _require(bool(raw) and raw.endswith(b'\n'), 'original_campaign_torn_write')
    identity, previous, rows = None, None, []
    for index, line in enumerate(raw.splitlines()):
        row = json.loads(line)
        pin = row.pop('sha256')
        identity = row['identity'] if identity is None else identity
        _require(row['identity'] == identity and row['sequence'] == index
                 and row['previous'] == previous and digest(row) == pin,
                 'original_campaign_chain_changed')
        previous = pin
        rows.append(row)
    return identity, rows


def _one(rows, event):
    values = [r['value'] for r in rows if r['event'] == event]
    _require(len(values) == 1, 'single_original_' + event.lower() + '_required')
    return values[0]


def _consumer_snapshot(run, supplied=None):
    if supplied is not None:
        path = _inside(supplied, run)
        _require(path.parent.name == 'snapshots', 'consumed_snapshot_location_required')
    else:
        paths = [p for folder in ('results/unified-snapshot-runs', 'unified-snapshot-runs')
                 for p in (run / folder).glob('*/snapshots/*.json')]
        _require(len(paths) == 1, 'single_consumed_snapshot_required')
        path = paths[0]
    return path, path.parent.parent


def _stage_responses(consumer, binding, snapshot_hash, critical, terminal_receipts):
    names = research_stages(binding.get('analysis_topology', LEGACY))
    _require(len(terminal_receipts) == len(names)
             and {r['stage'] for r in terminal_receipts} == set(names),
             'original_terminal_stage_census_mismatch')
    receipts = {r['stage']: r for r in terminal_receipts}
    result = {}
    for stage in names:
        path = consumer / stage.lower() / 'response.json'
        value = _json(path)
        _require(value.get('status') == 'PASS' and value.get('stage') == stage
                 and value.get('run_id') == binding['run_id']
                 and value.get('generation_id') == binding['run_id']
                 and value.get('snapshot_sha256') == snapshot_hash
                 and receipts[stage]['status'] == 'PASS'
                 and receipts[stage]['response_sha256'] == digest(value),
                 'original_stage_binding_mismatch:' + stage)
        critical.add(path)
        result[stage] = dict(path=path, value=value)
    return result


def _request(consumer, scope, critical, *, integrated=False):
    if scope['stage'] == 'B2':
        _require(len(scope['subjects']) == 1, 'original_b2_subject_required')
        path = consumer / 'b2' / scope['subjects'][0] / 'request.json'
        value = _json(path)
        _require(digest(value['provider_request']) == value['request_sha256'] == scope['payload_sha256'],
                 'original_b2_request_changed')
    else:
        name = {'MARKET': 'market', 'CORE': 'core', 'A': 'pass-a', 'B': 'pass-b',
                BUSINESS: 'business-core', DECISION: 'investment-decision'}[scope['stage']]
        if scope['stage'] == DECISION:
            _require(len(scope['subjects']) == 1, 'original_decision_subject_required')
        leaf = scope['subjects'][0] if scope['stage'] == DECISION else f"batch-{scope['batch_id'] or 1:02d}"
        path = (consumer / ('market' if integrated else scope['stage'].lower()) /
                'canonical/sealed/requests' / name / scope['market'] / leaf / 'request-receipt.json')
        value = _json(path)
        _require(digest(value['payload']) == value['payload_sha256'] == scope['payload_sha256']
                 and digest(value) == scope['build_receipt_sha256']
                 and value['subjects'] == scope['subjects']
                 and value['source_generation_id'] == scope['source_generation'],
                 'original_request_payload_or_scope_changed')
    critical.add(path)
    return path, value


def _models(runtime, consumer, state, binding, stages, critical):
    """Preserve timeout absence; do not turn a past response into a new acceptance."""
    models, security_ids = [], {}
    integrated = binding.get('analysis_topology') == INTEGRATED
    for slot, attempts in state['attempts'].items():
        scope = state['bound'][slot]
        _require(scope['market'] == binding['market'] and scope['source_generation'] == binding['source_generation']
                 and scope['plan_sha256'] == binding['plan_sha256']
                 and scope['cohort_sha256'] == binding['cohort_sha256'], 'original_model_scope_changed')
        for ticker, security in zip(scope['subjects'], scope['security_ids'], strict=True):
            _require(ticker not in security_ids or security_ids[ticker] == security,
                     'original_security_mapping_conflict')
            security_ids[ticker] = security
        request_path, request = _request(consumer, scope, critical, integrated=integrated)
        if scope['stage'] != 'B2':
            _require(request['execution_generation_id'] == binding['run_id'], 'original_request_generation_changed')
        timeouts = {p['attempt_id']: p for p in state['timeouts'].get(slot, [])}
        for attempt in attempts:
            directory = _inside(runtime / attempt['attempt_id'], runtime)
            paths = {name: directory / name for name in (
                'production-authorization.json', 'transport-receipt.json', 'parent-exit.json',
                'approved-input/prompt.txt', 'approved-input/provider-wire-schema.json')}
            auth, transport, exited = (_json(paths[n]) for n in
                ('production-authorization.json', 'transport-receipt.json', 'parent-exit.json'))
            _require(auth['slot_scope'] == scope and auth['attempt'] == attempt
                     and exited.get('status') == 'WORKER_EXITED'
                     and exited.get('child_reaped') is True and exited.get('worker_group_reaped') is True,
                     'original_worker_not_conclusively_closed')
            _require(_pin(paths['approved-input/prompt.txt']) == attempt['prompt_sha256']
                     and _pin(paths['approved-input/provider-wire-schema.json']) == attempt['schema_sha256'],
                     'original_approved_input_changed')
            output_path = directory / 'raw-output.json'
            timeout = timeouts.get(attempt['attempt_id'])
            raw = _raw(output_path) if output_path.exists() else b''
            raw_hash = sha256(raw).hexdigest()
            accepted = (slot in state['accepted'] and attempt == attempts[-1]
                        and state['accepted'][slot] == raw_hash)
            if timeout is not None:
                _require(not raw and exited.get('raw_bytes') == 0 and timeout['worker_group_reaped'] is True,
                         'confirmed_timeout_has_completed_output')
                outcome = 'TIMEOUT_CONFIRMED'
            else:
                tr = transport.get('transport', {})
                _require(bool(raw) and exited.get('returncode') == 0
                         and exited.get('raw_bytes') == len(raw) and exited.get('raw_sha256') == raw_hash
                         and transport.get('status') == 'PASS' and tr.get('model_plan_scope') == scope
                         and tr.get('transport_attempts') == 1
                         and tr.get('execution_policy', {}).get('retries') == 0,
                         'original_response_transport_mismatch')
                _require(accepted or slot in state['semantic_rejected'] or slot in state['format_rejected'],
                         'unaccounted_completed_model_response')
                outcome = 'ACCEPTED' if accepted else 'REJECTED_PRESERVED'
            if output_path.exists():
                critical.add(output_path)
            critical.update(paths.values())
            accepted_path = None
            if accepted and scope['stage'] == 'B2':
                accepted_path = consumer / 'b2' / scope['subjects'][0] / 'accepted.json'
                artifact = _json(accepted_path)
                _require(artifact['status'] == 'PASS' and artifact['generation_id'] == binding['run_id']
                         and artifact['request_sha256'] == scope['payload_sha256']
                         and artifact['security_id'] == scope['security_ids'][0]
                         and any(a.get('raw_sha256') == raw_hash and a.get('classification') == 'ACCEPTED'
                                 for a in artifact['attempts'])
                         and stages['B2']['value']['output']['rows'][scope['subjects'][0]]['result'] == artifact,
                         'original_b2_acceptance_changed')
                critical.add(accepted_path)
            elif accepted:
                output = stages[scope['stage']]['value']['output']
                rows = output['model_rows' if scope['stage'] == DECISION else 'rows']
                _require(any(r.get('payload_sha256') == scope['payload_sha256']
                             and r.get('raw_sha256') == raw_hash and r.get('subjects') == scope['subjects']
                             for r in rows), 'original_stage_acceptance_missing')
                if scope['stage'] == DECISION and scope['subjects'][0] in output['rows']:
                    accepted_path = consumer / DECISION.lower() / scope['subjects'][0] / 'accepted.json'
                    critical.add(accepted_path)
            partition = state.get('subject_partitions', {}).get(slot) if accepted else None
            partition_details = {}
            if partition is not None:
                partition_details = dict(accepted_subjects=deepcopy(partition['accepted_subjects']),
                    rejected_subjects=deepcopy(partition['rejected']))
                outcome = ('ACCEPTED_WITH_SUBJECT_REJECTIONS' if partition['accepted_subjects']
                           else 'REJECTED_PRESERVED')
            models.append(dict(stage=scope['stage'], batch_id=scope['batch_id'], subjects=scope['subjects'],
                security_ids=scope['security_ids'], original_slot_id=slot,
                original_attempt_id=attempt['attempt_id'], ordinal=attempt['ordinal'],
                original_payload_sha256=scope['payload_sha256'], output_sha256=raw_hash if raw else None,
                original_prompt_sha256=attempt['prompt_sha256'], original_schema_sha256=attempt['schema_sha256'],
                original_status=outcome, source_generation=scope['source_generation'],
                request_path=request_path, request=request, output_path=output_path if raw else None,
                accepted_path=accepted_path, timeout_proof=deepcopy(timeout),
                execution_policy=deepcopy(auth.get('execution_policy', transport.get('transport', {}).get('execution_policy'))),
                **partition_details))
    _require(len(models) == state['physical_calls'], 'original_physical_call_accounting_gap')
    return models, security_ids


def _integrated_original(consumer, run, binding, journal_path, critical):
    """Use the existing cold validator and the plan saved by the original run."""
    from app.services.integrated_readback import read_integrated_partition
    from app.services.model_execution_plan import ModelExecutionPlan

    path = run / 'model-plan.json'
    saved = _json(path)
    plan = ModelExecutionPlan.from_dict(saved['model_plan'])
    _require(plan.topology == INTEGRATED and saved['sha256'] == plan.sha256 == binding['plan_sha256'],
             'original_integrated_plan_changed')
    result = read_integrated_partition(consumer, plan=plan, invocation_journal=journal_path)
    critical.add(path)
    # All files the cold reader consumed remain immutable for this handle's
    # lifetime, including derived views and their actual input/raw lineage.
    critical.update(p for p in consumer.rglob('*') if p.is_file())
    return result


def _holder(request_path, stock_receipt, common_transport, critical):
    if all(v is None for v in (request_path, stock_receipt, common_transport)):
        return None, None, {}
    _require(all(v is not None for v in (request_path, stock_receipt, common_transport)),
             'complete_bound_holder_inputs_required')
    request_path, stock_receipt, common_transport = map(_path, (request_path, stock_receipt, common_transport))
    request, stock, transport = map(_json, (request_path, stock_receipt, common_transport))
    context, holder = request['personal_context'], transport['holder_context']
    _require(sha256(context['raw_json'].encode('utf-8')).hexdigest() == context['raw_sha256']
             and digest(context['payload']) == context['sha256']
             and holder['context'] == context['payload'] and holder['sha256'] == context['sha256']
             and transport['stock_reference'] == stock,
             'bound_stock_or_holder_context_changed')
    scope = transport['request_scope']
    _require(scope['context_sha256'] == context['sha256']
             and scope['stock_receipt_sha256'] == digest(stock), 'bound_holder_scope_changed')
    critical.update((request_path, stock_receipt, common_transport))
    return holder, stock, dict(context_sha256=context['sha256'], context_raw_sha256=context['raw_sha256'],
        stock_receipt_sha256=digest(stock), stock_receipt_bytes_sha256=_pin(stock_receipt),
        holder_analysis_as_of=scope['analysis_as_of'], holder_request_id=scope['request_id'])


def _limitation_seeds(source, run, critical):
    """Only recover an actually retained seed with the exact consumed digest."""
    limited = sorted(t for t, p in source['prepared'].items() if p['mode'] == 'UNKNOWN_LIMIT')
    seeds = {}
    # MEMORY_ONLY registration is deliberately not reconstructed from packet
    # prose or today's database. These are existing retained-file locations.
    for ticker in limited:
        candidates = [run / 'source/class-c' / ('local-' + source['stocks'][ticker]['market'] + '.json'),
                      run / 'source/local-seeds' / (ticker + '.json')]
        expected = source['stocks'][ticker]['input_hashes']['local']
        for path in candidates:
            if path.exists():
                value = _json(path)
                if digest(value) == expected:
                    seeds[ticker] = value
                    critical.add(path)
                    break
    return limited, seeds


def inspect_origin(*, original_run, original_runtime, snapshot=None, request_path=None,
                   stock_receipt=None, common_transport=None):
    """Verify originals for a new isolated trial. No source/authority is reissued."""
    from app.services.model_invocation_journal import read_invocation_journal, running_slots
    from app.services.production_source_seal import verify_collection_seal

    run, runtime = _path(original_run), _path(original_runtime)
    _require(run.is_dir() and runtime.is_dir() and run != runtime
             and not run.is_relative_to(runtime) and not runtime.is_relative_to(run),
             'distinct_original_roots_required')
    snapshot_path, consumer = _consumer_snapshot(run, snapshot)
    document = _json(snapshot_path)
    binding = document['child_binding']
    source = document['collection']['monitoring_input']
    _require(binding['market'] in ('kr', 'us') and digest(source) == binding['consumed_source_sha256']
             and source['source_generation_id'] == binding['source_generation'],
             'unmasked_consumed_source_hash_required')
    critical = {snapshot_path, consumer / 'intent.json', consumer / 'terminal.json',
                run / 'source-seal.json', run / 'source/production-frozen-source-plan.json',
                run / 'campaign.jsonl', run / 'model-runtime-preflight.json'}
    terminal = _json(consumer / 'terminal.json')
    intent = _json(consumer / 'intent.json')
    _require(terminal.get('status') in _COMPLETED and terminal.get('normal_messages_sent') is False
             and terminal['child_binding'] == intent['child_binding'] == binding,
             'completed_no_send_original_required')
    outer_intent = {}
    research_scope = None
    if (run / 'terminal.json').exists():
        outer = _json(run / 'terminal.json')
        outer_intent = _json(run / 'intent.json')
        _require(outer.get('status') == terminal['status'] and outer['child_binding'] == binding
                 and outer.get('normal_messages_sent') is False, 'outer_terminal_mismatch')
        critical.update((run / 'terminal.json', run / 'intent.json'))
    else:
        result = _json(run / 'RESULT.json')
        _require(result.get('status') == 'ACCEPTED_RESEARCH' and result.get('NO_SEND') is True
                 and result.get('terminal') == terminal, 'exact_research_terminal_required')
        research_scope = result.get('request_scope')
        critical.add(run / 'RESULT.json')
    seal = _json(run / 'source-seal.json')
    frozen = _json(run / 'source/production-frozen-source-plan.json')
    verify_collection_seal(run / 'source', seal, frozen)
    _require(seal.get('contract') == 'production-source-collection-seal-v1'
             and seal['generation_id'] == binding['source_generation']
             and seal.get('model_calls_before_seal') == 0
             and seal.get('recollection_after_seal_allowed') is False,
             'original_collection_seal_required')
    identity, campaign = _chain(run / 'campaign.jsonl')
    plan, source_event, capture = (_one(campaign, event) for event in ('PLAN', 'SOURCE', 'CAPTURE'))
    model_plan = _one(campaign, 'MODEL_PLAN')
    _require(identity.get('send') is False and source_event['market'] == capture['market'] == binding['market']
             and model_plan['sha256'] == binding['plan_sha256'], 'original_plan_and_capture_mismatch')
    physical = [r['value']['attempt_id'] for r in campaign if r['event'] == 'PHYSICAL_INTENT']
    finished = [r['value']['attempt_id'] for r in campaign if r['event'] == 'PHYSICAL_RESULT']
    _require(len(set(physical)) == len(physical) and sorted(physical) == sorted(finished),
             'unresolved_original_financial_transmission')
    subjects = sorted(source['stocks'])
    exact = [r['value']['receipt'] for r in campaign if r['event'] == 'EXACT_RESEARCH_ADMITTED']
    exact_scope = None
    if exact:
        _require(len(exact) == 1 and sorted(exact[0]['bindings']) == subjects,
                 'exact_original_subject_mapping_mismatch')
        registration_capture = digest(exact[0])
        exact_scope = digest(exact[0]['scope'])
    else:
        registered = _one(campaign, 'REGISTERED_SUBJECTS')
        _require(registered['subjects'] == subjects and registered['market'] == binding['market'],
                 'original_registered_universe_changed')
        registration_capture = _one(campaign, 'REGISTRATION')['sha256']
    preflight = _json(run / 'model-runtime-preflight.json')
    _require(_path(preflight['runtime_root']) == runtime, 'original_runtime_mapping_required')
    journal_path = _inside(preflight.get('journal_path') or preflight['invocation_journal'], runtime)
    journal_raw = _raw(journal_path)
    journal = read_invocation_journal(journal_raw)
    journal_identity = json.loads(journal_raw.splitlines()[0])['identity']
    _require(journal_identity['plan_sha256'] == binding['plan_sha256']
             and journal_identity.get('b2_retry_policy') == model_plan['b2_retry_binding']
             and not running_slots(journal, journal_identity.get('b2_retry_policy')),
             'original_model_ledger_unresolved_or_mismatched')
    critical.add(journal_path)
    integrated = binding.get('analysis_topology') == INTEGRATED
    cold = (_integrated_original(consumer, run, binding, journal_path, critical)
            if integrated else None)
    snapshot_digest = digest(document)
    stages = _stage_responses(consumer, binding, snapshot_digest, critical, terminal['stage_receipts'])
    messages = stages['RENDER']['value']['output']['messages']
    _require(messages == terminal['messages'] and digest(messages) == terminal['messages_sha256']
             and all(m.get('NO_SEND') is True for m in messages), 'original_render_not_bound_to_terminal')
    models, security_ids = _models(runtime, consumer, journal, binding, stages, critical)
    _require(set(security_ids) == set(subjects), 'original_security_mapping_incomplete')
    holder, stock, holder_proof = _holder(request_path, stock_receipt, common_transport, critical)
    if exact and exact[0]['scope'].get('context_sha256') is not None:
        _require(holder is not None and holder_proof['context_sha256'] == exact[0]['scope']['context_sha256'],
                 'exact_bound_context_required')
    limited, seeds = _limitation_seeds(source, run, critical)
    missing_seeds = sorted(set(limited) - set(seeds))
    b2 = stages[DECISION if integrated else 'B2']['value']['output']
    _require(not set(limited).intersection(b2['rows'])
             and set(limited).issubset(b2.get('limitation_decisions', {})),
             'original_limitation_branch_changed')
    model_proofs = [{k: v for k, v in m.items() if k not in
                    ('request', 'request_path', 'output_path', 'accepted_path')} for m in models]
    if terminal['status'] == 'RENDER_VERIFIED_NO_SEND':
        _require(set(b2['rows']) | set(limited) == set(subjects), 'full_original_subject_partition_incomplete')
    proof = dict(contract=CONTRACT, live_execution_eligible=True,
        full_cohort_execution_ready=not missing_seeds,
        completed_original_verified=True, model_dispatch_authority=False,
        original_run_id=binding['run_id'], source_generation=binding['source_generation'],
        market=binding['market'], subjects=subjects, original_child_binding=binding,
        cutoff=binding['cutoff'], assessment_date=binding['assessment_date'],
        target_session=outer_intent.get('session') or (research_scope or {}).get('execution_window', {}).get(
            'completed_session') or frozen.get('sessions', {}).get(binding['market']),
        original_code_commit=outer_intent.get('code_commit'),
        source_sha256=binding['consumed_source_sha256'], original_source_sha256=binding['consumed_source_sha256'],
        original_source_admission_sha256=source_event['sha256'], request_plan_sha256=plan['sha256'],
        registration_sha256=frozen['registration_receipt_sha256'], registration_capture_sha256=registration_capture,
        source_seal_sha256=seal['receipt_sha256'], original_plan_sha256=model_plan['sha256'],
        original_journal_sha256=_pin(journal_path), original_terminal_sha256=_pin(consumer / 'terminal.json'),
        original_snapshot_sha256=_pin(snapshot_path), original_snapshot_digest=snapshot_digest,
        original_terminal_status=terminal['status'], security_ids=security_ids,
        original_physical_calls=journal['physical_calls'], original_model_accepted=len(journal['accepted']),
        original_timeout_attempts=sum(len(t) for t in journal['timeouts'].values()),
        limited_subjects=limited, limitation_seed_available=not missing_seeds,
        missing_limitation_seeds=missing_seeds, models=model_proofs,
        source_recollection_allowed=False, database_access_allowed=False, original_authority_reusable=False,
        NO_SEND=True, **holder_proof)
    if integrated:
        proof.update(analysis_topology=INTEGRATED, cold_readback=cold,
            original_fully_accepted_model_calls=sum(m['original_status'] == 'ACCEPTED' for m in models),
            original_accepted_subjects=sorted(b2['rows']))
    if exact_scope:
        proof['exact_research_scope_sha256'] = exact_scope
    handle = object.__new__(QualityComparisonOrigin)
    _ORIGINS[handle] = dict(pid=os.getpid(), source=source, child_binding=binding, source_binding=binding,
        proof=proof, proof_sha256=digest(proof), run_root=run, runtime_root=runtime, consumer=consumer,
        snapshot_path=snapshot_path, snapshot=document, stage_responses=stages, original_plan=model_plan,
        source_plan=plan, journal=journal, journal_path=journal_path, models=models,
        limitation_seeds=seeds, holder_context=holder, stock_reference=stock, seal=seal, frozen=frozen,
        terminal=terminal, terminal_path=consumer / 'terminal.json', exact_research_scope=research_scope,
        absent=[str(runtime / m['original_attempt_id'] / 'raw-output.json') for m in models
                if m['original_status'] == 'TIMEOUT_CONFIRMED'
                and not (runtime / m['original_attempt_id'] / 'raw-output.json').exists()],
        critical={str(p): _pin(p) for p in critical})
    return handle


def origin_record(origin):
    """Internal in-process data access; explicit verify_origin rereads originals."""
    _require(type(origin) is QualityComparisonOrigin and origin in _ORIGINS,
             'live_verified_original_required')
    record = _ORIGINS[origin]
    _require(record['pid'] == os.getpid() and digest(record['proof']) == record['proof_sha256'],
             'verified_origin_record_changed')
    return record


_record = origin_record


def verify_origin(origin, *, full_source=False):
    record = origin_record(origin)
    for path in record.get('absent', []):
        _require(not _path(path).exists(), 'original_absent_timeout_response_created')
    for path, pin in record['critical'].items():
        _require(_pin(path) == pin, 'critical_original_bytes_changed')
    _require(digest(record['source']) == record['proof']['source_sha256'], 'consumed_source_record_changed')
    if full_source:
        from app.services.production_source_seal import verify_collection_seal
        verify_collection_seal(record['run_root'] / 'source', record['seal'], record['frozen'])
    return deepcopy(record['proof'])


def inspect_export(export_root, *, run=None, verify_bytes=True):
    """Audit archive copies only.  No data here is eligible for a live origin."""
    from app.services.model_invocation_journal import read_invocation_journal

    root = _path(export_root)
    rows = list(csv.DictReader(io.StringIO(_raw(root / 'ORIGINAL_FILES.csv').decode('utf-8'))))
    metadata = _json(root / 'RUNS.json')
    labels = sorted({r['archive_path'].split('/', 1)[0] for r in rows})
    if run is not None:
        _require(run in labels, 'unknown_export_run')
        labels = [run]
    selected = [row for row in rows if row['archive_path'].split('/', 1)[0] in labels]
    _require(bool(selected) and len({r['archive_path'] for r in selected}) == len(selected),
             'export_manifest_duplicate_or_empty')
    counts = Counter()
    for row in selected:
        relative = Path(row['archive_path'])
        _require(not relative.is_absolute() and '..' not in relative.parts, 'export_manifest_unsafe_path')
        path = _inside(root / relative, root)
        _require(row['status'] in ('BYTE_IDENTICAL', 'REDACTED'), 'export_status_unknown')
        _require(path.is_file() and path.stat().st_size == int(row['archived_bytes']), 'export_size_mismatch')
        if verify_bytes:
            _require(_pin(path) == row['archived_sha256'], 'export_archived_hash_mismatch')
        if row['status'] == 'BYTE_IDENTICAL':
            _require(row['original_sha256'] == row['archived_sha256']
                     and int(row['original_bytes']) == int(row['archived_bytes']), 'export_identity_claim_mismatch')
        counts[row['status']] += 1
    runs = {}
    for label in labels:
        base = root / label
        if not (base / 'run').is_dir():
            continue
        path, consumer = _consumer_snapshot(base / 'run')
        document = _json(path)
        binding = document['child_binding']
        terminal = _json(consumer / 'terminal.json')
        journal_path = base / 'model/invocation-events.jsonl'
        journal = read_invocation_journal(_raw(journal_path))
        source = document['collection']['monitoring_input']
        limited = sorted(t for t, p in source['prepared'].items() if p['mode'] == 'UNKNOWN_LIMIT')
        integrated = binding.get('analysis_topology') == INTEGRATED
        b2 = _json(consumer / (DECISION.lower() if integrated else 'b2') / 'response.json')['output']
        stage_status = {s: _json(consumer / s.lower() / 'response.json')['status']
                        for s in research_stages(binding.get('analysis_topology', LEGACY))}
        completed_raw = sum((base / 'model' / a['attempt_id'] / 'raw-output.json').is_file()
                            for attempts in journal['attempts'].values() for a in attempts)
        runs[label] = dict(market=binding['market'], original_run_id=binding['run_id'],
            source_generation=binding['source_generation'], cutoff=binding['cutoff'],
            assessment_date=binding['assessment_date'], subjects=sorted(source['stocks']),
            terminal_status=terminal['status'], stage_status=stage_status,
            physical_calls=journal['physical_calls'], accepted=len(journal['accepted']),
            confirmed_timeouts=sum(len(t) for t in journal['timeouts'].values()),
            completed_raw_responses=completed_raw, b2_accepted=len(b2['rows']),
            limited_subjects=limited, expected_absent_b2=limited,
            limitation_seed_available=not limited,
            live_execution_eligible=False, original_source_hash_verified=False,
            snapshot_archive_sha256=_pin(path), snapshot_consumed_source_sha256=binding['consumed_source_sha256'],
            archive_source_sha256=digest(source), original_path_mapping_available=bool(metadata))
        if integrated:
            runs[label].update(analysis_topology=INTEGRATED, decision_accepted=len(b2['rows']),
                b2_accepted=0, separate_b2_model_calls=0,
                unissued=sorted(b2.get('unissued', {})))
    return dict(contract=EXPORT_CONTRACT, status='PASS', live_execution_eligible=False,
        original_authority_reusable=False, original_source_hash_verified=False,
        archived_bytes_verified=verify_bytes, file_count=len(selected), files_by_status=dict(counts),
        runs=runs, new_financial_calls=0, new_model_calls=0, original_writes=0, NO_SEND=True)
