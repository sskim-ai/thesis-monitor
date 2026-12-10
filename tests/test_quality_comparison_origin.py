"""Origin admission boundaries, using synthetic files and real ledger parsing."""
from hashlib import sha256
import csv
import json
from pathlib import Path
import socket
import sqlite3

import pytest

from app.services import quality_comparison_origin as origin
from app.services.model_timeout_retry import ALL_MODEL_STAGE_TWO_RETRY_V2, b2_retry_binding
from app.services.model_invocation_journal import ModelInvocationJournal
from app.services.model_execution_plan import compile_model_plan
from app.services.vnext_execution_profile import SOL_HIGH_V2
from app.services.production_source_seal import corpus_index
from app.services.unified_snapshot_contract import digest, encoded
from tests.test_c41_combined_retry import plan_for, payload_for


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encoded(value))


def chain(path, events):
    previous = None
    rows = []
    for index, (event, value) in enumerate(events):
        row = dict(identity={'send': False}, sequence=index, previous=previous, event=event, value=value)
        row['sha256'] = digest(row)
        previous = row['sha256']
        rows.append(encoded(row))
    path.write_bytes(b'\n'.join(rows) + b'\n')


@pytest.fixture(autouse=True)
def no_network_or_operating_database(monkeypatch):
    def deny(*args, **kwargs):
        raise AssertionError('origin reader must not access network or an operating database')
    monkeypatch.setattr(socket.socket, 'connect', deny)
    monkeypatch.setattr(sqlite3, 'connect', deny)


