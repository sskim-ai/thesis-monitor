"""Independent checks of row partitioning, request custody and cold diagnostics."""
from copy import deepcopy
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest

from app.services.contract_schema_validation import validate_json_schema
from app.services.model_subject_partition import (
    CONTRACT, OUTPUT_KEYS, ResponseValidationError, split_subject_output,
    validate_subject_partition, verify_partition_files,
)
from app.services.production_monitoring_session import ProductionMonitoringSession
from app.services.production_runtime_bridge import ProductionRuntimeBridgeV1
from app.services.unified_snapshot_contract import digest

SUBJECTS = ['AAA', 'BBB', 'CCC']


def row_schema():
    return dict(type='object', properties={'judgment': {'type': 'string'}},
                required=['judgment'], additionalProperties=False)


def schema_for(stage, subjects=SUBJECTS, limited=()):
    ordinary = [t for t in subjects if t not in limited]
    properties = {OUTPUT_KEYS[stage]: dict(type='object',
        properties={t: row_schema() for t in ordinary}, required=ordinary, additionalProperties=False)}
    if limited:
        properties['limits'] = dict(type='object', properties={t:row_schema() for t in limited},
                                   required=list(limited), additionalProperties=False)
    return dict(type='object', properties=properties, required=list(properties), additionalProperties=False)


def response_for(stage, subjects=SUBJECTS):
    return {OUTPUT_KEYS[stage]: {t: {'judgment': 'good'} for t in subjects}}


def _json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False))


def session_for(tmp_path, stage, monkeypatch):
    """Inert source admission; production accept and hash checks are exercised."""
    from app.services import production_monitoring_session as owner

    session = ProductionMonitoringSession.__new__(ProductionMonitoringSession)
    session._verify_native_source = lambda: None
    session._manual_source_owner = None
    session._accepted_batches, session._failed_batches = set(), set()
    session.batch_local_dependencies = True
    session.sealed = tmp_path/'sealed'
    session.cores, session.arows, session.brows = {}, {}, {}
    session.valuation_method_bundles = {}
    session.limits = {key:{} for key in ('core', 'pass-a', 'pass-b')}
    session.unissued = {}
    session._pending_output = None
    schema = schema_for(stage)
    payload = dict(input={'source': 'synthetic'}, prompt='frozen', response_schema=schema)
    request = dict(market='us', batch=1, subjects=SUBJECTS[:], directory=str(tmp_path/'request'),
                   payload=payload, payload_sha256=digest(payload), internal_schema_sha256=digest(schema))
    _json(tmp_path/'request/internal-semantic-schema.json', schema)
    _json(tmp_path/'request/subject-context.json', payload['input'])
    session.captured = {stage: [request]}
    calls = []

    def model_domain(self, spec, original_request):
        ticker, = spec['subjects']
        calls.append(ticker)
        pending = self._pending_output
        assert pending[1] == spec and pending[2] == original_request
        raw = pending[3][OUTPUT_KEYS[stage]][ticker]
        store = getattr(self, {'CORE':'cores', 'A':'arows', 'B':'brows'}[stage])
        store[ticker] = deepcopy(raw)
        if raw['judgment'] == 'reject':
            raise ResponseValidationError(['SYNTHETIC_OUTPUT_REF_MISMATCH'])
        if raw['judgment'] == 'custody_drift':
            raise ValueError('synthetic_source_owner_drift')

    monkeypatch.setattr(owner.domain.CanonicalMonitoringDomain,
                        {'CORE':'core', 'A':'pass_a', 'B':'pass_b'}[stage], model_domain)
    return session, request, calls


@pytest.mark.parametrize('stage', ['CORE', 'A', 'B'])
@pytest.mark.parametrize('bad_kind', ['semantic', 'schema'])
def test_actual_accept_keeps_two_good_rows_and_omits_only_bad_row(tmp_path, monkeypatch, stage, bad_kind):
    session, request, calls = session_for(tmp_path, stage, monkeypatch)
    output = response_for(stage)
    output[OUTPUT_KEYS[stage]]['BBB'] = {'judgment':'reject'} if bad_kind=='semantic' else {}
    original = deepcopy(output)
    report = session.accept(stage, request, output, isolate_output=True)
    assert report['accepted_subjects'] == ['AAA', 'CCC']
    assert set(report['rejected']) == {'BBB'}
    assert report['rejected']['BBB']['classification'] == (
        'SEMANTIC_REJECT' if bad_kind=='semantic' else 'PROVIDER_SCHEMA_FAILURE')
    assert set(getattr(session, {'CORE':'cores', 'A':'arows', 'B':'brows'}[stage])) == {'AAA', 'CCC'}
    assert calls == (SUBJECTS if bad_kind=='semantic' else ['AAA','CCC'])
    assert output == original
    assert session._pending_output is None
    with pytest.raises(ValueError, match='response_scope_or_duplicate'):
        session.accept(stage, request, output, isolate_output=True)


