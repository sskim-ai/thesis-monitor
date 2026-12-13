"""Three-stage adapter inside the existing prepared-source NO_SEND runtime.

It uses the same transport, plan budget, two physical ledgers, timeout recovery,
shared pacing, worker cleanup and source owner. It provides no acquisition,
delivery, publication, database or scheduling port.
"""
from copy import deepcopy
from pathlib import Path

from app.services.analysis_topology import INTEGRATED, INTEGRATED_CONTRACT, BUSINESS, DECISION
from app.services.unified_runtime_v2 import StageResultV2, validate_stage_v2
from app.services.unified_snapshot_contract import digest
from app.services.unified_run_artifacts import durable_json


def _session(bridge, request, directory):
    bridge._validate_stage_source(request)
    cached = getattr(bridge, '_integrated_live', None)
    if cached is None:
        if request['stage'] != 'MARKET' or request['inputs']:
            raise ValueError('integrated_execution_requires_fresh_market_start')
        session, collection = bridge._new_session(request, Path(directory))
        cached = dict(session=session, collection=collection, outputs={}, state_sha256=session.state_digest())
        bridge._integrated_live = cached
    if (request['inputs'] != cached['outputs']
            or cached['state_sha256'] != cached['session'].state_digest()):
        raise ValueError('integrated_upstream_or_live_session_changed')
    cached['session']._verify_native_source()
    return cached


def _bind_render_rows(session, budget, model_rows, directory):
    from app.services.integrated_investment_decision import verify_derivation
    from app.services.integrated_render_receipt import IntegratedDecisionRenderReceipt
    from app.services.new_buyer_request_owner import semantic_input
    by_subject = {row['subjects'][0]: row for row in model_rows}
    result = {}
    for ticker, derived in session.integrated_decisions.items():
        raw = session.integrated_raw[ticker]
        verify_derivation(raw, session.integrated_decision_requests[ticker], derived)
        model_row = by_subject[ticker]
        slot, = [s for s in budget.plan.slots if s.stage == DECISION and s.subjects == (ticker,)]
        scope = budget.bound[slot.slot_id]
        if (model_row['output'] != raw or budget.accepted.get(slot.slot_id) != model_row['raw_sha256']
                or scope['payload_sha256'] != model_row['payload_sha256']):
            raise ValueError('integrated_decision_model_acceptance_not_bound')
        request = derived['b2_request']
        context = semantic_input(request)
        receipt = IntegratedDecisionRenderReceipt(
            generation_id=session.gen, source_generation_id=session.source_gen,
            ticker=ticker, security_id=context['security_id'],
            core_sha256=digest(session.cores[ticker]), pass_a_sha256=digest(session.arows[ticker]),
            pass_b_sha256=digest(session.brows[ticker]), authority_sha256=digest(context['authority_digests']),
            request_sha256=request['request_sha256'], integrated_slot_id=slot.slot_id,
            integrated_payload_sha256=scope['payload_sha256'], integrated_raw_sha256=model_row['raw_sha256'],
            derivation_sha256=digest(derived['receipt']))
        accepted = deepcopy(derived['b2_accepted'])
        accepted.update(generation_id=session.gen, security_id=context['security_id'],
            render_receipt_sha256=digest(receipt.model_dump(mode='json')),
            integrated_execution=dict(slot_id=slot.slot_id, payload_sha256=scope['payload_sha256'],
                                      raw_sha256=model_row['raw_sha256']))
        artifacts = {
            'integrated-build': session.integrated_decision_requests[ticker],
            'derived-decision': derived, 'derived-request': request,
            'render-receipt': receipt.model_dump(mode='json'), 'accepted': accepted,
        }
        for name, value in artifacts.items():
            durable_json(Path(directory)/ticker/(name+'.json'), value, exclusive=True)
        result[ticker] = dict(render_receipt=receipt.model_dump(mode='json'), result=accepted)
    return result


