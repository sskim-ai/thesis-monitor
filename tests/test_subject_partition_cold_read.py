"""Cold readback against real stage storage and both invocation ledgers.

All source admission and model bytes are synthetic. No readback, hash,
partition, stage-storage or render gate is replaced. Every detail is omitted
after a local CORE/A output rejection, so these cases need no fake B2 owner.
"""
from copy import deepcopy
from hashlib import sha256
import json

import pytest

from app.services.model_invocation_journal import read_invocation_journal
from app.services.model_subject_partition import CONTRACT as PARTITION, partition_omissions
from app.services.model_timeout_retry import dependency_skips, read_no_send_partition
from app.services.monitoring_summary import summary_message, telegram_message_parts
from app.services.regular_summary_presentation import REGULAR_ACTION_SUMMARY_V2, project_regular_summary
from app.services.research_no_send_run import PARTIAL, RESEARCH_STAGES
from app.services.research_request_storage import save_stage_request
from app.services.unified_run_artifacts import durable_bytes, durable_json
from app.services.unified_runtime_v2 import CONTRACT, StageResultV2
from app.services.unified_snapshot_contract import digest, encoded
from tests import test_c41_combined_retry as requests
from tests import test_retained_regular_resume as retained_fixture
from tests.test_c41_combined_retry import offline as offline
from tests.test_model_retry_v2 import admitted
from tests.test_subject_partition_schedule import SUBJECTS, attempt_for, request_for


def _cycle(tmp_path, *, retained=False, form_failure=False,
           form_failure_raw=b'{not-json', core_output_projection=None):
    if retained:
        plan, budget, _, original = retained_fixture.admitted(tmp_path)
        rejected_stage = 'A'
    else:
        plan, budget, _ = admitted(tmp_path, SUBJECTS, core=True)
        original, rejected_stage = None, 'CORE'
    cycle = tmp_path/'runtime'/'cycles'/plan.cohort.run_id
    rows = {stage: [] for stage in ('MARKET', 'CORE', 'A', 'B')}
    partitions, retained_paths = [], []
    for number, slot in enumerate(plan.slots, 1):
        skipped = dependency_skips(budget.b2_retry_policy, budget.exhausted,
                                   budget.core_completed, budget.subject_partitions)
        if slot.slot_id in skipped:
            continue
        inherited = slot.slot_id in budget.retained_slots
        request = requests.payload_for(plan, slot) if inherited else request_for(plan, budget, slot)
        if slot.stage == 'CORE' and core_output_projection is not None:
            request['output_projection'] = deepcopy(core_output_projection)
        scope = budget.bind_stage(slot.stage, request)
        batch = 1 if slot.stage == 'MARKET' else slot.batch_id
        folder = cycle/slot.stage.lower()/f'model-{batch}'
        output = {'accepted': slot.slot_id} if inherited else {'synthetic': slot.slot_id, 'subjects': scope['subjects']}
        raw = encoded(output)
        row = dict(batch=batch, subjects=scope['subjects'], output=output,
                   payload_sha256=request['payload_sha256'], raw_sha256=sha256(raw).hexdigest())
        if 'output_projection' in request:
            row['output_projection'] = deepcopy(request['output_projection'])
        if inherited:
            retained_fixture.inherit(budget, slot, scope)
            lineage = retained_fixture.lineage(budget.retained_slots[slot.slot_id], plan.cohort.run_id)
            durable_bytes(folder/'retained-response.raw', raw, exclusive=True)
            durable_json(folder/'retained-revalidation.json', dict(status='RETAINED_REVALIDATED',
                lineage=lineage, lineage_sha256=digest(lineage), raw_sha256=lineage['output_sha256'],
                new_model_invocations=0), exclusive=True)
            retained_paths.append((slot.stage, folder, row))
        else:
            attempt = attempt_for(number)
            budget.consume(None, slot.stage, request['payload_sha256'], slot_scope=scope, attempt=attempt)
            if slot.stage == rejected_stage:
                folder = folder/'attempt-1'
                rejected = {t: dict(classification='RESPONSE_FORM_FAILURE' if form_failure else 'SEMANTIC_REJECT',
                                   errors=['synthetic local output rejection']) for t in scope['subjects']}
                if form_failure:
                    raw = form_failure_raw
                    row.update(output=None, raw_sha256=sha256(raw).hexdigest())
                validation = dict(contract='subject-output-validation-v1', stage=slot.stage,
                    request_sha256=request['payload_sha256'], requested_subjects=scope['subjects'],
                    accepted_subjects=[], rejected=rejected)
                proof = dict(contract=PARTITION, stage=slot.stage, slot_id=slot.slot_id,
                    request_sha256=request['payload_sha256'], response_sha256=sha256(raw).hexdigest(),
                    validation_receipt_sha256=digest(validation), attempt_id=attempt['attempt_id'], attempts=1,
                    prompt_sha256=attempt['prompt_sha256'], schema_sha256=attempt['schema_sha256'],
                    requested_subjects=scope['subjects'], accepted_subjects=[], rejected=rejected)
                budget.record_subject_partition(slot.slot_id, proof)
                row.update(subject_partition=proof, subject_validation_sha256=digest(validation),
                           response_form_failure=form_failure)
                durable_bytes(folder/'response.raw', raw, exclusive=True)
                durable_json(folder/'subject-partition.json', proof, exclusive=True)
                durable_json(folder/'partition-validation.json', validation, exclusive=True)
                durable_json(folder/'receipt.json', dict(classification='REJECTED_OUTPUT',
                    raw_sha256=proof['response_sha256'], subject_partition_sha256=digest(proof),
                    request_sha256=proof['request_sha256'], ordinal=1), exclusive=True)
                partitions.append((slot.stage, folder, row))
            else:
                budget.record_acceptance(slot.slot_id, payload_sha256=request['payload_sha256'],
                                         output_sha256=sha256(raw).hexdigest())
        rows[slot.stage].append(row)
    journal = read_invocation_journal(budget.journal.path.read_bytes())
    omissions = partition_omissions(plan, journal['subject_partitions'], journal['bound'], journal['attempts'])
    subjects = plan.cohort.market_subjects['us']
    assert set(omissions) == set(subjects)
    b2 = dict(rows={}, unissued=omissions)
    market = dict(message_id='MARKET_US', generation_id=plan.cohort.run_id,
                  plan_sha256=digest('synthetic market plan'), text='Synthetic market message')
    roster = dict(market='us', generation=plan.cohort.run_id,
                  rows=[dict(ticker=t, preopen={}) for t in subjects])
    roster['sha256'] = digest(roster)
    context = project_regular_summary(market='us', generation=plan.cohort.run_id, subjects=subjects,
        roster=roster, market_decision=dict(market='US', regime='MIXED'), cores={}, decisions={}, b2_rows={},
        presentation_version=REGULAR_ACTION_SUMMARY_V2)
    summary = summary_message(market='us', generation=plan.cohort.run_id, subjects=subjects,
        messages=[], omitted=omissions, completed=plan.cohort.assessment_date, cutoff=plan.cohort.cutoff,
        market_message=market, presentation_version=REGULAR_ACTION_SUMMARY_V2, regular_context=context)
    messages = [market, summary]
    for message in messages:
        message.update(NO_SEND=True, telegram_parts=telegram_message_parts(message))
    outputs = {stage: dict(rows=rows[stage], unissued=omissions if stage == rejected_stage else {})
               for stage in rows}
    outputs.update(B2=b2, VALIDATE=dict(content_sha256=digest(messages)), RENDER=dict(messages=messages))
    binding = dict(run_id=plan.cohort.run_id, source_generation=plan.cohort.source_generation,
        assessment_date=plan.cohort.assessment_date, plan_sha256=plan.sha256, market='us', cutoff=plan.cohort.cutoff,
        include_summary=True, summary_presentation_version=REGULAR_ACTION_SUMMARY_V2,
        message_ids=['MARKET_US', 'SUMMARY_US', *subjects])
    return dict(cycle=cycle, plan=plan, budget=budget, outputs=outputs, binding=binding,
                partitions=partitions, retained_paths=retained_paths, journal=journal, original=original)