@pytest.mark.parametrize('stage', ['CORE', 'A', 'B'])
def test_invalid_batch_json_is_bounded_to_the_requested_batch(tmp_path, monkeypatch, stage):
    session, request, calls = session_for(tmp_path, stage, monkeypatch)
    report = session.accept(stage, request, None, isolate_output=True, response_form_failure=True)
    assert not report['accepted_subjects'] and set(report['rejected']) == set(SUBJECTS)
    assert {row['classification'] for row in report['rejected'].values()} == {'RESPONSE_FORM_FAILURE'}
    assert calls == []


@pytest.mark.parametrize('fault', ['source', 'payload', 'schema', 'context', 'owner'])
def test_input_custody_and_unknown_owner_failures_are_never_row_rejections(tmp_path, monkeypatch, fault):
    session, request, calls = session_for(tmp_path, 'A', monkeypatch)
    output = response_for('A')
    if fault == 'source':
        session._verify_native_source = lambda: (_ for _ in ()).throw(ValueError('synthetic_source_drift'))
    elif fault == 'payload':
        request['payload']['prompt'] = 'changed'
    elif fault == 'schema':
        _json(tmp_path/'request/internal-semantic-schema.json', dict(type='string'))
    elif fault == 'context':
        _json(tmp_path/'request/subject-context.json', {'source':'changed'})
    else:
        output['classifications']['BBB']['judgment'] = 'custody_drift'
    with pytest.raises(ValueError):
        session.accept('A', request, output, isolate_output=True)
    assert ('A', 1) not in session._accepted_batches
    assert not (tmp_path/'sealed/validated/A/1/subject-validation.json').exists()
    if fault != 'owner':
        assert calls == []


@pytest.mark.parametrize('stage', ['CORE', 'A', 'B'])
def test_unknown_output_key_or_extra_ticker_cannot_be_silently_discarded(stage):
    schema = schema_for(stage)
    output = response_for(stage)
    output[OUTPUT_KEYS[stage]]['UNREQUESTED'] = {'judgment':'good'}
    good, bad = split_subject_output(stage, output, schema, SUBJECTS, validate_json_schema)
    assert not good and set(bad) == set(SUBJECTS)
    output = response_for(stage)
    output['unknown_root'] = {}
    good, bad = split_subject_output(stage, output, schema, SUBJECTS, validate_json_schema)
    assert not good and set(bad) == set(SUBJECTS)


def test_limitation_root_stays_distinct_from_an_ordinary_output_row():
    schema = schema_for('A', limited=['BBB'])
    output = {'classifications': {'AAA': {'judgment':'good'}, 'CCC': {'judgment':'good'}},
              'limits': {'BBB': {'judgment':'limited'}}}
    ready, rejected = split_subject_output('A', output, schema, SUBJECTS, validate_json_schema)
    assert not rejected and list(ready) == SUBJECTS
    assert ready['BBB'] == {'classifications': {}, 'limits': {'BBB': {'judgment':'limited'}}}
    assert ready['AAA'] == {'classifications': {'AAA': {'judgment':'good'}}, 'limits': {}}


@pytest.mark.parametrize('model_output', [None, [], response_for('A')])
def test_invalid_caller_subject_schema_is_not_a_model_error(model_output):
    schema = schema_for('A', subjects=['AAA', 'BBB'])
    with pytest.raises(ValueError, match='request_schema_coverage'):
        split_subject_output('A', model_output, schema, SUBJECTS, validate_json_schema)


def proof_for(stage='A'):
    attempt = dict(attempt_id='fixture-'+'a'*32, ordinal=1,
                   prompt_sha256=digest('prompt'), schema_sha256=digest('schema'))
    proof = dict(contract=CONTRACT, stage=stage, slot_id=digest('slot'),
        request_sha256=digest('request'), response_sha256=digest('response'),
        validation_receipt_sha256=digest('validation'), attempt_id=attempt['attempt_id'],
        attempts=1, prompt_sha256=attempt['prompt_sha256'], schema_sha256=attempt['schema_sha256'],
        requested_subjects=SUBJECTS[:], accepted_subjects=['AAA','CCC'],
        rejected={'BBB': {'classification':'SEMANTIC_REJECT', 'errors':['invalid ref']}})
    return proof, attempt