def synthetic_completed(tmp_path):
    """Small internally consistent past run, never a financial/model execution."""
    run, runtime = tmp_path / 'original', tmp_path / 'runtime'
    run.mkdir()
    runtime.mkdir()
    plan = compile_model_plan(plan_for('kr', ('000001',)).cohort,
        topology='CANONICAL_PRODUCTION', execution_profile=SOL_HIGH_V2.contract)
    policy = b2_retry_binding(plan, ALL_MODEL_STAGE_TWO_RETRY_V2)
    journal = runtime / 'invocation-ledger' / plan.cohort.run_id / 'events.jsonl'
    ledger = ModelInvocationJournal(journal, plan_sha256=plan.sha256,
        maximum=policy['maximum'], b2_retry_policy=policy, retry_market='kr')
    accepted = {}
    consumer = run / 'results/unified-snapshot-runs' / plan.cohort.run_id
    consumer.mkdir(parents=True)
    source = dict(source_generation_id=plan.cohort.source_generation,
        stocks={'000001': {'market': 'kr', 'input_hashes': {'local': digest({})}}},
        prepared={'000001': {'mode': 'EVIDENCE_BASED'}}, markets={'kr': {}}, whole_source_sha256=digest('whole'))
    binding = dict(run_id=plan.cohort.run_id, source_generation=plan.cohort.source_generation,
        consumed_source_sha256=digest(source), market='kr', plan_sha256=plan.sha256,
        cohort_sha256=plan.cohort.sha256, cutoff=plan.cohort.cutoff,
        assessment_date=plan.cohort.assessment_date)
    snapshot = dict(contract='fixture-original', child_binding=binding,
                    collection={'monitoring_input': source})
    snapshot_path = consumer / 'snapshots' / (digest(snapshot) + '.json')
    write(snapshot_path, snapshot)
    outputs = {stage: {'generation_id': plan.cohort.run_id, 'rows': []} for stage in origin.STAGES}
    outputs['B2']['rows'] = {}
    for n, slot in enumerate(plan.slots):
        request = payload_for(plan, slot)
        scope = dict(plan_sha256=plan.sha256, cohort_sha256=plan.cohort.sha256,
            slot_id=slot.slot_id, market=slot.market, stage=slot.stage, batch_id=slot.batch_id,
            subjects=list(slot.subjects), security_ids=list(slot.security_ids),
            source_generation=slot.source_generation, execution_profile=slot.execution_profile,
            payload_sha256=request['payload_sha256'], build_receipt_sha256=digest(request),
            dependency_outputs={key: accepted[key] for key in slot.dependencies})
        ledger.transact('BIND', slot_id=slot.slot_id, scope=scope)
        prompt, schema = b'fixture prompt', b'{}'
        attempt = dict(attempt_id=f'fixture-{n:032d}', ordinal=1,
            prompt_sha256=sha256(prompt).hexdigest(), schema_sha256=sha256(schema).hexdigest())
        ledger.transact('CONSUME', slot_id=slot.slot_id, attempt=attempt)
        raw = encoded({'fixture_stage': slot.stage})
        pin = sha256(raw).hexdigest()
        ledger.transact('ACCEPT', slot_id=slot.slot_id, attempt_id=attempt['attempt_id'], output_sha256=pin)
        accepted[slot.slot_id] = pin
        directory = runtime / attempt['attempt_id']
        write(directory / 'production-authorization.json', dict(slot_scope=scope, attempt=attempt))
        write(directory / 'transport-receipt.json', dict(status='PASS', transport=dict(model_plan_scope=scope,
            transport_attempts=1, execution_policy=dict(retries=0, timeout_seconds=300))))
        write(directory / 'parent-exit.json', dict(status='WORKER_EXITED', child_reaped=True,
            worker_group_reaped=True, returncode=0, raw_bytes=len(raw), raw_sha256=pin))
        (directory / 'approved-input').mkdir()
        (directory / 'approved-input/prompt.txt').write_bytes(prompt)
        (directory / 'approved-input/provider-wire-schema.json').write_bytes(schema)
        (directory / 'raw-output.json').write_bytes(raw)
        if slot.stage == 'B2':
            request_path = consumer / 'b2/000001/request.json'
            write(request_path, dict(provider_request=request['payload'], request_sha256=request['payload_sha256']))
            artifact = dict(status='PASS', generation_id=plan.cohort.run_id,
                request_sha256=request['payload_sha256'], security_id=slot.security_ids[0],
                attempts=[dict(raw_sha256=pin, classification='ACCEPTED')])
            write(consumer / 'b2/000001/accepted.json', artifact)
            outputs['B2']['rows']['000001'] = dict(result=artifact)
        else:
            name = {'MARKET': 'market', 'CORE': 'core', 'A': 'pass-a', 'B': 'pass-b'}[slot.stage]
            request_path = consumer / slot.stage.lower() / 'canonical/sealed/requests' / name / 'kr' / 'batch-01/request-receipt.json'
            write(request_path, request)
            outputs[slot.stage]['rows'].append(dict(payload_sha256=request['payload_sha256'],
                raw_sha256=pin, subjects=list(slot.subjects)))
    messages = [dict(message_id='MARKET_KR', NO_SEND=True), dict(message_id='000001', NO_SEND=True)]
    outputs['RENDER'] = dict(messages=messages)
    outputs['VALIDATE'] = dict(content_sha256=digest(messages))
    for stage in origin.STAGES:
        write(consumer / stage.lower() / 'response.json', dict(status='PASS', stage=stage,
            run_id=plan.cohort.run_id, generation_id=plan.cohort.run_id,
            snapshot_sha256=digest(snapshot), output=outputs[stage]))
    stage_receipts = [dict(stage=s, status='PASS',
        response_sha256=digest(origin._json(consumer / s.lower() / 'response.json'))) for s in origin.STAGES]
    terminal = dict(stage_receipts=stage_receipts, status='RENDER_VERIFIED_NO_SEND', child_binding=binding, normal_messages_sent=False,
                    messages=messages, messages_sha256=digest(messages))
    write(consumer / 'intent.json', dict(child_binding=binding))
    write(consumer / 'terminal.json', terminal)
    write(run / 'terminal.json', terminal)
    write(run / 'intent.json', dict(session='2026-11-11', code_commit='synthetic-only'))
    frozen = dict(generation_id=plan.cohort.source_generation,
                  registration_receipt_sha256=digest('registration'), sessions={'kr': '2026-11-11'})
    write(run / 'source/production-frozen-source-plan.json', frozen)
    seal = dict(contract='production-source-collection-seal-v1', generation_id=plan.cohort.source_generation,
        source_plan_sha256=digest(frozen), files=corpus_index(run / 'source'),
        model_calls_before_seal=0, recollection_after_seal_allowed=False)
    seal['receipt_sha256'] = digest(seal)
    write(run / 'source-seal.json', seal)
    write(run / 'model-runtime-preflight.json', dict(runtime_root=str(runtime), journal_path=str(journal)))
    events = [('OPEN', {}), ('REGISTRATION', {'sha256': digest('capture')}),
        ('REGISTERED_SUBJECTS', dict(market='kr', subjects=['000001'])),
        ('PLAN', dict(market='kr', sha256=digest('source-plan'))), ('CAPTURE', {'market': 'kr'}),
        ('SOURCE', dict(market='kr', sha256=digest('source-admission'))),
        ('MODEL_PLAN', dict(sha256=plan.sha256, b2_retry_binding=policy)), ('STOP', {'reason': 'ORIGINAL_FINISHED'})]
    chain(run / 'campaign.jsonl', events)
    return run, runtime


