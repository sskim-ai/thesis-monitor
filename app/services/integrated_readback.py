"""Cold integrity readback of the three-stage NO_SEND execution.

This reader checks recorded attempts and derived render views. It never opens a
Source owner, dispatch authority, model transport, database or operating lock.
Historical source seals and results remain evidence, not executable approvals.
"""
from copy import deepcopy
import hashlib
import json

from app.services.analysis_topology import BUSINESS, DECISION, INTEGRATED, research_stages
from app.services.research_artifact_budget import plain_path
from app.services.unified_snapshot_contract import digest


def _json(path):
    path = plain_path(path)
    if not path.is_file():
        raise ValueError('integrated_cold_regular_artifact_required')
    return json.loads(path.read_bytes())


def _attempt_folder(cycle, scope, ordinal):
    stage = scope['stage']
    if stage == 'MARKET':
        relative = 'model-1'
    elif stage == BUSINESS:
        relative = f"model-{scope['batch_id']}"
    elif stage == DECISION and len(scope['subjects']) == 1:
        relative = scope['subjects'][0]
    else:
        raise ValueError('integrated_cold_attempt_stage_scope')
    return plain_path(cycle / stage.lower() / relative / f'attempt-{ordinal}')


def _read_stages(cycle, plan):
    from app.services.research_no_send_run import PARTIAL, TERMINAL
    from app.services.research_request_storage import load_stage_request, load_stage_response

    terminal = _json(cycle / 'terminal.json')
    binding = terminal['child_binding']
    if (terminal['status'] not in {PARTIAL, TERMINAL}
            or terminal['normal_messages_sent'] is not False
            or terminal['failure_notifications_sent'] is not False
            or binding.get('analysis_topology') != INTEGRATED
            or binding['plan_sha256'] != plan.sha256
            or binding['run_id'] != plan.cohort.run_id
            or binding['source_generation'] != plan.cohort.source_generation
            or binding['assessment_date'] != plan.cohort.assessment_date
            or [row['stage'] for row in terminal['stage_receipts']] != list(research_stages(INTEGRATED))):
        raise ValueError('integrated_cold_terminal_drift')
    outputs = {}
    for row in terminal['stage_receipts']:
        folder = cycle / row['stage'].lower()
        request = load_stage_request(folder / 'request.json',
            expected_logical_sha256=row['logical_request_sha256'],
            expected_storage_sha256=row['storage_record_sha256'])
        response = load_stage_response(folder / 'response.json', request)
        if (row['status'] != 'PASS' or request['run_id'] != plan.cohort.run_id
                or request['snapshot']['child_binding'] != binding
                or request['inputs'] != outputs or digest(response) != row['response_sha256']):
            raise ValueError('integrated_cold_stage_drift')
        outputs[row['stage']] = response
    decision = outputs[DECISION]['output']
    messages = outputs['RENDER']['output']['messages']
    omitted = decision.get('unissued', {})
    if (bool(omitted) != (terminal['status'] == PARTIAL)
            or terminal.get('unissued', {}) != omitted
            or terminal['messages'] != messages or terminal['messages_sha256'] != digest(messages)
            or decision.get('actual_model_stage') != DECISION
            or decision.get('separate_b2_model_calls') != 0
            or outputs[BUSINESS]['output'].get('actual_model_stage') != BUSINESS
            or outputs[BUSINESS]['output'].get('separate_classification_model_calls') != 0):
        raise ValueError('integrated_cold_render_drift')
    from app.services.investor_report_integration import verify_terminal_report
    verify_terminal_report(cycle, terminal, outputs['RENDER']['output'], messages)
    return terminal, binding, outputs, decision, messages, omitted