@pytest.mark.parametrize('field', ['request_sha256','prompt_sha256','schema_sha256','attempt_id',
                                   'requested_subjects','accepted_subjects','attempts'])
def test_partition_proof_rejects_scope_or_attempt_drift(field):
    proof, attempt = proof_for()
    value = deepcopy(proof)
    if field.endswith('sha256'): value[field] = digest('wrong')
    elif field == 'attempt_id': value[field] = 'changed'
    elif field == 'requested_subjects': value[field] = ['AAA','BBB','FOREIGN']
    elif field == 'accepted_subjects': value[field] = ['AAA','BBB','CCC']
    else: value[field] = 2
    with pytest.raises(ValueError):
        validate_subject_partition(value, attempt, payload_sha256=proof['request_sha256'],
                                   subjects=SUBJECTS, stage='A')


def test_restore_row_revalidates_the_partition_and_detects_diagnostic_drift(tmp_path, monkeypatch):
    first, request, _ = session_for(tmp_path/'first', 'A', monkeypatch)
    output = response_for('A'); output['classifications']['BBB']['judgment'] = 'reject'
    report = first.accept('A', request, output, isolate_output=True)
    proof, attempt = proof_for()
    proof.update(request_sha256=request['payload_sha256'], validation_receipt_sha256=digest(report),
                 rejected=report['rejected'])
    slot = SimpleNamespace(slot_id=proof['slot_id'], stage='A')
    budget = SimpleNamespace(subject_partitions={proof['slot_id']:proof},
        plan=SimpleNamespace(all_slots=[slot]),
        bound={proof['slot_id']: {'payload_sha256':request['payload_sha256'], 'subjects':SUBJECTS}},
        attempts={proof['slot_id']:[attempt]})
    row = dict(output=output, subject_validation_sha256=digest(report), subject_partition=proof,
               raw_sha256=proof['response_sha256'])
    second, captured, _ = session_for(tmp_path/'second', 'A', monkeypatch)
    ProductionRuntimeBridgeV1._restore_row(second, 'A', captured, row, budget, proof['slot_id'])
    assert set(second.arows) == {'AAA','CCC'} and set(second.unissued) == {'BBB'}
    third, captured, _ = session_for(tmp_path/'third', 'A', monkeypatch)
    changed = deepcopy(row); changed['subject_validation_sha256'] = digest('different')
    with pytest.raises(ValueError, match='subject_validation_changed'):
        ProductionRuntimeBridgeV1._restore_row(third, 'A', captured, changed, budget, proof['slot_id'])


@pytest.mark.parametrize('artifact', ['response.raw','partition-validation.json','subject-partition.json','receipt.json'])
def test_cold_partition_diagnostics_reject_recorded_binding_changes(tmp_path, artifact):
    proof, _ = proof_for()
    raw = b'{"classifications":{}}'
    validation = dict(contract='subject-output-validation-v1', stage=proof['stage'],
                      request_sha256=proof['request_sha256'], requested_subjects=proof['requested_subjects'],
                      accepted_subjects=proof['accepted_subjects'], rejected=proof['rejected'])
    proof.update(response_sha256=sha256(raw).hexdigest(), validation_receipt_sha256=digest(validation))
    (tmp_path/'response.raw').write_bytes(raw)
    _json(tmp_path/'subject-partition.json', proof)
    _json(tmp_path/'partition-validation.json', validation)
    _json(tmp_path/'receipt.json', dict(classification='PARTIAL_OUTPUT', raw_sha256=proof['response_sha256'],
                                      subject_partition_sha256=digest(proof),
                                      request_sha256=proof['request_sha256'], ordinal=proof['attempts']))
    assert verify_partition_files(tmp_path, proof) == validation
    path = tmp_path/artifact
    if artifact == 'response.raw': path.write_bytes(raw+b' ')
    else:
        value = json.loads(path.read_text())
        if artifact == 'receipt.json': value['classification'] = 'ACCEPTED'
        else: value['unexpected_change'] = True
        _json(path, value)
    with pytest.raises(ValueError):
        verify_partition_files(tmp_path, proof)
