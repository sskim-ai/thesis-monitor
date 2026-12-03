"""Private holder view of the already accepted common-engine stock plan."""

from app.services.unified_snapshot_contract import digest


def project_holder(projection, stock, *, packet, plan, entry_context, company_text_sha256):
    from app.services.kr_forward_valuation_message import KrForwardMessagePlan
    from app.services.monitoring_summary import accepted_stock_summary

    context = projection['context']
    summary = accepted_stock_summary(packet, plan, entry_context)
    b2 = plan.b2_result['output']['new_buyer_shadow']
    base = plan.base.base if isinstance(plan.base, KrForwardMessagePlan) else plan.base
    common_holder_reason = base.accepted_calibration.decision['holder_reason']
    canonical_holder = summary['holder']
    risk_refs = b2['active_risk_refs']
    if canonical_holder == 'REDUCE' or canonical_holder == 'REVIEW' and risk_refs:
        action, reason = 'REDUCE', 'ACCEPTED_HOLDER_DOWNSIDE_REVIEW'
    elif (canonical_holder == 'HOLD' and summary['economic'] == 'ATTRACTIVE'
            and summary['action_class'] == 'REVIEW_NOW' and not risk_refs):
        action, reason = 'ADD', 'ACCEPTED_BUSINESS_PRICE_AND_ENTRY_REVIEW'
    else:
        action, reason = canonical_holder, 'ACCEPTED_COMMON_HOLDER_VIEW'

    current = projection['calculations']['current']
    executions = [row['state'] for row in current if row['action'] == action]
    execution_review = {'HOLD': 'NO_TRADE', 'REVIEW': 'REVIEW_ONLY'}.get(action)
    if execution_review is None:
        if 'ASSUMED_FILL' in executions:
            execution_review = 'CONDITIONAL_ON_SUPPLIED_ASSUMPTIONS'
        elif executions:
            execution_review = 'ACTUAL_CONSTRAINTS_UNRESOLVED_OR_FAILED'
        else:
            execution_review = 'ACTUAL_TRADE_PARAMETERS_NOT_SUPPLIED'

    completed = summary['preopen']['close_session']
    chart_session = stock.get('bar_as_of_label')
    chart_state = ('CONDITIONAL_REFERENCE' if chart_session == completed and completed
                   else 'HISTORICAL_REFERENCE_ONLY' if chart_session and completed and chart_session < completed
                   else 'NOT_ELIGIBLE_AT_COMPLETED_SESSION')
    chart_reason = {
        'CONDITIONAL_REFERENCE': 'STOCK_OPINION_REVIEW_ONLY_CANONICAL_TIMING_UNCHANGED',
        'HISTORICAL_REFERENCE_ONLY': 'STOCK_BEFORE_CANONICAL_COMPLETED_SESSION',
        'NOT_ELIGIBLE_AT_COMPLETED_SESSION': 'STOCK_SESSION_UNVERIFIED_OR_AFTER_COMPLETED_SESSION',
    }[chart_state]
    labels = {'HOLD': '보유 유지', 'ADD': '증액', 'REDUCE': '축소', 'REVIEW': '보유 논지 재검토'}
    condition = {
        'ADD': '확인된 가격·보유수량·가용현금으로 증액 후 노출과 손실 한도를 다시 점검합니다.',
        'REDUCE': '확인된 보유수량과 축소 후 노출, 실제 체결가를 점검합니다.',
        'HOLD': '공통 판단에서 확인한 위험과 기술 구조의 변화를 관찰합니다.',
        'REVIEW': '공통 판단에서 제시한 제약과 사업 위험을 확인합니다.',
    }[action]
    execution_text = {
        'NO_TRADE': '현재 보유 수량을 변경하는 계산은 없습니다.',
        'REVIEW_ONLY': '실행 조치는 판단 보완 후 검토합니다.',
        'CONDITIONAL_ON_SUPPLIED_ASSUMPTIONS': '입력한 조건이 충족된다는 가정에서만 체결 비교가 가능합니다.',
        'ACTUAL_CONSTRAINTS_UNRESOLVED_OR_FAILED': '입력 조건으로는 실제 실행 가능 여부를 확정하기 어렵습니다.',
        'ACTUAL_TRADE_PARAMETERS_NOT_SUPPLIED': '실제 거래 수량이나 체결 조건이 확인되지 않았습니다.',
    }[execution_review]
    review = dict(context_sha256=projection['sha256'], state=action,
        statement=f'{labels[action]} 검토. 이미 수락된 공통 분석과 개인 실행 제약을 적용했습니다.',
        conditions=[condition],
        uses=[
            dict(item='user_inputs', state='USED' if context['user_inputs'] else 'NOT_USED',
                 reason='확인된 값과 예시를 분리해 거래 가정의 계산 범위를 표시합니다.'),
            dict(item='independent_analysis', state='CONDITIONAL' if chart_state == 'CONDITIONAL_REFERENCE' else 'NOT_USED',
                 reason='Stock 의견은 별도 참고 자료로 표시하고 공통 분석의 가격·기업 근거는 유지합니다.'),
            dict(item='current_choices', state='USED' if context['current_choices'] else 'NOT_USED',
                 reason='제공한 현재 선택을 실행 여부 검토에 사용합니다.'),
            dict(item='future_scenarios', state='CONDITIONAL' if context['future_scenarios'] else 'NOT_USED',
                 reason='제공한 미래 조건의 체결·미체결·체결 전 실패를 각각 비교합니다.'),
        ])
    return dict(
        contract='tm-common-private-holder-v1', state='CONSUMED', context_sha256=projection['sha256'],
        projection_sha256=digest(projection), canonical_plan_sha256=plan.acceptance_sha256,
        canonical_b2_sha256=digest(plan.b2_result), company_text_sha256=company_text_sha256,
        ticker=packet.ticker,
        review=review,
        canonical=dict(holder=canonical_holder, economic=summary['economic'], technical=summary['technical'],
                       holder_reason=common_holder_reason, entry_review=summary['action_class'],
                       exact_entry_condition=summary['action'], active_risk_refs=risk_refs),
        current=dict(action=action, reason=reason, actual_execution=execution_review, candidate_states=executions),
        chart=dict(disposition=chart_state, reason=chart_reason, stock_completed_session=chart_session,
                   canonical_completed_session=completed, receipt_reference=context['stock']['receipt_reference'],
                   handoff_sha256=context['stock']['handoff_sha256'],
                   review_evidence_ids=context['stock']['evidence_ids'],
                   independent_view=context['independent_analysis']),
        input_status={key: value['status'] for key, value in context['user_inputs'].items() if value is not None},
        calculations=projection['calculations'],
        text=f"개인 보유 관점 · {labels[action]} 검토\n{common_holder_reason}\n{condition}\n{execution_text}",
    )