def test_completed_original_admitted_without_original_writes(tmp_path):
    run, runtime = synthetic_completed(tmp_path)
    before = {str(p): p.read_bytes() for root in (run, runtime) for p in root.rglob('*') if p.is_file()}
    handle = origin.inspect_origin(original_run=run, original_runtime=runtime)
    proof = origin.verify_origin(handle, full_source=True)
    assert proof['subjects'] == ['000001'] and proof['original_physical_calls'] == 5
    assert proof['original_model_accepted'] == 5 and proof['NO_SEND'] is True
    assert proof['model_dispatch_authority'] is False and proof['original_authority_reusable'] is False
    assert proof['full_cohort_execution_ready'] is True
    assert before == {str(p): p.read_bytes() for root in (run, runtime) for p in root.rglob('*') if p.is_file()}


def test_original_and_memory_mutation_detected(tmp_path):
    run, runtime = synthetic_completed(tmp_path)
    handle = origin.inspect_origin(original_run=run, original_runtime=runtime)
    record = origin.origin_record(handle)
    record['source']['stocks']['000001']['market'] = 'us'
    with pytest.raises(ValueError, match='consumed_source_record_changed'):
        origin.verify_origin(handle)
    record['source']['stocks']['000001']['market'] = 'kr'
    terminal = record['terminal_path']
    terminal.write_bytes(terminal.read_bytes() + b'\n')
    with pytest.raises(ValueError, match='critical_original_bytes_changed'):
        origin.verify_origin(handle)


def test_redacted_snapshot_never_issues_live_origin(tmp_path):
    run, runtime = synthetic_completed(tmp_path)
    path, _ = origin._consumer_snapshot(run)
    doc = origin._json(path)
    doc['collection']['monitoring_input']['stocks']['000001']['market'] = '[REDACTED]'
    write(path, doc)
    with pytest.raises(ValueError, match='unmasked_consumed_source_hash_required'):
        origin.inspect_origin(original_run=run, original_runtime=runtime)


def test_source_seal_mismatch_not_resealed(tmp_path):
    run, runtime = synthetic_completed(tmp_path)
    (run / 'source/unlisted.json').write_text('{}')
    old_seal = (run / 'source-seal.json').read_bytes()
    with pytest.raises(ValueError, match='production_source_seal_changed'):
        origin.inspect_origin(original_run=run, original_runtime=runtime)
    assert (run / 'source-seal.json').read_bytes() == old_seal


def test_failed_or_inflight_terminal_not_completed_original(tmp_path):
    run, runtime = synthetic_completed(tmp_path)
    _, consumer = origin._consumer_snapshot(run)
    terminal = origin._json(consumer / 'terminal.json')
    terminal['status'] = 'FAILED_NO_SEND'
    write(consumer / 'terminal.json', terminal)
    with pytest.raises(ValueError, match='completed_no_send_original_required'):
        origin.inspect_origin(original_run=run, original_runtime=runtime)


