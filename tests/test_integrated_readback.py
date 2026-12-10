"""Cold artifact integrity with real plans, journals, storage and B/B2 owners.

The Source-view fixture and model bytes are fictional. No model or financial
request is made, and none of these tests certifies a Mac live comparison.
"""
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
import socket
import sqlite3
from types import SimpleNamespace

import pytest

from app.services.analysis_topology import BUSINESS, DECISION, INTEGRATED, INTEGRATED_CONTRACT, research_stages
from app.services.integrated_readback import read_integrated_partition
from app.services.integrated_runtime import _bind_render_rows
from app.services.model_execution_plan import compile_model_plan, CORE_SINGLETON_RETRY_V2
from app.services.model_invocation_journal import ModelInvocationJournal
from app.services.model_subject_partition import partition_omissions
from app.services.model_timeout_retry import (
    ALL_MODEL_STAGE_TWO_RETRY_V2, b2_retry_binding, read_no_send_partition, timeout_omissions,
)
from app.services.production_monitoring_session import frozen_context_prompt
from app.services.research_no_send_run import PARTIAL, TERMINAL
from app.services.research_request_storage import save_stage_request
from app.services.unified_runtime_v2 import StageResultV2
from app.services.unified_snapshot_contract import digest, encoded
from app.services.vnext_execution_profile import SOL_HIGH_V2
from tests.test_core_singleton_plan import plan_for, _attempt, _scope
from tests.test_integrated_model_plan import _timeout
from tests.test_integrated_runtime import accepted_decision_fixture


@pytest.fixture(autouse=True)
def no_external_work(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('cold readback tests forbid network and operating databases')
    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.setattr(sqlite3, 'connect', denied)


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encoded(value) + b'\n')


