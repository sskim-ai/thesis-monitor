"""Render only the private holder finding accepted in the common B2 call."""

from app.services.unified_snapshot_contract import digest


def _evidence_use_lines(context, adjudicated):
    """Display the model's recorded dispositions, never infer adoption."""
    labels = {'user_inputs': '보유정보', 'independent_analysis': '독립 기술 해석',
              'current_choices': '현재 선택지', 'future_scenarios': '미래 가정'}
    states = {'USED': '반영', 'CONDITIONAL': '조건부 반영',
              'NOT_USED': '미반영', 'UNSUPPORTED': '근거 부족'}
    uses = {row['item']: row for row in adjudicated['review']['uses']}
    lines = []
    for key, label in labels.items():
        payload = context['projection']['context'][key]
        supplied = any(value is not None for value in payload.values()) if key == 'user_inputs' else bool(payload)
        if supplied:
            use = uses[key]
            if not lines:
                lines.append('문맥 활용')
            lines.append(f"{label} · {states[use['state']]} · {use['reason']}")
    evidence = context['stock_reference']['evidence']
    if evidence:
        dispositions = {'ADOPT': '해석 채택', 'CONDITIONAL': '조건부 활용', 'REJECT': '불채택'}
        reviews = {row['evidence_id']: row for row in adjudicated['stock_evidence_reviews']}
        lines.append('Stock 원본 근거 활용')
        for index, item in enumerate(evidence, 1):
            row = reviews.get(item['evidence_id'])
            if row is None:
                lines.append(f'Stock 근거 {index} · 개별 채택 판단 미제시')
            else:
                lines.append(f"Stock 근거 {index} · {dispositions[row['disposition']]} · {row['reason']}")
    return lines