def _read_journal(path, *, plan, terminal):
    from app.services.model_invocation_journal import read_invocation_journal
    from app.services.model_timeout_retry import (
        b2_retry_binding, b2_retry_budget_bounds, policy_for_plan, split_core_retry, stage_tail_retry,
    )

    raw = plain_path(path).read_bytes()
    if not raw:
        raise ValueError('integrated_cold_empty_journal')
    identity = json.loads(raw.split(b'\n', 1)[0])['identity']
    retry = identity.get('b2_retry_policy')
    market = next(iter(plan.cohort.market_subjects))
    if (not stage_tail_retry(retry) or not split_core_retry(retry)
            or retry != b2_retry_binding(plan, policy_for_plan(plan))
            or identity.get('timeout_retry_cap', 0) != 0
            or identity.get('timeout_retry_market', 'us') != market
            or identity.get('inherited_market_slot')
            or identity.get('retained_slots') and identity.get('quality_comparison') is not True):
        raise ValueError('integrated_cold_fresh_retry_scope')
    minimum, maximum = b2_retry_budget_bounds(retry, retry_cap=0, retry_market=market)
    approved = terminal.get('model_acceptances', {}).get('approved_max_invocations')
    if type(approved) is not int or not minimum <= approved <= maximum:
        raise ValueError('integrated_cold_retry_budget_scope')
    expected = dict(contract='model-invocation-journal-v1', plan_sha256=plan.sha256,
        maximum=approved, b2_retry_policy=retry)
    if market == 'kr':
        expected['timeout_retry_market'] = market
    if identity.get('quality_comparison') is True:
        expected['quality_comparison'] = True
    retained = identity.get('retained_slots', {})
    if retained:
        from app.services.quality_comparison_resume import map_retained_bindings, prefix_stages
        stages = {r['stage'] for r in retained.values()}
        restart = DECISION if BUSINESS in stages else BUSINESS
        if (map_retained_bindings(plan, list(retained.values())) != retained
                or set(retained) != {s.slot_id for s in plan.slots if s.stage in prefix_stages(restart)}):
            raise ValueError('integrated_cold_retained_prefix_scope')
        expected['retained_slots'] = retained
    journal = read_invocation_journal(raw, expected)
    if (set(journal['inherited']) != set(retained) or journal.get('local_failures')
            or journal['semantic_rejected'] or journal['format_rejected']):
        # Output-local rejection is recorded by the actual integrated slot's
        # subject partition, not by a fabricated legacy B2 authorization.
        raise ValueError('integrated_cold_legacy_acceptance_or_authority')
    return journal


def _model_rows(outputs, stage):
    value = outputs[stage]['output']
    return value['model_rows'] if stage == DECISION else value['rows']