def cold_fixture(monkeypatch, tmp_path, *, market_timeout=False, decision_outcome='PASS', business_skip=False):
    session, ticker, prepared, _, _ = accepted_decision_fixture(monkeypatch)
    old = plan_for(1).cohort
    subject = replace(old.subjects[0], ticker=ticker)
    cohort = replace(old, run_id=session.gen, source_generation=session.source_gen, subjects=(subject,))
    plan = compile_model_plan(cohort, topology=INTEGRATED, batch_local_dependencies=True,
        core_timeout_retry_mode=CORE_SINGLETON_RETRY_V2, execution_profile=SOL_HIGH_V2.contract)
    retry = b2_retry_binding(plan, ALL_MODEL_STAGE_TWO_RETRY_V2)
    cycle = tmp_path / plan.cohort.run_id
    journal_path = tmp_path / 'model-journal.jsonl'
    journal = ModelInvocationJournal(journal_path, plan_sha256=plan.sha256,
        maximum=retry['maximum'], b2_retry_policy=retry)
    model_rows = {'MARKET': [], BUSINESS: [], DECISION: []}
    serial = 0

    def state():
        return journal.transact('OPEN')

    for slot in plan.slots:
        if slot.stage == DECISION and business_skip:
            continue
        scope = _scope(plan, retry, slot, state())
        if slot.stage == DECISION:
            payload = dict(prompt=frozen_context_prompt('investment-decision', prepared['prompt'], prepared['context']),
                input=prepared['context'], response_schema=prepared['provider_schema'])
            scope['payload_sha256'] = digest(payload)
        journal.transact('BIND', slot_id=slot.slot_id, scope=scope)
        timeout_count = (1 if slot.stage == 'MARKET' and market_timeout or slot.stage == BUSINESS and business_skip else
                         3 if slot.stage == DECISION and decision_outcome == 'TIMEOUT' else 0)
        final_ordinal = timeout_count if timeout_count == 3 or slot.stage == BUSINESS and business_skip else timeout_count + 1
        for ordinal in range(1, final_ordinal + 1):
            serial += 1
            attempt = _attempt(serial, ordinal)
            if ordinal > 1:
                previous = state()['attempts'][slot.slot_id][0]
                attempt.update(prompt_sha256=previous['prompt_sha256'], schema_sha256=previous['schema_sha256'])
            journal.transact('CONSUME' if ordinal == 1 else 'RETRY_ATTEMPT',
                slot_id=slot.slot_id, attempt=attempt)
            relative = ticker if slot.stage == DECISION else f'model-{slot.batch_id or 1}'
            artifact_ordinal = 1 if slot.stage == 'MARKET' else ordinal
            folder = cycle / slot.stage.lower() / relative / f'attempt-{artifact_ordinal}'
            receipt = dict(request_sha256=scope['payload_sha256'], classification='INTENT', ordinal=artifact_ordinal)
            _write(folder / 'intent.json', receipt)
            if ordinal <= timeout_count:
                proof = _timeout(attempt)
                journal.transact('TIMEOUT_CONFIRMED', slot_id=slot.slot_id, proof=proof)
                if slot.stage != 'MARKET':
                    _write(folder / 'receipt.json', dict(receipt, classification='TRANSPORT_FAILURE',
                        error_type='ModelTransportError'))
                continue
            receipt['execution_observation'] = dict(stage=slot.stage, attempt=ordinal,
                invocation=attempt['attempt_id'], request_sha256=scope['payload_sha256'],
                prompt_sha256=attempt['prompt_sha256'], schema_sha256=attempt['schema_sha256'])
            output = (deepcopy(session.integrated_raw[ticker]) if slot.stage == DECISION else
                      {'fixture_stage': slot.stage, 'subjects': list(slot.subjects)})
            if slot.stage == DECISION and decision_outcome == 'REJECT':
                output = {'fictional_invalid_response': True}
            raw = encoded(output) + b'\n'
            (folder / 'response.raw').write_bytes(raw)
            raw_sha = hashlib.sha256(raw).hexdigest()
            row = dict(batch=1 if slot.stage == 'MARKET' else slot.batch_id,
                subjects=list(slot.subjects), output=output,
                payload_sha256=scope['payload_sha256'], raw_sha256=raw_sha)
            report = None
            if slot.stage in (BUSINESS, DECISION):
                rejected = ({ticker: dict(classification='SEMANTIC_REJECT', errors=['fictional_bad_response'])}
                    if decision_outcome == 'REJECT' and slot.stage == DECISION else {})
                report = dict(contract='subject-output-validation-v1', stage=slot.stage, batch=slot.batch_id,
                    request_sha256=scope['payload_sha256'], requested_subjects=list(slot.subjects),
                    accepted_subjects=[] if rejected else list(slot.subjects), rejected=rejected)
                _write(folder / 'partition-validation.json', report)
                row.update(subject_validation_sha256=digest(report), response_form_failure=False)
            if report and report['rejected']:
                proof = dict(contract='model-subject-partition-v1', stage=slot.stage, slot_id=slot.slot_id,
                    request_sha256=scope['payload_sha256'], response_sha256=raw_sha,
                    validation_receipt_sha256=digest(report), attempt_id=attempt['attempt_id'], attempts=ordinal,
                    prompt_sha256=attempt['prompt_sha256'], schema_sha256=attempt['schema_sha256'],
                    requested_subjects=list(slot.subjects), accepted_subjects=[], rejected=report['rejected'])
                _write(folder / 'subject-partition.json', proof)
                _write(folder / 'receipt.json', dict(receipt, classification='REJECTED_OUTPUT',
                    raw_sha256=raw_sha, subject_partition_sha256=digest(proof)))
                journal.transact('SUBJECT_PARTITION', slot_id=slot.slot_id, proof=proof)
                row['subject_partition'] = proof
            else:
                _write(folder / 'receipt.json', dict(receipt, classification='ACCEPTED', raw_sha256=raw_sha))
                journal.transact('ACCEPT', slot_id=slot.slot_id, attempt_id=attempt['attempt_id'], output_sha256=raw_sha)
            model_rows[slot.stage].append(row)
        if timeout_count == 3:
            journal.transact('RETRY_EXHAUSTED', slot_id=slot.slot_id)
        if slot.stage == BUSINESS and business_skip:
            child, = [s for s in plan.core_recovery_slots if s.retry_of_slot == slot.slot_id]
            journal.transact('CORE_RECOVERY_CLOSED', slot_id=slot.slot_id,
                skipped={child.slot_id: 'NOT_ATTEMPTED_DEADLINE'})
    observed = state()
    omitted = timeout_omissions(plan, observed['exhausted'], observed['bound'], observed['attempts'],
        core_completed=observed['core_completed'])
    omitted.update(partition_omissions(plan, observed['subject_partitions'], observed['bound'], observed['attempts']))
    rows = (_bind_render_rows(session, SimpleNamespace(plan=plan, bound=observed['bound'], accepted=observed['accepted']),
        model_rows[DECISION], cycle / DECISION.lower()) if not omitted else {})
    binding = dict(run_id=plan.cohort.run_id, source_generation=plan.cohort.source_generation,
        plan_sha256=plan.sha256, assessment_date=plan.cohort.assessment_date, market='us',
        cutoff=plan.cohort.cutoff, analysis_topology=INTEGRATED, message_ids=['MARKET_US', ticker])
    snapshot = dict(child_binding=binding, collection=dict(market='us',
        production_envelope={'generation_id': plan.cohort.run_id},
        monitoring_input={'source_generation_id': plan.cohort.source_generation}))
    messages = [dict(message_id=item, text='Fictional preserved message', NO_SEND=True)
        for item in binding['message_ids'] if item not in omitted]
    business = dict(rows=model_rows[BUSINESS], generation_id=plan.cohort.run_id, actual_model_stage=BUSINESS,
        separate_classification_model_calls=0,
        derived_views={} if business_skip else
            {ticker: dict(core=session.cores[ticker], classification=session.arows[ticker])})
    if business_skip:
        business.update(unissued=omitted, core_completed=observed['core_completed'])
    decision = dict(rows=rows, model_rows=model_rows[DECISION], generation_id=plan.cohort.run_id,
        actual_model_stage=DECISION, separate_b2_model_calls=0,
        derived_company_decisions={} if omitted else session.brows, limitation_decisions={})
    if omitted:
        decision['unissued'] = omitted
    stage_values = {'MARKET': dict(rows=model_rows['MARKET']), BUSINESS: business, DECISION: decision,
        'VALIDATE': dict(content_sha256=digest(messages)), 'RENDER': dict(messages=messages)}
    outputs, receipts = {}, []
    for stage in research_stages(INTEGRATED):
        request = dict(contract=INTEGRATED_CONTRACT, stage=stage, run_id=plan.cohort.run_id,
            snapshot=snapshot, snapshot_sha256=digest(snapshot), inputs=deepcopy(outputs),
            configuration_sha256=digest('fictional-configuration'))
        storage = save_stage_request(cycle, request)
        response = StageResultV2(runtime_contract=INTEGRATED_CONTRACT, stage=stage, run_id=plan.cohort.run_id,
            generation_id=plan.cohort.run_id, snapshot_sha256=digest(snapshot), request_sha256=digest(request),
            status='PASS', output=stage_values[stage]).model_dump(mode='json')
        _write(cycle / stage.lower() / 'response.json', response)
        outputs[stage] = response
        receipts.append(dict(stage=stage, status='PASS', response_sha256=digest(response), **storage))
    terminal = dict(status=PARTIAL if omitted else TERMINAL, child_binding=binding, stage_receipts=receipts,
        normal_messages_sent=False, failure_notifications_sent=False, messages=messages,
        messages_sha256=digest(messages), model_acceptances={'approved_max_invocations': retry['maximum']})
    if omitted:
        terminal['unissued'] = omitted
    _write(cycle / 'terminal.json', terminal)
    return cycle, plan, journal_path, ticker