def _messages(bridge, request, session, output):
    from app.services.production_message_renderer import (
        prepare_stock_message, finish_stock_message, limitation_message,
    )
    from app.services.integrated_render_receipt import IntegratedDecisionRenderReceipt
    from app.services.investor_display import METHOD_REVIEW_DISPLAY_REVISION
    from app.services.model_timeout_retry import verify_tail_coverage
    from app.services.model_execution_plan import verify_mixed_render
    budget = bridge.model.call_budget
    verify_tail_coverage(output, budget.plan, exhausted=budget.exhausted, bound=budget.bound,
        attempts=budget.attempts, core_completed=budget.core_completed,
        deferred_not_attempted=budget.deferred_not_attempted, not_attempted=budget.not_attempted,
        subject_partitions=budget.subject_partitions)
    if output.get('unissued', {}) != session.unissued:
        raise ValueError('integrated_terminal_omission_drift')
    omitted, rows = session.unissued, output['rows']
    subjects = session.cohort_subjects()
    limited = session.limitation_subjects - omitted.keys()
    if (set(rows) | limited | set(omitted) != set(subjects)
            or set(rows) & (limited | set(omitted))):
        raise ValueError('integrated_message_census')
    summary = bridge.child.include_summary
    holder = getattr(bridge, 'exact_research_holder', None)
    messages = [bridge._render_market(session)]
    for ticker in subjects:
        if ticker in omitted:
            continue
        if ticker in limited:
            message = limitation_message(session, ticker, include_summary=summary)
        else:
            row = rows[ticker]
            message = finish_stock_message(prepare_stock_message(session, ticker),
                session.b2_request(ticker), IntegratedDecisionRenderReceipt.model_validate(row['render_receipt']),
                row['result'], include_summary=summary, private_holder=holder,
                display_revision=METHOD_REVIEW_DISPLAY_REVISION)
        messages.append(message)
    if summary:
        from app.services.monitoring_summary import summary_message, telegram_message_parts
        from app.services.preopen_roster import roster_projection
        from app.services.regular_summary_presentation import project_regular_summary
        presentation = bridge.child.summary_presentation_version
        regular_context = project_regular_summary(market=session.market, generation=session.gen,
            subjects=subjects, roster=roster_projection(request['snapshot'], request['snapshot_sha256']),
            market_decision=session.markets[session.market], cores=session.cores, decisions=session.brows,
            b2_rows=rows, presentation_version=presentation, display_revision=METHOD_REVIEW_DISPLAY_REVISION)
        completed = session.projected[session.market]['packet']['market_context']['session'][
            'latest_completed_regular_session_date']
        message = summary_message(market=session.market, generation=session.gen, subjects=subjects,
            messages=messages[1:], omitted=omitted, completed=completed,
            cutoff=bridge.child_binding['cutoff'], regular_context=regular_context,
            presentation_version=presentation, market_message=messages[0])
        messages.insert(1, message)
        for message in messages:
            message['telegram_parts'] = telegram_message_parts(message)
    from app.services.investor_report_integration import attach_stock_report_context, session_report_context
    attach_stock_report_context(messages, session_report_context(session, request, include_summary=summary))
    for message in messages:
        message.update(snapshot_sha256=request['snapshot_sha256'], NO_SEND=True)
    receipts = {m['message_id']: dict(plan_sha256=m['plan_sha256'], content_sha256=digest(m['text']),
        decision_sha256=m['limitation_decision_sha256']) for m in messages if m['message_id'] in limited}
    verify_mixed_render(budget.plan, messages, receipts, omitted=omitted, include_summary=summary)
    return messages, receipts