def _verify_attempts(cycle, *, outputs, journal):
    from app.services.core_business_facets_wire import decode_response
    from app.services.model_subject_partition import verify_partition_files

    by_slot = {}
    for slot_id in journal['used']:
        scope = journal['bound'][slot_id]
        attempts = journal['attempts'][slot_id]
        timeouts = journal['timeouts'].get(slot_id, ())
        accepted = slot_id in journal['accepted']
        # MARKET is the single capture batch 1. Its ModelPlan slot deliberately
        # has batch_id=None, as normalized by SolHighCallBudget.request_slot().
        captured_batch = 1 if scope['stage'] == 'MARKET' else scope['batch_id']
        matching = [row for row in _model_rows(outputs, scope['stage'])
            if row['batch'] == captured_batch and row['subjects'] == scope['subjects']]
        if len(matching) != int(accepted):
            raise ValueError('integrated_cold_model_row_scope')
        for attempt in attempts:
            ordinal = attempt['ordinal']
            # MARKET retries happen inside the existing transport.request().
            # The stage adapter has one attempt-1 receipt containing its final
            # response; physical retry identities and confirmed timeout proofs
            # are in the append-only journal. Tail-retried company/decision
            # calls do have a separate stage folder for each physical ordinal.
            internal_market = scope['stage'] == 'MARKET'
            if internal_market and ordinal <= len(timeouts):
                if timeouts[ordinal - 1]['attempt_id'] != attempt['attempt_id']:
                    raise ValueError('integrated_cold_market_timeout_binding')
                continue
            artifact_ordinal = 1 if internal_market else ordinal
            folder = _attempt_folder(cycle, scope, artifact_ordinal)
            intent = _json(folder / 'intent.json')
            receipt = _json(folder / 'receipt.json')
            if (intent.get('request_sha256') != scope['payload_sha256']
                    or intent.get('classification') != 'INTENT' or intent.get('ordinal') != artifact_ordinal
                    or receipt.get('request_sha256') != scope['payload_sha256']
                    or receipt.get('ordinal') != artifact_ordinal):
                raise ValueError('integrated_cold_attempt_binding_drift')
            observation = receipt.get('execution_observation')
            if observation is not None and (
                    observation.get('stage') != scope['stage']
                    or observation.get('attempt') != ordinal
                    or observation.get('invocation') != attempt['attempt_id']
                    or observation.get('request_sha256') != scope['payload_sha256']
                    or any(observation.get(key) != attempt[key] for key in ('prompt_sha256', 'schema_sha256'))):
                raise ValueError('integrated_cold_worker_observation_binding')
            if ordinal <= len(timeouts):
                timeout = timeouts[ordinal - 1]
                if (timeout['attempt_id'] != attempt['attempt_id']
                        or receipt.get('classification') != 'TRANSPORT_FAILURE'
                        or (folder / 'response.raw').exists()
                        or ('confirmed_timeout' in receipt and receipt['confirmed_timeout'] != timeout)):
                    raise ValueError('integrated_cold_timeout_artifact_drift')
                continue
            if not accepted or ordinal != len(attempts):
                raise ValueError('integrated_cold_unsettled_attempt')
            row = matching[0]
            raw = plain_path(folder / 'response.raw').read_bytes()
            pin = hashlib.sha256(raw).hexdigest()
            proof = journal.get('subject_partitions', {}).get(slot_id)
            if (pin != journal['accepted'][slot_id] or row['raw_sha256'] != pin
                    or row['payload_sha256'] != scope['payload_sha256']
                    or receipt.get('raw_sha256') != pin):
                raise ValueError('integrated_cold_response_bytes_drift')
            try:
                output = decode_response(raw, stage=scope['stage'],
                    output_projection=row.get('output_projection'))
                form_failure = False
            except (ValueError, UnicodeError):
                output, form_failure = None, True
            if (row['output'] != output or row.get('response_form_failure', False) is not form_failure
                    or row.get('subject_partition') != proof):
                raise ValueError('integrated_cold_response_projection_drift')
            if proof is not None:
                verify_partition_files(folder, proof)
                if row.get('subject_validation_sha256') != proof['validation_receipt_sha256']:
                    raise ValueError('integrated_cold_partition_row_drift')
            elif receipt.get('classification') != 'ACCEPTED' or form_failure:
                raise ValueError('integrated_cold_acceptance_receipt_drift')
            if scope['stage'] in (BUSINESS, DECISION):
                report = _json(folder / 'partition-validation.json')
                if (digest(report) != row.get('subject_validation_sha256')
                        or report.get('contract') != 'subject-output-validation-v1'
                        or report.get('stage') != scope['stage']
                        or report.get('request_sha256') != scope['payload_sha256']
                        or report.get('requested_subjects') != scope['subjects']
                        or (proof is None and (report.get('accepted_subjects') != scope['subjects']
                                               or report.get('rejected') != {}))):
                    raise ValueError('integrated_cold_validation_receipt_drift')
            by_slot[slot_id] = row
    for slot_id, lineage in journal['inherited'].items():
        scope = journal['bound'][slot_id]
        batch = 1 if scope['stage']=='MARKET' else scope['batch_id']
        folder = plain_path(cycle/scope['stage'].lower()/f'model-{batch}')
        receipt = _json(folder/'retained-revalidation.json')
        raw = plain_path(folder/'retained-response.raw').read_bytes()
        matching = [r for r in _model_rows(outputs, scope['stage'])
                    if r['batch']==batch and r['subjects']==scope['subjects']]
        if (slot_id in journal['used'] or len(matching)!=1
                or receipt != dict(status='RETAINED_REVALIDATED',lineage=lineage,lineage_sha256=digest(lineage),
                    raw_sha256=lineage['output_sha256'],new_model_invocations=0)
                or hashlib.sha256(raw).hexdigest()!=journal['accepted'][slot_id]
                or matching[0]['raw_sha256']!=journal['accepted'][slot_id]
                or matching[0]['payload_sha256']!=scope['payload_sha256']
                or matching[0]['output']!=decode_response(raw,stage=scope['stage'],output_projection=matching[0].get('output_projection'))):
            raise ValueError('integrated_cold_retained_response_drift')
        if scope['stage']==BUSINESS:
            report=_json(folder/'retained-validation.json')
            if (digest(report)!=matching[0].get('subject_validation_sha256')
                    or report.get('stage')!=BUSINESS or report.get('request_sha256')!=scope['payload_sha256']
                    or report.get('requested_subjects')!=scope['subjects']
                    or report.get('accepted_subjects')!=scope['subjects'] or report.get('rejected')!={}):
                raise ValueError('integrated_cold_retained_validation_drift')
        by_slot[slot_id]=matching[0]
    for stage in ('MARKET', BUSINESS, DECISION):
        if len(_model_rows(outputs, stage)) != sum(
                scope['stage'] == stage for slot_id, scope in journal['bound'].items()
                if slot_id in journal['accepted']):
            raise ValueError('integrated_cold_unjournalled_model_row')
    return by_slot