def project_holder(projection, stock, *, packet, plan, entry_context, company_text_sha256,
                   include_evidence_use=False):
    from app.services import new_buyer_request_owner as owner
    from app.services.exact_research_holder_review import CONTRACT, build_context, enrich_context, validate_output
    from app.services.kr_forward_valuation_message import KrForwardMessagePlan
    from app.services.monitoring_summary import accepted_stock_summary

    context = projection['context']
    stock_pin = context['stock'] or {}
    model_input = owner.semantic_input(plan.b2_request)
    private_input = model_input.get('personal_holder_context')
    if private_input is None:
        raise ValueError('exact_holder_model_adjudication_missing')
    expected = build_context(projection, stock, ticker=packet.ticker,
        completed_session=private_input['canonical_completed_session'],
        analysis_as_of=private_input['analysis_as_of'],
        stock_bar_context_version=private_input.get('stock_bar_context_version'))
    quantitative = private_input.get('quantitative_context')
    if quantitative is not None:
        expected = enrich_context(expected, quantitative['reference_price'],
            selected_entry_scenario=quantitative['selected_entry_scenario'],
            comparison_version=private_input.get('holder_comparison_version'))
    if private_input != expected:
        raise ValueError('exact_holder_request_projection_changed')
    b2 = plan.b2_result['output']['new_buyer_shadow']
    if 'personal_holder_review' not in b2:
        raise ValueError('exact_holder_model_adjudication_missing')
    adjudicated = validate_output(b2['personal_holder_review'], private_input)
    review = adjudicated['review']
    action = review['state']

    summary = accepted_stock_summary(packet, plan, entry_context)
    base = plan.base.base if isinstance(plan.base, KrForwardMessagePlan) else plan.base
    common_holder_reason = base.accepted_calibration.decision['holder_reason']
    current = projection['calculations']['current']
    if quantitative is not None:
        # The new B2 arithmetic uses the accepted research quote. A stale user
        # quote can imply different affordability, so never render its trade
        # state beside the new comparison. Keep the old projection as custody.
        current = (quantitative.get('known_inputs') or {}).get('current_scenarios')
        if current is None:
            current = [dict(action=row['action'], state='REFERENCE_PRICE_COMPARISON_UNAVAILABLE')
                       for row in context['current_choices']]
    executions = [row['state'] for row in current if row['action'] == action]
    execution_review = {'HOLD': 'NO_TRADE', 'REVIEW': 'REVIEW_ONLY'}.get(action)
    if execution_review is None:
        if 'ASSUMED_FILL' in executions:
            execution_review = 'CONDITIONAL_ON_SUPPLIED_ASSUMPTIONS'
        elif executions:
            execution_review = 'ACTUAL_CONSTRAINTS_UNRESOLVED_OR_FAILED'
        else:
            execution_review = 'ACTUAL_TRADE_PARAMETERS_NOT_SUPPLIED'
    labels = {'HOLD': '보유 유지', 'ADD': '증액', 'REDUCE': '축소', 'REVIEW': '보유 논지 재검토'}
    execution_text = {
        'NO_TRADE': '현재 보유 수량을 변경하는 계산은 없습니다.',
        'REVIEW_ONLY': '실행 조치는 판단 보완 후 검토합니다.',
        'CONDITIONAL_ON_SUPPLIED_ASSUMPTIONS': '입력한 조건이 충족된다는 가정에서만 체결 비교가 가능합니다.',
        'ACTUAL_CONSTRAINTS_UNRESOLVED_OR_FAILED': '입력 조건으로는 실제 실행 가능 여부를 확정하기 어렵습니다.',
        'ACTUAL_TRADE_PARAMETERS_NOT_SUPPLIED': '실제 거래 수량이나 체결 조건이 확인되지 않았습니다.',
    }[execution_review]
    lines = [f'개인 보유 관점 · {labels[action]} 검토', review['statement'], adjudicated['rationale']]
    lines.extend('반대 근거·한계: ' + item for item in adjudicated['counterevidence'])
    lines.extend('확인 조건: ' + item for item in review['conditions'])
    if include_evidence_use:
        lines.extend(_evidence_use_lines(private_input, adjudicated))
    for scenario in adjudicated['future_scenario_reviews']:
        lines.append(f"미래 가정 {scenario['scenario_index'] + 1}: {scenario['statement']}")
        lines.append('가정 체결은 현재 보유에 포함하지 않습니다. 미체결·체결 전 조건 실패 시 추가 거래는 없습니다.')
    if quantitative is not None:
        from app.services.exact_research_holder_quantitative import render_quantitative_context

        lines.extend(render_quantitative_context(quantitative))
    lines.append(execution_text)
    finding = dict(contract='tm-common-private-holder-v1', state='CONSUMED',
        context_sha256=projection['sha256'], projection_sha256=digest(projection),
        canonical_plan_sha256=plan.acceptance_sha256, canonical_b2_sha256=digest(plan.b2_result),
        company_text_sha256=company_text_sha256, ticker=packet.ticker, review=review,
        adjudication=dict(contract=CONTRACT, request_context_sha256=digest(private_input),
            b2_request_sha256=digest(plan.b2_request), review_sha256=digest(adjudicated), output=adjudicated),
        canonical=dict(holder=summary['holder'], economic=summary['economic'], technical=summary['technical'],
            holder_reason=common_holder_reason, entry_review=summary['action_class'],
            exact_entry_condition=summary['action'], active_risk_refs=b2['active_risk_refs']),
        current=dict(action=action, reason='MODEL_ADJUDICATED_PRIVATE_CONTEXT',
            actual_execution=execution_review, candidate_states=executions),
        chart=dict(disposition=private_input['stock_reference']['chronology'],
            reason='DATED_STOCK_REFERENCE_WITHOUT_COMPANY_OR_PRICE_AUTHORITY' if stock else 'NO_STOCK_REFERENCE',
            stock_completed_session=stock['handoff']['source'].get('bar_as_of_label') if stock else None,
            canonical_completed_session=private_input['canonical_completed_session'],
            receipt_reference=stock_pin.get('receipt_reference'),
            handoff_sha256=stock_pin.get('handoff_sha256'), review_evidence_ids=stock_pin.get('evidence_ids', []),
            independent_view=context['independent_analysis']),
        input_status={key: value['status'] for key, value in context['user_inputs'].items() if value is not None},
        calculations=projection['calculations'], text='\n'.join(lines),
        **({'quantitative_context': quantitative} if quantitative is not None else {}))
    if include_evidence_use:
        finding['presentation_version'] = 'holder-evidence-use-v1'
    if private_input.get('stock_bar_context_version') is not None:
        # New requests opt in.  Old persisted findings retain their original
        # bytes; a legacy label is not rewritten at readback time.
        bar_context = private_input['stock_reference']['bar_context']
        finding['chart'].update(stock_bar_context_version=bar_context['contract'],
            stock_observed_bar_label=bar_context['observed_bar_label'],
            stock_bar_state=bar_context['bar_state'],
            stock_completed_session=bar_context['completed_session'],
            stock_bar_context=bar_context)
    return finding