async def stage(bridge, request, directory):
    from app.services.production_runtime_bridge import execute_stage_tail
    from app.services.research_artifact_budget import artifact_role
    from app.services.model_timeout_retry import stage_tail_retry
    if (request['contract'] != INTEGRATED_CONTRACT or bridge.child.plan.topology != INTEGRATED
            or bridge.execution_profile is None or request['stage'] == 'DELIVER'):
        raise ValueError('integrated_explicit_no_send_plan_required')
    result = StageResultV2(runtime_contract=INTEGRATED_CONTRACT, run_id=request['run_id'],
        generation_id=bridge.child.plan.cohort.run_id, snapshot_sha256=request['snapshot_sha256'],
        request_sha256=digest(request), stage=request['stage'], status='PASS', output={})
    validate_stage_v2(result, request)
    cached = _session(bridge, request, directory)
    session, budget, name = cached['session'], bridge.model.call_budget, request['stage']
    if not stage_tail_retry(budget.b2_retry_policy) or not budget.split_core:
        raise ValueError('integrated_existing_all_stage_retry_policy_required')
    directory = Path(directory)
    if name in ('MARKET', BUSINESS, DECISION):
        with artifact_role('scratch'):
            items = session.build(name)
        if name == 'MARKET':
            rows = [await bridge._invoke(session, name, item, directory/'model-1') for item in items]
        elif name == BUSINESS:
            rows = await bridge._run_core_recovery(session, items, budget, directory)
        else:
            scheduled = [(budget.request_slot(name, item).slot_id, item) for item in items]

            async def issue(item, retry):
                return await bridge._invoke(session, name, item, directory/item['subjects'][0], deferred_retry=retry)

            accepted = await execute_stage_tail(scheduled, issue, budget=budget)
            rows = [accepted[s] for s, _ in scheduled if s in accepted]
            session.unissued.update(bridge._output_omissions(budget))
        output = dict(rows=rows, generation_id=session.gen)
        if name == BUSINESS:
            output.update(actual_model_stage=BUSINESS, separate_classification_model_calls=0,
                derived_views={t: dict(core=deepcopy(session.cores[t]),
                    classification=deepcopy(session.arows[t])) for t in session.cores if t in session.arows})
        if name == BUSINESS and budget.core_completed:
            output['core_completed'] = deepcopy(budget.core_completed)
        if name == DECISION:
            output = dict(rows=_bind_render_rows(session, budget, rows, directory), model_rows=rows,
                generation_id=session.gen, actual_model_stage=DECISION, separate_b2_model_calls=0,
                derived_company_decisions=deepcopy(session.brows))
            output['limitation_decisions'] = {t: digest(session.limitation_decision(t))
                for t in sorted(session.limitation_subjects-session.unissued.keys())}
        if session.unissued:
            output['unissued'] = deepcopy(session.unissued)
    elif name == 'VALIDATE':
        messages, limited = session._validated_local_result(request,
            lambda: _messages(bridge, request, session, request['inputs'][DECISION]['output']))
        output = dict(status='PASS', message_count=len(messages), content_sha256=digest(messages),
            generation_id=session.gen, prepared_messages=messages, limitation_receipts=limited)
        cached['validated_content'] = digest(output)
    elif name == 'RENDER':
        validated = request['inputs']['VALIDATE']['output']
        if (digest(validated) != cached.get('validated_content')
                or validated['content_sha256'] != digest(validated['prepared_messages'])):
            raise ValueError('integrated_render_validation_changed')
        output = dict(messages=deepcopy(validated['prepared_messages']), generation_id=session.gen,
            finality_claim='NOT_CLAIMED', limitation_receipts=deepcopy(validated['limitation_receipts']))
        from app.services.investor_report import write_report_bundle
        from app.services.investor_report_integration import session_report_context

        output['investor_report'] = write_report_bundle(directory / 'investor-report', output['messages'],
            report_context=session_report_context(session, request, include_summary=bridge.child.include_summary,
                regular_run_root=getattr(bridge, 'regular_report_run_root', None)))
    else:
        raise ValueError('integrated_stage_unknown')
    result = result.model_copy(update={'output': output})
    validate_stage_v2(result, request)
    cached['outputs'][name] = result.model_dump(mode='json')
    cached['state_sha256'] = session.state_digest()
    return result