def _verify_derived(cycle, *, ticker, row, model_row, scope, plan, business):
    from app.services.integrated_investment_decision import verify_derivation
    from app.services.integrated_render_receipt import IntegratedDecisionRenderReceipt, verify_render_receipt
    from app.services.new_buyer_request_owner import semantic_input
    from app.services.production_monitoring_session import frozen_context_prompt
    from app.services import canonical_monitoring_domain as domain

    folder = plain_path(cycle / DECISION.lower() / ticker)
    prepared = _json(folder / 'integrated-build.json')
    derived = _json(folder / 'derived-decision.json')
    request = _json(folder / 'derived-request.json')
    accepted = _json(folder / 'accepted.json')
    receipt_raw = _json(folder / 'render-receipt.json')
    receipt = IntegratedDecisionRenderReceipt.model_validate(receipt_raw)
    if (accepted != row['result'] or receipt_raw != row['render_receipt']
            or request != derived['b2_request']):
        raise ValueError('integrated_cold_derived_artifact_drift')
    wire, _ = domain.owner.project_provider_wire_schema(prepared['schema'])
    payload = dict(prompt=frozen_context_prompt('investment-decision', prepared['prompt'], prepared['context']),
        input=prepared['context'], response_schema=wire)
    # Canonical JSON storage sorts object keys. Projection diagnostics enumerate
    # visitation paths, so their list order can change on readback; the actual
    # provider schema and dispatched payload remain exactly bound here.
    if prepared['provider_schema'] != wire or digest(payload) != scope['payload_sha256']:
        raise ValueError('integrated_cold_derived_input_not_dispatched')
    verify_derivation(model_row['output'], prepared, derived)
    verify_render_receipt(receipt, accepted, request)
    semantic = semantic_input(request)
    view = business['derived_views'][ticker]
    if (receipt.generation_id != plan.cohort.run_id
            or receipt.source_generation_id != plan.cohort.source_generation
            or receipt.ticker != ticker or receipt.security_id != semantic['security_id']
            or receipt.core_sha256 != digest(view['core'])
            or receipt.pass_a_sha256 != digest(view['classification'])
            or receipt.pass_b_sha256 != digest(derived['b_row'])
            or receipt.authority_sha256 != digest(semantic['authority_digests'])):
        raise ValueError('integrated_cold_derived_source_scope')
    expected = deepcopy(derived['b2_accepted'])
    expected.update(generation_id=receipt.generation_id, security_id=receipt.security_id,
        render_receipt_sha256=digest(receipt_raw), integrated_execution=dict(
            slot_id=scope['slot_id'], payload_sha256=scope['payload_sha256'], raw_sha256=model_row['raw_sha256']))
    if accepted != expected:
        raise ValueError('integrated_cold_accepted_view_changed')
    return derived