@pytest.mark.parametrize('market_timeout', [False, True])
def test_real_cold_chain_verifies_actual_three_calls_and_preserves_all_bytes(monkeypatch, tmp_path, market_timeout):
    cycle, plan, journal, ticker = cold_fixture(monkeypatch, tmp_path, market_timeout=market_timeout)
    before = {str(path): path.read_bytes() for path in tmp_path.rglob('*') if path.is_file()}
    result = read_no_send_partition(cycle, plan=plan, invocation_journal=journal)
    assert result['status'] == TERMINAL and result['count'] == result['expected'] == 2
    assert result['physical_attempts'] == 3 + int(market_timeout)
    assert result['timeout_retries'] == int(market_timeout)
    assert result['actual_model_stages'] == ['MARKET', BUSINESS, DECISION]
    assert result['separate_b2_model_calls'] == 0
    assert result['separate_classification_model_calls'] == 0
    assert not (cycle / 'market' / 'model-1' / 'attempt-2').exists()
    after = {str(path): path.read_bytes() for path in tmp_path.rglob('*') if path.is_file()}
    assert after == before
    assert not (cycle / 'b2').exists()


def test_market_capture_batch_one_is_distinct_from_unbatched_plan_slot(monkeypatch, tmp_path):
    from app.services.integrated_readback import _verify_attempts
    from app.services.model_invocation_journal import read_invocation_journal

    cycle, plan, journal_path, _ = cold_fixture(monkeypatch, tmp_path)
    outputs = {stage: json.loads((cycle / stage.lower() / 'response.json').read_bytes())
        for stage in research_stages(INTEGRATED)}
    journal = read_invocation_journal(journal_path.read_bytes())
    scope, = [row for row in journal['bound'].values() if row['stage'] == 'MARKET']
    market_row, = outputs['MARKET']['output']['rows']
    assert scope['batch_id'] is None and market_row['batch'] == 1
    _verify_attempts(cycle, outputs=outputs, journal=journal)
    market_row['batch'] = None
    with pytest.raises(ValueError, match='model_row_scope'):
        _verify_attempts(cycle, outputs=outputs, journal=journal)


