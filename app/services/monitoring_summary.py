"""Deterministic cohort presentation from the existing accepted detailed plans.

No model, price derivation engine, new investment authority, or source I/O.
The logical message plan includes one summary alongside the market and stocks.
"""
from datetime import datetime
from decimal import ROUND_FLOOR
from zoneinfo import ZoneInfo

from app.services.model_timeout_retry import (
    B2_FORMAT_OMISSION_BY_CLASSIFICATION, B2_OUTPUT_OMISSION_STATUSES, B2_SEMANTIC_REJECTED,
)
from app.services.night_futures import night_comparison_label
from app.services.regular_summary_presentation import (
    REGULAR_ACTION_SUMMARY as REGULAR_ACTION_SUMMARY, REGULAR_ACTION_SUMMARY_V2,
    REGULAR_ACTION_SUMMARY_V3, REGULAR_ACTION_SUMMARY_V4, REGULAR_ACTION_SUMMARY_V5,
    REGULAR_ACTION_SUMMARY_V6, REGULAR_ACTION_SUMMARY_V7,
    REGULAR_ACTION_SUMMARIES,
)
from app.services.unified_snapshot_contract import digest
from app.services.model_subject_partition import OMISSION_LABELS as SUBJECT_OUTPUT_OMISSION_LABELS


TIMEOUT_OMISSION_STATUSES = frozenset({
    'CORE_UNISSUED_TIMEOUT', 'A_UNISSUED_TIMEOUT', 'B_UNISSUED_TIMEOUT', 'B2_UNISSUED_TIMEOUT',
})
B2_OUTPUT_OMISSION_LABELS = {
    B2_FORMAT_OMISSION_BY_CLASSIFICATION['RESPONSE_FORM_FAILURE']: 'B2 응답 JSON 형식 오류',
    B2_FORMAT_OMISSION_BY_CLASSIFICATION['PROVIDER_SCHEMA_FAILURE']: 'B2 응답 전송 스키마 불일치',
    B2_SEMANTIC_REJECTED: 'B2 응답 의미 검증 거절',
}
B2_OUTPUT_OMISSION_LABELS.update(SUBJECT_OUTPUT_OMISSION_LABELS)
RECOVERY_OMISSION_LABELS = {
    'NOT_ATTEMPTED_DEADLINE': 'CORE 단독 복구 미시도 (마감)',
    'NOT_ATTEMPTED_BUDGET': 'CORE 단독 복구 미시도 (호출 예산)',
}
RECOVERY_OMISSION_LABELS.update({
    f'{stage}_NOT_ATTEMPTED_{cause}': f'{stage} 미시도 ({label})'
    for stage in ('CORE', 'A', 'B', 'B2')
    for cause, label in (('DEADLINE', '보호 일정·실행 마감'), ('BUDGET', '실행 계획 호출 한도'))
})
OMISSION_STATUSES = TIMEOUT_OMISSION_STATUSES | B2_OUTPUT_OMISSION_STATUSES | RECOVERY_OMISSION_LABELS.keys() | SUBJECT_OUTPUT_OMISSION_LABELS.keys()
COMPACT_SUMMARY = 'compact-summary-v2'
SUMMARY_PRESENTATIONS = {COMPACT_SUMMARY, *REGULAR_ACTION_SUMMARIES}
_UNSPECIFIED = object()


def summary_presentation(message):
    binding = message['summary_binding']
    if 'presentation_version' not in binding:
        return None
    version = binding['presentation_version']
    if version not in SUMMARY_PRESENTATIONS:
        raise ValueError('unknown_summary_presentation_version')
    return version