def _seal_stages(case):
    """Bind all outer receipts, even when testing a forged inner output row."""
    plan, cycle, binding = case['plan'], case['cycle'], case['binding']
    snapshot = dict(child_binding=binding, collection=dict(market='us',
        production_envelope=dict(generation_id=plan.cohort.run_id),
        monitoring_input=dict(source_generation_id=plan.cohort.source_generation)))
    inputs, receipts = {}, []
    for stage in RESEARCH_STAGES:
        request = dict(contract=CONTRACT, run_id=plan.cohort.run_id, stage=stage,
            snapshot_sha256=digest(snapshot), configuration_sha256=digest('synthetic configuration'),
            snapshot=deepcopy(snapshot), inputs=deepcopy(inputs))
        stored = save_stage_request(cycle, request)
        response = StageResultV2(run_id=plan.cohort.run_id, generation_id=plan.cohort.run_id,
            snapshot_sha256=digest(snapshot), request_sha256=digest(request), stage=stage,
            status='PASS', output=case['outputs'][stage]).model_dump(mode='json')
        durable_json(cycle/stage.lower()/'response.json', response, exclusive=True)
        receipts.append(dict(stage=stage, status='PASS', **stored, response_sha256=digest(response)))
        inputs[stage] = response
    messages = case['outputs']['RENDER']['messages']
    terminal = dict(status=PARTIAL, normal_messages_sent=False, failure_notifications_sent=False,
        child_binding=binding, stage_receipts=receipts, messages=messages, messages_sha256=digest(messages),
        unissued=case['outputs']['B2']['unissued'],
        model_acceptances=dict(approved_max_invocations=case['budget'].maximum))
    durable_json(cycle/'terminal.json', terminal, exclusive=True)