@pytest.mark.parametrize('outcome', ['TIMEOUT', 'REJECT'])
def test_partial_readback_uses_real_timeout_or_partition_without_fabricated_b2_acceptance(monkeypatch, tmp_path, outcome):
    cycle, plan, journal, ticker = cold_fixture(monkeypatch, tmp_path, decision_outcome=outcome)
    result = read_integrated_partition(cycle, plan=plan, invocation_journal=journal)
    assert result['status'] == PARTIAL and result['unissued'] == [ticker]
    assert result['count'] == 1 and result['expected'] == 2
    assert result['physical_attempts'] == (5 if outcome == 'TIMEOUT' else 3)
    assert not (cycle / DECISION.lower() / ticker / 'accepted.json').exists()
    _write(cycle / DECISION.lower() / ticker / 'accepted.json', {'borrowed': 'old B2'})
    with pytest.raises(ValueError, match='omitted_accepted_artifact'):
        read_integrated_partition(cycle, plan=plan, invocation_journal=journal)


def test_business_timeout_and_never_started_singleton_close_without_fabricated_decision(monkeypatch, tmp_path):
    cycle, plan, journal, ticker = cold_fixture(monkeypatch, tmp_path, business_skip=True)
    result = read_integrated_partition(cycle, plan=plan, invocation_journal=journal)
    assert result['status'] == PARTIAL and result['unissued'] == [ticker]
    assert result['physical_attempts'] == 2 and result['count'] == 1
    terminal = json.loads((cycle / 'terminal.json').read_bytes())
    assert terminal['unissued'][ticker]['status'] == 'NOT_ATTEMPTED_DEADLINE'
    assert not (cycle / DECISION.lower() / ticker).exists()


@pytest.mark.parametrize('tamper', ['raw', 'derived_input', 'receipt', 'timeout'])
def test_cold_readback_rejects_changed_bytes_inputs_receipts_and_timeout_evidence(monkeypatch, tmp_path, tamper):
    cycle, plan, journal, ticker = cold_fixture(monkeypatch, tmp_path, market_timeout=tamper == 'timeout')
    folder = cycle / DECISION.lower() / ticker
    if tamper == 'raw':
        (folder / 'attempt-1' / 'response.raw').write_bytes(b'{}\n')
        error = 'response_bytes_drift'
    elif tamper == 'derived_input':
        path = folder / 'integrated-build.json'
        value = json.loads(path.read_bytes())
        value['context']['additional_unrequested_fact'] = True
        _write(path, value)
        error = 'derived_input_not_dispatched'
    elif tamper == 'receipt':
        path = folder / 'render-receipt.json'
        value = json.loads(path.read_bytes())
        value['integrated_payload_sha256'] = digest('old B2 dispatch')
        _write(path, value)
        error = 'derived_artifact_drift'
    else:
        # MARKET physical retries are internal to transport; mutate their real
        # journal proof, not a stage attempt-2 directory that never exists.
        events = [json.loads(line) for line in journal.read_bytes().splitlines()]
        event = next(row for row in events if row['event'] == 'TIMEOUT_CONFIRMED')
        event['value']['proof']['worker_group_reaped'] = False
        previous = None
        for row in events:
            row.pop('sha256')
            row['previous'] = previous
            row['sha256'] = previous = digest(row)
        journal.write_bytes(b''.join(encoded(row) + b'\n' for row in events))
        error = 'timeout_proof_invalid'
    with pytest.raises(ValueError, match=error):
        read_integrated_partition(cycle, plan=plan, invocation_journal=journal)