def telegram_message_parts(message):
    from app.services.analysis_report_service import telegram_render_parts

    text = message['text']
    if 'summary_binding' not in message or summary_presentation(message) is None:
        return telegram_render_parts(text)
    if len(text.encode('utf-16-le')) // 2 <= 4096:
        return [text]
    # Leave room for transport numbering and preserve whole accepted text lines.
    chunks, current, width = [], [], 0
    for line in text.splitlines(keepends=True):
        size = len(line.encode('utf-16-le')) // 2
        if size > 4000:
            raise ValueError('summary_semantic_line_exceeds_telegram_limit')
        if width + size > 4000:
            chunks.append(''.join(current))
            current, width = [], 0
        current.append(line)
        width += size
    chunks.append(''.join(current))
    parts = [f'[{i}/{len(chunks)}]\n{chunk}' for i, chunk in enumerate(chunks, 1)]
    if any(len(part.encode('utf-16-le')) // 2 > 4096 for part in parts):
        raise ValueError('summary_telegram_part_exceeds_utf16_limit')
    return parts


def preopen_source_context(source):
    """Keep only actual checked scopes and existing event IDs; unknown stays visible."""
    owned = source.get('preopen_source', {})
    watermarks = dict(owned.get('event_watermarks', {}))
    events = source.get('event_view', {})
    receipt, binding = events.get('receipt', {}), events.get('binding', {})
    provider = binding.get('provider')
    if provider:
        checked = (receipt.get('request_started_at') is not None and receipt.get('received_at') is not None
                   and binding.get('denial') in (None, 'no_qualified_business_event')
                   and not (binding.get('coverage') or {}).get('gaps'))
        watermarks[provider] = dict(status='CHECKED' if checked else 'UNAVAILABLE',
            acquisition_class=receipt.get('acquisition_class'),
            coverage='BOUNDED_NEWS_SEARCH', requested_at=receipt.get('request_started_at'),
            received_at=receipt.get('received_at'), source_query_cutoff=receipt.get('source_query_cutoff'),
            ids=sorted({row['event_fingerprint'] for row in binding.get('selected', ())
                        if row.get('status') == 'PASS' and row.get('event_fingerprint')}),
            source_receipt_sha256=receipt.get('source_receipt_sha256'))
    return dict(security=owned.get('security'), event_watermarks=watermarks)


def _preopen_stock(packet, plan, base, context, output, assessment, session, selected,
                   support_row, scenario_row, scenario_value, price_review=None):
    from app.services.new_buyer_base_contract import number

    source = base.source_stock
    valuation = base.valuation
    currency, security_id = valuation.currency, plan.authorization.security_id
    projection = source.get('completed_session_current_price') or {}
    close_ref = next((key for row in plan.rows if row.section == 'price'
                      for key in row.numeric_registry_keys if key.endswith(':fields.current_price')), None)
    close = (valuation.price if close_ref and session is not None
        and projection.get('availability') == 'AVAILABLE'
        and projection.get('price_as_of') == session == valuation.price_session.isoformat()
        and projection.get('current_price') == valuation.price
        and projection.get('currency') == currency
        and projection.get('adjustment_basis') == valuation.price_basis else None)
    sc = assessment.scenario or {}
    support = None
    if support_row is not None:
        ref = support_row.source_fact_ids[0]
        evidence = next(row for row in packet.evidence if row.ref_id == ref)
        from app.services.entry_candidate_basis import statement

        entries = base.accepted_calibration.entries
        support = dict(candidate_id=output['timing_context']['selected'], ref=ref,
            low=entries['tactical_watch_low'], high=entries['tactical_watch_high'],
            timeframe=statement({'statement': evidence.statement}).get('timeframe'),
            status=sc.get('status'))
    stop_row = next((row for row in plan.rows if row.row_id == 'price:selected-support-invalidation'), None)
    stop = float(assessment.invalidation_price) if stop_row is not None else None
    target, rr = scenario_value('current_target'), scenario_value('current_rr')
    target_basis = sc.get('current_target_basis') if target is not None else None
    applicable_from = (close if close is not None and stop is not None and target is not None
        and stop < close < target and rr is not None and target_basis
        and sc.get('possible_current_barrier') is None and not sc.get('current_rr_reason')
        and not sc.get('current_overlap') and not sc.get('active_obstacle') else None)
    current_scenario = None
    if stop_row is not None or scenario_row is not None:
        current_scenario = dict(target=target, target_basis=target_basis, stop=stop,
            stop_ref=assessment.invalidation_ref if stop is not None else None,
            stop_timeframe=assessment.invalidation_timeframe if stop is not None else None,
            status=sc.get('status'), rr=rr, possible_barrier=scenario_value('possible_current_barrier'),
            reason=sc.get('current_rr_reason'), applicable_from=applicable_from)
        basis = sc.get('possible_current_barrier_basis')
        if isinstance(basis, dict) and all(scenario_value('possible_current_barrier_basis.' + bound) is not None
                                          for bound in ('zone_low', 'zone_high')):
            current_scenario['possible_barrier_basis'] = basis
    band_target = scenario_value('band_target')
    support_scenario = None
    if scenario_row is not None:
        support_scenario = dict(target=band_target,
            target_basis=sc.get('band_target_basis') if band_target is not None else None,
            assumption=sc.get('band_target_assumption') if band_target is not None else None,
            rr=scenario_value('band_rr'), intersection=sc.get('rr2_intersection'),
            rr2_low=scenario_value('rr2_low'), rr2_high=scenario_value('rr2_high'),
            reason=sc.get('band_reason'), overlap=sc.get('band_overlap'))
        blocker = sc.get('band_blocker_basis')
        if blocker == 'SAME_AS_CURRENT_BARRIER':
            blocker = (current_scenario or {}).get('possible_barrier_basis')
        elif not all(scenario_value('band_blocker_basis.' + bound) is not None for bound in ('zone_low', 'zone_high')):
            blocker = None
        if isinstance(blocker, dict):
            support_scenario['blocker_basis'] = blocker
    history = context.get('historical_price_context') or {}
    review = output.get('economic_price_review') or {}
    side = review.get('preferred_boundary', 'NONE')
    boundary = number(selected.get(side.lower())) if selected and side in ('LOW', 'HIGH') else None
    candidate_row = next((row for row in plan.rows if row.row_id == 'valuation:historical-price-context'), None)
    if boundary is not None and 'economic_price_diagnostics' in context:
        boundary = boundary.quantize(number(1 if currency == 'KRW' else '.01'), rounding=ROUND_FLOOR)
    if (boundary is None or boundary <= 0 or not candidate_row
            or selected.get('candidate_sha256') not in candidate_row.source_hashes):
        boundary = None
    quote = history.get('current_price') or {}
    comparable = (boundary is not None and selected.get('currency') == quote.get('currency') == currency
                  and close is not None and quote.get('as_of') == session and quote.get('basis') == valuation.price_basis
                  and number(quote.get('value')) == number(close)
                  and (selected.get('quote_basis_comparable') is True
                       or 'economic_price_diagnostics' not in context and not selected.get('origin')))
    economics = dict(candidate_id=review.get('candidate_id'), origin=selected.get('origin', 'HISTORICAL_REFERENCE') if selected else None,
        side=side, price=float(boundary) if boundary is not None else None,
        price_basis=valuation.price_basis if comparable else None,
        status='CONDITIONAL' if boundary is not None else 'UNSELECTED' if selected else
            'UNRESOLVED' if history.get('candidates') else 'UNAVAILABLE')
    if 'valuation_method_owner' in context:
        from app.services.valuation_method_owner import projection as method_projection
        method = method_projection(context, output)
        if method['preferred_value'] is not None:
            method_row = next((row for row in plan.rows if row.row_id == 'valuation:independent-method-scenario'), None)
            if method_row is None or method['catalog_sha256'] not in method_row.source_hashes:
                raise ValueError('summary_independent_method_render_binding')
            economics = dict(candidate_id=method['candidate_id'], origin='MODEL_ASSUMPTION_SCENARIO',
                side=method['selection']['boundary'].upper(), price=method['preferred_value'],
                price_basis=None, status='CONDITIONAL', candidate_sha256=method['catalog_sha256'],
                current_price_comparison=method['comparison']['state'])
    if price_review and 'archive_outcome' in price_review and economics.get('origin') != 'MODEL_ASSUMPTION_SCENARIO':
        economics['selection_outcome'] = price_review['archive_outcome']
        if selected and candidate_row and selected['candidate_sha256'] in candidate_row.source_hashes:
            economics['candidate_sha256'] = selected['candidate_sha256']
    provenance = preopen_source_context(source)
    technical = output.get('technical_assessment', {})
    review = context.get('technical_review') or {}
    dated = {}
    recent = review.get('frames',{}).get('daily',{}).get('lows',{}).get('latest')
    if (recent and review.get('as_of')==session and close is not None
            and any(r.row_id=='price:dated-observations' and digest(review) in r.source_hashes
                    for r in plan.rows) and current_scenario and current_scenario.get('stop')):
        dated['completed_observation'] = dict(as_of=session, day=recent['day'], known=recent['known'],
            recent_low=recent['low'], currency=currency, scope='OBSERVATION_ONLY',
            close_lost=recent['close_lost'], source_sha256=digest(review))
    return dict(version=1, security_id=security_id, market=packet.market, **dated,
        exchange=(provenance['security'] or {}).get('exchange') or projection.get('exchange'), currency=currency,
        price_basis=valuation.price_basis if close is not None else None, price_precision=1 if currency == 'KRW' else .01,
        close=close, close_ref=close_ref if close is not None else None, close_session=session,
        close_reason=None if close is not None else 'COMPLETED_CLOSE_UNAVAILABLE',
        support=support, current_scenario=current_scenario, support_scenario=support_scenario, economics=economics,
        active_material_risk=bool(context['active_risk_refs']), confidence_veto=bool(context['confidence_veto_refs']),
        technical_state=technical.get('state'), technical_change=technical.get('change'),
        entry_quality=assessment.quality, entry_reason=assessment.reason_code, **provenance)


def _rr_basis(quality, rr, target, barrier):
    if quality == 'BLOCKED' or rr is None or target is None:
        return None
    return 'ENTRY 적격 저항 기준' + (' · 중간 장벽 역할 미확정' if barrier is not None else '')


def accepted_stock_summary(packet, plan, entry_context):
    from app.services.detailed_stock_message_v2 import (
        _completed_price_session, _economic_price_projection, _entry_assessment, _technical_label, final_entry_action,
    )
    from app.services.kr_forward_valuation_message import FPER_BASIS_FORMAT, KrForwardMessagePlan
    from app.services.detailed_stock_message_service import reference_price_display
    from app.services.new_buyer_base_contract import number
    from app.services.price_structure_v3_renderer_service import _price_display

    base = plan.base.base if isinstance(plan.base, KrForwardMessagePlan) else plan.base
    from app.services.new_buyer_request_owner import semantic_input

    context = semantic_input(plan.b2_request)
    output = plan.b2_result['output']['new_buyer_shadow']
    decision = base.accepted_calibration.decision
    session = _completed_price_session(packet,base,plan.authorization.security_id)
    assessment = _entry_assessment(context,output['timing_context'],entry_context,packet.market,session)
    action = final_entry_action(output,context,assessment)
    currency = base.valuation.currency
    def price(value):
        return _price_display(value,currency) if value is not None else '미산출'
    technical = output.get('technical_assessment',{})
    state = _technical_label(technical)
    support = next((r for r in plan.rows if r.row_id=='price:accepted-tactical-support'),None)
    scenario = next((r for r in plan.rows if r.row_id=='price:selected-support-rr'),None)
    entries = base.accepted_calibration.entries
    sc = assessment.scenario or {}
    keys = set(scenario.numeric_registry_keys if scenario else ())
    def value(field):
        key = sc.get('evidence_ref','').removeprefix('canonical:')+':fields.entry_scenario.'+field
        if key not in keys:
            return None
        owner, dot, bound = field.partition('.')
        value = sc.get(owner)
        return value.get(bound) if dot and isinstance(value, dict) else value
    rr = number(value('current_rr'))
    rr_text = ('2배 미만' if rr is not None and rr < 2 and f'{rr:.2f}'=='2.00'
               else f'{rr:.2f}배' if rr is not None else '미산출')
    from app.services.investor_display import FINAL_DISPLAY_REVISIONS
    if rr is not None and plan.display_revision in FINAL_DISPLAY_REVISIONS:
        from app.services.rr_display import precise_rr_display
        rr_text = precise_rr_display(rr)
    low, high = value('rr2_low'),value('rr2_high')
    rr2 = (price(low)+'–'+price(high) if low is not None and high is not None else
           '교집합 없음' if scenario and sc.get('rr2_intersection')=='EMPTY' else
           '표시 정밀도 미만' if scenario and sc.get('rr2_intersection')=='BELOW_DISPLAY_PRECISION' else '미산출')
    if assessment.quality=='BLOCKED':
        rr_text=rr2='구조 재검토'
    rr_basis = _rr_basis(assessment.quality, rr, value('current_target'), value('possible_current_barrier'))
    historical = context.get('historical_price_context') or {}
    review = output.get('economic_price_review') or {}
    selected = next((r for r in historical.get('candidates',()) if r['candidate_id']==review.get('candidate_id')),None)
    eligible = (context['business_gate']['v2_business_gate_pass'] and not context['active_risk_refs']
                and not context['confidence_veto_refs']
                and context['valuation_evaluability']['evaluability_state']=='EVALUABLE')
    economic = ('시나리오 미확정' if historical.get('candidates') and eligible
                else '선택 제한' if historical.get('candidates') else '미산출')
    if selected:
        economic = '선호가 미선택'
        if review.get('preferred_boundary') in ('LOW','HIGH'):
            ceiling = number(selected[review['preferred_boundary'].lower()])
            precision = number(1 if currency=='KRW' else '0.01')
            ceiling = ceiling.quantize(precision,rounding=ROUND_FLOOR)
            if ceiling > 0:
                economic = price(float(ceiling))+' 이하 선호'
                if (('economic_price_diagnostics' in context or selected.get('origin')=='PROVIDER_QUARTERLY_REFERENCE')
                        and selected.get('quote_basis_comparable') is not True):
                    economic += '(조건부·가격기준 미확정)'
    projection = _economic_price_projection(context, output)
    method = None
    if 'valuation_method_owner' in context:
        from app.services.valuation_method_owner import projection as method_projection, presentation_lines
        method = method_projection(context, output)
        if method['preferred_value'] is not None:
            economic = price(method['preferred_value']) + ' 이하 조건부 선호 검토 (모델 가정)'
    action_class = ('REVIEW_NOW' if action=='신규 매수 검토 가능'
                    else 'CONDITIONAL' if action.startswith('조건부 신규 매수 검토 가능')
                    else 'AVOID' if output['new_buyer']=='AVOID' else 'WAIT')
    quote = reference_price_display(base.valuation.price,currency) if base.valuation.price is not None else '미산출'
    fper_basis = next((row.text for row in plan.rows if row.row_id == 'valuation:CURRENT_FY1_FPER'
                       and row.formatting_contract == FPER_BASIS_FORMAT), None)
    action_first = context.get('step2_quality_version') == 1
    from app.services import decision_presentation
    decision_view = decision_presentation.enabled(context)
    invalidation_format = ('selected-support-invalidation-registry-v2' if decision_view
                           else 'selected-support-invalidation-registry-v1')
    invalidation = next((row.text for row in plan.rows if row.row_id == 'price:selected-support-invalidation'
                         and row.formatting_contract == invalidation_format), None)
    from app.services.source_quality_presentation import verify as source_quality
    quality = source_quality(context)
    from app.services.integrated_valuation_policy import CURRENT_ONLY, history_enabled
    from app.services.investor_display import INVESTOR_DISPLAY_REVISIONS, REFINED_DISPLAY_REVISIONS
    from app.services.price_coverage_display import chart_reference_projection
    chart_reference = (chart_reference_projection(base.source_stock,
                        include_kr=plan.display_revision in REFINED_DISPLAY_REVISIONS)
                       if plan.display_revision in INVESTOR_DISPLAY_REVISIONS else None)
    return dict(ticker=packet.ticker,status='COMPLETE',price=quote,
        **({'chart_reference': chart_reference} if chart_reference is not None else {}),
        **({'valuation_history_policy': CURRENT_ONLY} if not history_enabled(context) else {}),
        **({'financial_limitation': base.acceptance['financial_limitation']}
           if base.acceptance.get('financial_limitation') else {}),
        **({'source_quality': quality} if quality is not None else {}),
        **({'fper_basis': fper_basis} if fper_basis else {}),
        **({'valuation_metrics': decision_presentation.qualified_metric_projection(context),
            'entry_observations': decision_presentation.entry_observations(context, assessment),
            'current_obstacle': decision_presentation.current_overlap_projection(
                packet, base, assessment, session)}
           if decision_view else {}),
        **({'action_first': True, 'summary_presentation': 'CONCISE_REASONS_V1'} if action_first else {}),
        **({'invalidation': invalidation} if action_first and invalidation else {}),
        overall=decision['overall_direction'],holder={'HOLDABLE':'HOLD','REVIEW':'REVIEW','REDUCE':'REDUCE'}[decision['holder']],
        economic=output['new_buyer'],technical=state,entry_quality=assessment.quality,
        rr=rr_text, **({'rr_basis': rr_basis} if rr_basis else {}), support=(price(entries['tactical_watch_low'])+'–'+price(entries['tactical_watch_high']) if support else '미산출'),
        rr2=rr2,economic_preferred=economic,action=action,action_class=action_class,
        **({'economic_method': method} if method is not None else {}),
        **({'price_review': projection} if projection is not None else {}), plan_sha256=plan.acceptance_sha256,
        preopen=_preopen_stock(packet, plan, base, context, output, assessment, session, selected,
                               support, scenario, value, projection))


def _concise_stock_lines(row):
    fields = [('RR', row['rr'], row.get('rr_basis')), ('지지', row['support'], None),
              ('RR2', row['rr2'], None)]
    review = row.get('price_review')
    if review is None:
        fields.append(('경제 선호가', row['economic_preferred'], None))
    groups = {}
    for label, value, basis in fields:
        shared_display = value in {'미산출', '구조 재검토'} or label in {'지지', 'RR2'}
        groups.setdefault((value, basis, None if shared_display else label), []).append(label)
    conditions = []
    for (value, basis, _), labels in groups.items():
        condition = f"{'·'.join(labels)} {value}"
        conditions.append(f'{condition} ({basis})' if basis else condition)
    lines = [f"{row['ticker']} {row['price']} | 신규 · {row['action']}",
             f"종합 {row['overall']} · 보유 {row['holder']} · 기술 {row['technical']}"]
    if row.get('invalidation'):
        lines.append(row['invalidation'])
    lines.append(' | '.join(conditions))
    if 'fper_basis' in row:
        lines.append(row['fper_basis'])
    if review is not None:
        from app.services.detailed_stock_message_v2 import _economic_price_lines

        lines.extend(_economic_price_lines(review, compact=True, merge_summary_repeats=True))
    return lines


def _render(market, completed, cutoff, rows, completed_night=(), night_missing=()):
    stamp = datetime.fromisoformat(cutoff).astimezone(ZoneInfo('Asia/Seoul')).date().isoformat()
    done = [r for r in rows if r['status']=='COMPLETE']
    counts = {k:sum(r['economic']==k for r in done) for k in ('ATTRACTIVE','WAIT','AVOID')}
    immediate = sum(r['action_class']=='REVIEW_NOW' for r in done)
    conditional = sum(r['action_class']=='CONDITIONAL' for r in done)
    lines = [('한국' if market=='kr' else '미국')+' 종목 Summary',
        f'기준 완료장 {completed} · 분석 기준일 {stamp} KST',
        f'분석 완료 {len(done)}/{len(rows)} · 신규매수 검토 가능 {immediate+conditional} (일반 {immediate}, 조건부 {conditional})',
        f"기업·가격 매력 {counts['ATTRACTIVE']} · 대기 {counts['WAIT']} · 회피 {counts['AVOID']} · 미완료/제한 {len(rows)-len(done)}",
        '가격은 기준 종가·관찰 구간이며 매수 주문가가 아님. RR2는 기존 구조 유지 전제.']
    for night in completed_night:
        kis_only = 'reference_session' in night
        if kis_only:
            change = night['change_pct']
            comparison = night_comparison_label(night['reference_session'])
            if change is not None:
                comparison += f" {change:+.2f}%"
        else:
            change = night['day_change_pct']
            comparison = f"주간장 대비 {change:+.2f}%" if change is not None else "주간장 대비 미산출"
        unit = 'pt' if kis_only else ''
        lines.append(f"한국 완료 야간 · {night['label']} {night['close']:,.2f}{unit} ({night['date']}) · {comparison}")
    lines.extend(night_missing)
    reviews = [row['price_review'] for row in done if 'price_review' in row]
    if reviews:
        adopted = sum(review['candidate'] is not None for review in reviews)
        boundaries = sum(review['candidate'] is not None and review['preferred_boundary'] in ('LOW', 'HIGH')
                         for review in reviews)
        lines.append(f'가격 검토 완료 {len(reviews)}종목 · 가치 시나리오 채택 {adopted} · 선호 경계 선택 {boundaries}')
    for group,title in (('ATTRACTIVE','기업·가격 매력 있음'),('WAIT','경제적 조건 대기'),('AVOID','신규매수 회피'),('LIMIT','분석 미완료·제한')):
        selected = [r for r in rows if (r.get('economic')==group if group!='LIMIT' else r['status']!='COMPLETE')]
        if not selected:
            continue
        lines.extend(('',title))
        for row in selected:
            if row['status']!='COMPLETE':
                status = row['status']
                if status in TIMEOUT_OMISSION_STATUSES:
                    label = status.split('_',1)[0]+' 타임아웃·분석 미완료'
                elif status in B2_OUTPUT_OMISSION_LABELS:
                    label = B2_OUTPUT_OMISSION_LABELS[status]+'·분석 미완료'
                elif status in RECOVERY_OMISSION_LABELS:
                    label = RECOVERY_OMISSION_LABELS[status]
                else:
                    label = '판단 자료 부족(OBSERVE) · '+row.get('price','미확보')
                lines.append(row['ticker']+' — '+label)
                continue
            if row.get('summary_presentation') == 'CONCISE_REASONS_V1':
                lines.extend(_concise_stock_lines(row))
                continue
            rr_note = ' (' + row['rr_basis'] + ')' if row.get('rr_basis') else ''
            if row.get('action_first'):
                lines.append(f"{row['ticker']} {row['price']} | 신규 · {row['action']}")
                lines.append(f"종합 {row['overall']} · 보유 {row['holder']} · 기술 {row['technical']} · RR {row['rr']}{rr_note}")
            else:
                lines.append(f"{row['ticker']} {row['price']} | {row['overall']} · 보유 {row['holder']} · 기술 {row['technical']} · RR {row['rr']}{rr_note}")
            if 'fper_basis' in row:
                lines.append(row['fper_basis'])
            technical = f"지지 {row['support']} | RR2 {row['rr2']}"
            if 'price_review' in row:
                from app.services.detailed_stock_message_v2 import _economic_price_lines
                review = row['price_review']
                economics = _economic_price_lines(review, compact=True)
                if 'business_method_links' in review:
                    lines.extend((*economics, technical))
                else:
                    lines.extend((technical, *economics))
            else:
                lines.append(technical + f" | 경제 {row['economic_preferred']}")
            if row.get('invalidation'):
                lines.append(row['invalidation'])
            if not row.get('action_first'):
                lines.append(row['action'])
    return '\n'.join(lines)


def _compact_conditions(row, review):
    observed = row.get('preopen') or {}
    fields = [f"현재 RR {row['rr']}"]
    if row.get('rr_basis'):
        fields[-1] += f" ({row['rr_basis'].removeprefix('ENTRY ')})"
    if row['support'] != '미산출':
        fields.append(f"지지 {row['support']}")
    fields.append(f"지지 진입 가정 RR2 {row['rr2']}")
    if row.get('invalidation'):
        stop = (observed.get('current_scenario') or {}).get('stop')
        if stop is not None and observed.get('currency'):
            from app.services.price_structure_v3_renderer_service import _price_display
            frame = (observed.get('current_scenario') or {}).get('stop_timeframe')
            labels = {'D': '일봉', 'W': '주봉', 'M': '월봉', 'daily': '일봉', 'weekly': '주봉', 'monthly': '월봉'}
            label = labels.get(frame, frame)
            qualified = f' ({label} 완료봉)' if label else ' (완료봉)'
            fields.append(f"무효화 {_price_display(stop, observed['currency'])}{qualified}")
        else:
            fields.append(row['invalidation'])
    candidate = (review or {}).get('candidate')
    if candidate:
        from app.services.price_structure_v3_renderer_service import _price_display
        from app.services.new_buyer_v2_contract import price_method
        currency = candidate['currency']
        low, high = (_price_display(candidate[key], currency) for key in ('low', 'high'))
        value = f"경제 조건 {price_method(candidate)} {low}–{high}"
        if candidate.get('quote_basis_comparable') is not True:
            value += ' (현재가 비교 기준 미확정)'
        fields.append(value)
    if row['economic_preferred'] not in {'미산출', '선택 제한', '시나리오 미확정', '선호가 미선택'}:
        fields.append('경제 ' + row['economic_preferred'])
    return fields


def _compact_review(row, review, history_gaps):
    if not review:
        return []
    flags = {'ACTIVE_RISK': '현재 중대 위험', 'BUSINESS_GATE': '기업 근거 미충족',
             'CONFIDENCE_VETO': '확신 제한', 'VALUATION_UNRESOLVED': '가치평가 미확정'}
    reasons = []
    thesis = review.get('business') or {}
    if (not review['arithmetic_count'] or not review['selectable_count']) and review.get('selection_limits'):
        reasons.extend(flags[key] for key in review['selection_limits'] if key in flags
                       and not (key == 'ACTIVE_RISK' and thesis.get('assessment') == 'CURRENT_MATERIAL'
                                and thesis.get('reason')))
    if review['arithmetic_count'] and review['selectable_count'] and not review.get('candidate'):
        reasons.append('가치 시나리오 미선택')
    denominator_labels = {'NONPOSITIVE': '0 이하', 'BASIS_UNRESOLVED': '기준 미확정', 'MISSING': '미확보'}
    metrics = {'PER': 'EPS', 'PBR': 'BPS'}
    gaps = {}
    for scope, label in (('official', '공시'), ('provider', '공급자')):
        for metric, values in sorted(review.get('inputs', {}).get(scope, {}).items()):
            if gap := denominator_labels.get(values['denominator_status']):
                gaps.setdefault((label, gap), []).append(metrics.get(metric, metric))
            history = values['history_status']
            if history in {'MISSING', 'INSUFFICIENT'}:
                history_gaps.setdefault((label, history), {}).setdefault(row['ticker'], []).append(metric)
    reasons.extend(f"{scope} {'·'.join(fields)} {gap}" for (scope, gap), fields in gaps.items())
    methods = review.get('methods', {})
    labels = {'PRIMARY': '주 방법', 'SUPPORTING': '보조 방법', 'UNSUITABLE': '부적합', 'INSUFFICIENT': '판단 유보'}
    method_reasons = {}
    for method, decision in sorted(methods.items()):
        method_reasons.setdefault(decision['reason'], []).append(f"{method} {labels[decision['suitability']]}")
    reasons.extend(f"{'·'.join(labels)} · {reason}" for reason, labels in method_reasons.items())
    assessment = thesis.get('assessment')
    if thesis.get('reason') and (assessment in {'CURRENT_MATERIAL', 'UNRESOLVED'} or row['economic'] == 'AVOID'):
        label = flags['ACTIVE_RISK'] if assessment == 'CURRENT_MATERIAL' else (
            '위험 중요도 미확정' if assessment == 'UNRESOLVED' else '사업 판단')
        if thesis['reason'] not in method_reasons:
            reasons.append(f"{label} · {thesis['reason']}")
    return list(dict.fromkeys(reasons))


def _render_compact(market, completed, cutoff, rows, completed_night=(), night_missing=()):
    stamp = datetime.fromisoformat(cutoff).astimezone(ZoneInfo('Asia/Seoul')).date().isoformat()
    done = [row for row in rows if row['status'] == 'COMPLETE']
    immediate = sum(row['action_class'] == 'REVIEW_NOW' for row in done)
    conditional = sum(row['action_class'] == 'CONDITIONAL' for row in done)
    lines = [('한국' if market == 'kr' else '미국') + ' 종목 Summary',
        f'기준 완료장 {completed} · 분석 기준일 {stamp} KST',
        f'분석 완료 {len(done)}/{len(rows)} · 신규매수 검토 {immediate} · 조건부 {conditional}']
    for night in completed_night:
        change = night['change_pct'] if 'reference_session' in night else night['day_change_pct']
        reference = night_comparison_label(night['reference_session']) if 'reference_session' in night else '주간장 대비'
        value = f" {change:+.2f}%" if change is not None else ' 미산출' if 'reference_session' not in night else ''
        unit = 'pt' if 'reference_session' in night else ''
        lines.append(f"한국 완료 야간 · {night['label']} {night['close']:,.2f}{unit} ({night['date']}) · {reference}{value}")
    lines.extend(night_missing)
    def shared_line(label, tokens):
        first, pending = len(lines), []
        for token in tokens:
            if pending and len((', '.join((*pending, token))).encode('utf-16-le')) // 2 > 900:
                lines.append(', '.join(pending))
                pending = []
            pending.append(token)
        if pending:
            lines.append(', '.join(pending))
        if first < len(lines):
            lines[first] = f'{label} · {lines[first]}'

    no_candidate = [row['ticker'] for row in done if row.get('price_review') is not None
                    and not row['price_review']['arithmetic_count']]
    if no_candidate:
        shared_line('경제 가격 후보 미생성', no_candidate)
    history_gaps = {}
    for group, title in (('ATTRACTIVE', '기업·가격 매력 있음'), ('WAIT', '경제적 조건 대기'),
                         ('AVOID', '신규매수 회피'), ('LIMIT', '분석 미완료·제한')):
        selected = [row for row in rows if (row.get('economic') == group if group != 'LIMIT'
                    else row['status'] != 'COMPLETE')]
        if not selected:
            continue
        lines.extend(('', title))
        for row in selected:
            status = row['status']
            if status != 'COMPLETE':
                if status in TIMEOUT_OMISSION_STATUSES:
                    label = status.split('_', 1)[0] + ' 타임아웃·분석 미완료'
                else:
                    label = B2_OUTPUT_OMISSION_LABELS.get(status) or RECOVERY_OMISSION_LABELS.get(status) or (
                        '판단 자료 부족(OBSERVE) · 보유 미확인 · ' + row.get('price', '가격 미확보'))
                lines.append(f"{row['ticker']} — {label}")
                continue
            review = row.get('price_review')
            lines.append(f"{row['ticker']} {row['price']} | 신규 · {row['action']} "
                         f"| 종합 {row['overall']} · 보유 {row['holder']}")
            lines.append(' · '.join(_compact_conditions(row, review)))
            lines.extend(_compact_review(row, review, history_gaps))
    if history_gaps:
        lines.extend(('', '가치평가 이력 공통'))
        for (scope, gap), subjects in history_gaps.items():
            label = '적격 역사분포 부족' if gap == 'INSUFFICIENT' else '역사배수 미확보'
            shared_line(f"{scope} {label}", (f"{t}({'·'.join(m)})" for t, m in subjects.items()))
    return '\n'.join(lines)


def summary_message(*, market,generation,subjects,messages,omitted,completed,cutoff,market_message=None,
                    presentation_version=None, regular_context=None):
    expected = set(subjects)
    if len(expected)!=len(subjects) or set(omitted)-expected:
        raise ValueError('summary_subject_scope')
    by_id = {m['message_id']:m for m in messages}
    if len(by_id)!=len(messages) or set(by_id)!=expected-set(omitted):
        raise ValueError('summary_detail_coverage')
    rows=[]
    for ticker in subjects:
        if ticker in omitted:
            status = omitted[ticker]['status']
            if status not in OMISSION_STATUSES:
                raise ValueError('summary_unknown_omission')
            row = dict(ticker=ticker,status=status,omission_sha256=digest(omitted[ticker]))
            if presentation_version in {REGULAR_ACTION_SUMMARY_V2, REGULAR_ACTION_SUMMARY_V3,
                                         REGULAR_ACTION_SUMMARY_V4, REGULAR_ACTION_SUMMARY_V5,
                                         REGULAR_ACTION_SUMMARY_V6, REGULAR_ACTION_SUMMARY_V7}:
                for key in ('attempts', 'retry_not_attempted'):
                    if key in omitted[ticker]:
                        row[key] = omitted[ticker][key]
            rows.append(row)
        else:
            m=by_id[ticker]
            row=m['summary_row']
            if row['ticker']!=ticker or row['plan_sha256']!=m['plan_sha256'] or m['generation_id']!=generation:
                raise ValueError('summary_detail_plan_drift')
            rows.append(row)
    binding=dict(market=market,generation=generation,subjects=list(subjects),completed=completed,cutoff=cutoff,rows=rows)
    night = (market_message or {}).get('completed_kr_night_summary') or []
    night_missing = (market_message or {}).get('kis_night_missing') or []
    if night or night_missing:
        if (market_message['message_id'] != 'MARKET_' + market.upper()
                or market_message['generation_id'] != generation
                or len({row['fact_ref'] for row in night}) != len(night)):
            raise ValueError('summary_night_market_binding_drift')
        binding['completed_kr_night_parent'] = dict(
            plan_sha256=market_message['plan_sha256'], observations=night)
        if night_missing:
            binding['completed_kr_night_parent']['missing'] = night_missing
    if presentation_version in REGULAR_ACTION_SUMMARIES:
        from app.services.regular_summary_presentation import render_regular_summary, verify_regular_context

        verify_regular_context(regular_context, market=market, generation=generation, subjects=subjects, rows=rows,
                               presentation_version=presentation_version)
        if (not market_message or market_message['message_id'] != 'MARKET_' + market.upper()
                or market_message['generation_id'] != generation):
            raise ValueError('regular_summary_market_binding_drift')
        if presentation_version == REGULAR_ACTION_SUMMARY_V7:
            from app.services.regular_summary_presentation import bind_v7_detail_quotes
            # These already accepted, plan-bound display lines add no numeric
            # authority and do not rewrite the original per-stock Summary rows.
            regular_context = bind_v7_detail_quotes(regular_context, messages)
        binding.update(presentation_version=presentation_version, regular_context=regular_context,
                       regular_market_plan_sha256=market_message['plan_sha256'])
        text = render_regular_summary(market=market, completed=completed, cutoff=cutoff, rows=rows,
            context=regular_context, market_message=market_message,
            omission_labels=B2_OUTPUT_OMISSION_LABELS | RECOVERY_OMISSION_LABELS)
    elif presentation_version == COMPACT_SUMMARY:
        binding['presentation_version'] = presentation_version
        text = _render_compact(market, completed, cutoff, rows, night, night_missing)
    elif presentation_version is None:
        text = _render(market, completed, cutoff, rows, night, night_missing)
    else:
        raise ValueError('unknown_summary_presentation_version')
    return dict(message_id='SUMMARY_'+market.upper(),generation_id=generation,text=text,
        plan_sha256=digest(binding),content_sha256=digest(text),summary_binding=binding)


def verify_summary_message(*, messages,market,subjects,omitted,expected_cutoff=None,
                           expected_generation=None,expected_completed=None,expected_presentation=_UNSPECIFIED):
    matches=[m for m in messages if m['message_id']=='SUMMARY_'+market.upper()]
    if len(matches)!=1:
        raise ValueError('summary_message_missing_or_duplicate')
    actual=matches[0]
    binding=actual['summary_binding']
    version = summary_presentation(actual)
    ids=['MARKET_'+market.upper(),'SUMMARY_'+market.upper(),*[t for t in subjects if t not in omitted]]
    if ([m['message_id'] for m in messages] != ids
            or (expected_cutoff is not None and binding['cutoff'] != expected_cutoff)
            or (expected_generation is not None and actual['generation_id'] != expected_generation)
            or (expected_completed is not None and binding['completed'] != expected_completed)
            or (expected_presentation is not _UNSPECIFIED and version != expected_presentation)):
        raise ValueError('summary_frozen_cohort_binding_drift')
    expected=summary_message(market=market,generation=actual['generation_id'],subjects=subjects,
        messages=[m for m in messages if m['message_id'] in subjects],omitted=omitted,
        completed=binding['completed'],cutoff=binding['cutoff'],market_message=messages[0],
        presentation_version=version, regular_context=binding.get('regular_context'))
    if any(actual.get(k)!=v for k,v in expected.items()):
        raise ValueError('summary_message_content_drift')