def _read(case):
    return read_no_send_partition(case['cycle'], plan=case['plan'],
                                  invocation_journal=case['budget'].journal.path)


@pytest.mark.parametrize('form_failure', (False, True))
def test_cold_real_stage_storage_accepts_local_output_omission(tmp_path, form_failure):
    case = _cycle(tmp_path, form_failure=form_failure)
    _seal_stages(case)
    before = case['budget'].journal.path.read_bytes()
    result = _read(case)
    assert result['status'] == PARTIAL and result['count'] == 2 and result['expected'] == 8
    assert result['unissued'] == list(SUBJECTS)
    assert result['physical_attempts'] == 3 and result['timeout_retries'] == 0
    assert case['budget'].journal.path.read_bytes() == before
    assert case['budget'].run_ledger.state()['http_total'] == 0


@pytest.mark.parametrize('field', ('subject_partition', 'output', 'raw_sha256', 'payload_sha256',
                                  'subjects', 'response_form_failure', 'subject_validation_sha256'))
def test_cold_rejects_resealed_stage_row_disagreeing_with_original_proof(tmp_path, field):
    case = _cycle(tmp_path)
    row = case['partitions'][0][2]
    if field == 'subject_partition':
        row[field] = dict(row[field], response_sha256=digest('forged raw'))
    elif field == 'output':
        row[field] = dict(row[field], forged='not in original raw')
    elif field == 'subjects':
        row[field] = list(reversed(row[field]))
    elif field == 'response_form_failure':
        row[field] = True
    else:
        row[field] = digest('forged '+field)
    # All containing response/request/terminal hashes are recomputed. The
    # subject-partition/raw cross-check, not a stale outer hash, must stop it.
    _seal_stages(case)
    with pytest.raises(ValueError, match='research_cold_subject_partition_row_drift'):
        _read(case)


@pytest.mark.parametrize('filename', ('response.raw', 'subject-partition.json',
                                     'partition-validation.json', 'receipt.json'))
def test_cold_rejects_original_partition_artifact_mutation(tmp_path, filename):
    case = _cycle(tmp_path)
    _seal_stages(case)
    path = case['partitions'][0][1]/filename
    if filename == 'response.raw':
        path.write_bytes(path.read_bytes()+b' ')
    else:
        value = json.loads(path.read_bytes())
        value['request_sha256'] = digest('changed request')
        path.write_bytes(encoded(value))
    with pytest.raises(ValueError, match='model_subject_partition_artifact_drift'):
        _read(case)


def test_cold_retained_market_and_five_core_allow_fresh_a_omissions(tmp_path):
    case = _cycle(tmp_path, retained=True)
    _seal_stages(case)
    original = case['original'].read_bytes()
    result = _read(case)
    assert result['status'] == PARTIAL and result['count'] == 2 and result['expected'] == 16
    assert len(result['unissued']) == 14 and result['physical_attempts'] == 5
    assert len(case['journal']['inherited']) == 6
    assert {s for s, _, _ in case['retained_paths']} == {'MARKET', 'CORE'}
    assert {s for s, _, _ in case['partitions']} == {'A'}
    assert result['timeout_retries'] == 0 and case['original'].read_bytes() == original
    assert case['budget'].run_ledger.state()['http_total'] == 0


@pytest.mark.parametrize('field', ('output', 'raw_sha256', 'payload_sha256'))
def test_cold_rejects_resealed_retained_row_disagreeing_with_lineage(tmp_path, field):
    case = _cycle(tmp_path, retained=True)
    row = case['retained_paths'][0][2]
    row[field] = {'forged': True} if field == 'output' else digest('forged '+field)
    _seal_stages(case)
    with pytest.raises(ValueError, match='research_cold_retained_artifact_drift'):
        _read(case)


@pytest.mark.parametrize('fault', ('original_raw', 'receipt_lineage', 'receipt_raw_sha256'))
def test_cold_rejects_retained_raw_or_revalidation_lineage_mutation(tmp_path, fault):
    case = _cycle(tmp_path, retained=True)
    _seal_stages(case)
    folder = case['retained_paths'][0][1]
    if fault == 'original_raw':
        path = folder/'retained-response.raw'
        path.write_bytes(path.read_bytes()+b' ')
    else:
        path = folder/'retained-revalidation.json'
        receipt = json.loads(path.read_bytes())
        if fault == 'receipt_lineage':
            receipt['lineage']['new_execution_generation'] = 'ORIGINAL_FAILED'
            receipt['lineage_sha256'] = digest(receipt['lineage'])
        else:
            receipt['raw_sha256'] = digest('changed raw')
        path.write_bytes(encoded(receipt))
    with pytest.raises(ValueError, match='research_cold_retained_artifact_drift'):
        _read(case)