def read_integrated_partition(cycle, *, plan, invocation_journal):
    """Verify cold recorded integrity. This is not permission to dispatch again."""
    from app.services.model_execution_plan import ModelExecutionPlan, verify_mixed_render
    from app.services.model_timeout_retry import verify_render_partition

    if type(plan) is not ModelExecutionPlan or plan.topology != INTEGRATED:
        raise ValueError('integrated_cold_original_model_plan_required')
    plan.validate()
    if len(plan.cohort.market_subjects) != 1:
        raise ValueError('integrated_cold_single_market_required')
    cycle = plain_path(cycle)
    terminal, binding, outputs, decision, messages, omitted = _read_stages(cycle, plan)
    journal = _read_journal(invocation_journal, plan=plan, terminal=terminal)
    market = next(iter(plan.cohort.market_subjects))
    verify_render_partition(messages=messages, subjects=plan.cohort.market_subjects[market],
        slots=plan.slots, b2=decision, journal=journal,
        accepted_content_sha256=outputs['VALIDATE']['output']['content_sha256'], plan=plan,
        include_summary=binding.get('include_summary') is True,
        summary_presentation_version=binding.get('summary_presentation_version'))
    by_slot = _verify_attempts(cycle, outputs=outputs, journal=journal)
    business = outputs[BUSINESS]['output']
    for ticker, row in decision['rows'].items():
        slot, = [s for s in plan.slots if s.stage == DECISION and s.subjects == (ticker,)]
        derived = _verify_derived(cycle, ticker=ticker, row=row, model_row=by_slot[slot.slot_id],
            scope=journal['bound'][slot.slot_id], plan=plan, business=business)
        if decision['derived_company_decisions'].get(ticker) != derived['b_row']:
            raise ValueError('integrated_cold_company_decision_drift')
    # Singleton recovery can close a never-dispatched child with the shared
    # NOT_ATTEMPTED_* status. Its planned slot, not a status-prefix guess, owns
    # the omission even when the child never had a transport binding.
    business_ids = {slot.slot_id for slot in plan.all_slots if slot.stage == BUSINESS}
    business_omitted = {ticker: omission for ticker, omission in omitted.items()
        if omission['slot_id'] in business_ids}
    if (business.get('unissued', {}) != business_omitted
            or business.get('core_completed', {}) != journal.get('core_completed', {})):
        raise ValueError('integrated_cold_business_omission_drift')
    for ticker in omitted:
        accepted = cycle / DECISION.lower() / ticker / 'accepted.json'
        if accepted.exists() or accepted.is_symlink():
            raise ValueError('integrated_cold_omitted_accepted_artifact')
    if plan.cohort.limitation_subjects:
        limited = outputs['RENDER']['output']['limitation_receipts']
        if (limited != outputs['VALIDATE']['output']['limitation_receipts']
                or terminal.get('limitation_receipts') != limited):
            raise ValueError('integrated_cold_limitation_receipt_drift')
        verify_mixed_render(plan, messages, limited, omitted=omitted,
            include_summary=binding.get('include_summary') is True)
    return dict(status=terminal['status'], count=len(messages), expected=len(binding['message_ids']),
        unissued=sorted(omitted), message_sha256={m['message_id']: digest(m) for m in messages},
        physical_attempts=journal['physical_calls'], timeout_retries=journal['retry_used'],
        **({'retained_model_acceptances':len(journal['inherited'])} if journal['inherited'] else {}),
        analysis_topology=INTEGRATED, separate_classification_model_calls=0, separate_b2_model_calls=0,
        actual_model_stages=['MARKET', BUSINESS, DECISION])