def test_unknown_limit_seed_not_reconstructed(tmp_path):
    source = dict(prepared={'WRD': {'mode': 'UNKNOWN_LIMIT'}},
                  stocks={'WRD': {'market': 'us', 'input_hashes': {'local': digest({'original': 'private'})}}})
    limited, seeds = origin._limitation_seeds(source, tmp_path, set())
    assert limited == ['WRD'] and seeds == {}
    path = tmp_path / 'source/local-seeds/WRD.json'
    write(path, {'guessed_from_packet': True})
    assert origin._limitation_seeds(source, tmp_path, set())[1] == {}
    write(path, {'original': 'private'})
    assert origin._limitation_seeds(source, tmp_path, set())[1] == {'WRD': {'original': 'private'}}


def test_bound_context_checks_raw_and_canonical_hashes_separately(tmp_path):
    raw = '{"actual_holdings":null}'
    normalized = {'actual_holdings': None, 'choices': []}
    holder = dict(context=normalized, sha256=digest(normalized), allowed_states=[], calculations={})
    stock = {'handoff': {'untouched': True}, 'identity': {'ticker': '000001'}}
    context = dict(raw_json=raw, raw_sha256=sha256(raw.encode()).hexdigest(), payload=normalized,
                   sha256=digest(normalized))
    paths = [tmp_path / 'request.json', tmp_path / 'stock.json', tmp_path / 'transport.json']
    write(paths[0], dict(personal_context=context))
    write(paths[1], stock)
    write(paths[2], dict(holder_context=holder, stock_reference=stock,
        request_scope=dict(context_sha256=digest(normalized), stock_receipt_sha256=digest(stock),
                           analysis_as_of='2026-12-10T05:00:00Z', request_id='original')))
    recovered, unchanged, proof = origin._holder(*paths, set())
    assert recovered == holder and unchanged == stock
    assert proof['context_raw_sha256'] != proof['context_sha256']
    context['raw_json'] += ' '
    write(paths[0], dict(personal_context=context))
    with pytest.raises(ValueError, match='bound_stock_or_holder_context_changed'):
        origin._holder(*paths, set())


def test_export_audit_never_issues_execution_authority_and_rejects_traversal(tmp_path):
    root = tmp_path / 'export'
    root.mkdir()
    data = b'{"masked":"[REDACTED]"}'
    path = root / 'METADATA/evidence.json'
    path.parent.mkdir()
    path.write_bytes(data)
    write(root / 'RUNS.json', {})
    row = dict(archive_path='METADATA/evidence.json', status='REDACTED',
        archived_bytes=len(data), archived_sha256=sha256(data).hexdigest(),
        original_bytes=100, original_sha256=digest('original'))
    manifest = root / 'ORIGINAL_FILES.csv'
    def save(value):
        with manifest.open('w', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=list(value))
            writer.writeheader()
            writer.writerow(value)
    save(row)
    audit = origin.inspect_export(root)
    assert audit['status'] == 'PASS' and audit['live_execution_eligible'] is False
    assert audit['original_source_hash_verified'] is False
    with pytest.raises(ValueError, match='live_verified_original_required'):
        origin.verify_origin(audit)
    save(dict(row, archive_path='../evidence.json'))
    with pytest.raises(ValueError, match='export_manifest_unsafe_path'):
        origin.inspect_export(root)


def test_opaque_constructor_and_symlink_are_rejected(tmp_path):
    with pytest.raises(ValueError, match='verified_original_issuance_required'):
        origin.QualityComparisonOrigin()
    original = tmp_path / 'original'
    original.mkdir()
    link = tmp_path / 'alias'
    link.symlink_to(original, target_is_directory=True)
    with pytest.raises(ValueError, match='symlink_denied'):
        origin.inspect_origin(original_run=link, original_runtime=original)
