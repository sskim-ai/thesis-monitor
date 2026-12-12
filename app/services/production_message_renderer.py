"""Current-session rendering through accepted Market, business and valuation owners."""
from copy import deepcopy
from dataclasses import dataclass

from app.services.accepted_calibration_message_service import AcceptedMarketCalibration
from app.services.accepted_stock_plan import stock_plan
from app.services.cross_market_decision_engine_service import DecisionEvidencePacket
from app.services.daily_digest_renderer import render_daily_digest
from app.services.detailed_stock_message_service import DetailedStockMessagePlan, build_detailed_plan
from app.services.detailed_stock_message_v2 import build_detailed_plan_v2, render_detailed_v2
from app.services.kr_forward_valuation_context import calibration_context
from app.services.kr_forward_valuation_message import KrForwardMessagePlan, build_plan as build_kr_plan
from app.services.market_display_plan import build_display_plan
from app.services.production_b2_execution import parse_authorization
from app.services.unavailable_price_valuation import parse_view, shadow_request_context
from app.services.unified_snapshot_contract import digest
from scripts import m12ds_r4_r4_market as market_owner


def source_only_message(owner, handle):
    """Explicit unsent review route; never an accepted investment message."""
    from app.services.source_only_report import render_source_only_report

    return render_source_only_report(owner, handle)


def market_message(session, *, sector_taxonomy_version=None, macro_display_capture=None,
                   fx_observations=(),fx_source_policy=None,fx_cutoff=None,ecos_fx_body=None,ecos_fx_prior=(),
                   allow_partition=False, include_preopen=False):
    if macro_display_capture is not None:
        raise ValueError('sealed_macro_capture_offline_source_only_not_current_owner')
    data = session.projected[session.market]
    packet, context = data['packet'], data['context']
    output = session.markets[session.market]
    source = packet['market_context']
    if (market_owner.validate_market(output, context)['status'] != 'PASS'
            or market_owner.numeric_boundary(context, source)['status'] != 'PASS'):
        raise ValueError('production_market_render_owner_gap')
    display = build_display_plan(source, market=session.market, assessment_date=packet['assessment_date'],
        eligible_refs=context['request_eligible_refs'], display_view=data['views']['display'],
        sector_taxonomy_version=sector_taxonomy_version, macro_display_capture=macro_display_capture,
        fx_observations=fx_observations,fx_source_policy=fx_source_policy,fx_cutoff=fx_cutoff,
        ecos_fx_body=ecos_fx_body,ecos_fx_prior=ecos_fx_prior)
    receipt = dict(status='PASS', errors=[], market=session.market, assessment_date=packet['assessment_date'],
        source_context_sha256=digest(source), decision_sha256=digest(output),
        numeric_catalog_sha256=digest(context['numeric_catalog']), display_plan_sha256=digest(display.model_dump(mode='json')))
    plan = AcceptedMarketCalibration(market=session.market, assessment_date=packet['assessment_date'],
        source_context=source, decision=output, acceptance=receipt, acceptance_sha256=digest(receipt),
        numeric_catalog=context['numeric_catalog'], display_plan=display)
    message = dict(message_id='MARKET_'+session.market.upper(), generation_id=session.gen,
        text=render_daily_digest(None, accepted_market=plan), plan_sha256=digest(plan.model_dump(mode='json')))
    from app.services.investor_report_data import project_market_display

    message['report_market'] = project_market_display(display.model_dump(mode='json'), source, output)
    completed_night = []
    for claim in context['numeric_catalog']['claims']:
        if claim['claim_type'] != 'COMPLETED_KR_NIGHT':
            continue
        details = claim['metadata']
        close = claim['components'][0]['exact_value']
        pct = next((part['exact_value'] for part in claim['components'] if part['value_role'] == 'RETURN'), None)
        completed_night.append(dict(fact_ref=details['fact_ref'], claim_id=claim['claim_id'],
            date=details['sourced_observation'], label=details['compact_label'], close=close,
            **(dict(change_pct=pct, reference_session=details['reference_session'],
                    reference_date=details['reference_date']) if 'kis_night_policy' in details
               else dict(day_change_pct=pct))))
    if completed_night:
        message['completed_kr_night_summary'] = completed_night
    if (source.get('night_futures_ownership') or {}).get('kis_night_policy'):
        missing = source.get('night_futures_cautions') or []
        if missing:
            message['kis_night_missing'] = missing
    if include_preopen:
        from app.services.preopen_sources import saved_market_rows

        saved = saved_market_rows(display, source)
        if saved:
            message['preopen_market'] = saved
    if session.market == 'us':
        from app.services.selected_news_rate_limit import disclose
        subjects=set(session.fresh_stocks)
        message = disclose(message, [s.get('event_view', {}) for s in session.fresh_stocks.values()],
            expected_count=len(subjects),allow_partition=allow_partition)
    return message


@dataclass(frozen=True)
class PreparedStockRender:
    packet: DecisionEvidencePacket
    base: DetailedStockMessagePlan | KrForwardMessagePlan
    entry_context: dict
    market_guard: dict


def prepare_accepted_stock(*, packet, accepted, source, core, pass_a, pass_b_context,
                           forward, valuation_context, market_context):
    base = build_detailed_plan(packet=packet, accepted=accepted, source_stock=source,
        core=core, pass_a=pass_a, valuation=parse_view(source['valuation_view']))
    if packet.market == 'kr':
        if forward is None or calibration_context(forward) != valuation_context:
            raise ValueError('production_kr_forward_render_owner_gap')
        base = build_kr_plan(packet, base, forward)
    guard = market_context.get('korean_night_futures', {})
    return PreparedStockRender(packet, base, shadow_request_context(pass_b_context, source),
                               {k: guard[k] for k in ('state', 'economic_use') if k in guard})


def prepare_stock_message(session, ticker):
    source = session.fresh_stocks[ticker]
    packet = DecisionEvidencePacket.model_validate(source['evidence_packet'])
    return prepare_accepted_stock(packet=packet, accepted=stock_plan(session, ticker, packet), source=source,
        core=session.cores[ticker], pass_a=session.arows[ticker], pass_b_context=session.bctx[ticker],
        forward=session.source.get('forward_views', {}).get(ticker) if session.market == 'kr' else None,
        valuation_context=session.valuation_context(ticker) if session.market == 'kr' else None,
        market_context=getattr(session, 'projected', {}).get(session.market, {}).get('context', {}))


def finish_stock_message(prepared, request, authorization, result, *, include_summary, private_holder=None,
                         display_revision=None):
    packet, entry_context = prepared.packet, prepared.entry_context
    plan = build_detailed_plan_v2(packet=packet, base=prepared.base, b2_request=request,
        entry_context=entry_context, b2_result=result, authorization=authorization,
        display_revision=display_revision)
    message = dict(message_id=packet.ticker, **render_detailed_v2(packet, plan, entry_context=entry_context))
    from app.services.monitoring_summary import accepted_stock_summary

    report_row = accepted_stock_summary(packet, plan, entry_context)
    message['report_row'] = deepcopy(report_row)
    base = plan.base.base if isinstance(plan.base, KrForwardMessagePlan) else plan.base
    decision = base.accepted_calibration.decision
    buyer = plan.b2_result['output']['new_buyer_shadow']
    message['report_detail'] = dict(
        valuation_state=(buyer.get('valuation_context') or {}).get('state'),
        overall_reason=decision.get('overall_reason'), holder_reason=decision.get('holder_reason'),
        economic_reason=buyer.get('economic_reason'),
        technical_reason=(buyer.get('technical_assessment') or {}).get('reason'),
        sections=[row.model_dump(mode='json') for row in plan.rows],
    )
    if include_summary:
        message['summary_row'] = report_row
    if packet.market == 'us':
        context = {'korean_night_futures': prepared.market_guard}
        if market_owner.excluded_night_narrative_errors(message, context, fields=('text',)):
            raise ValueError('production_stock_excluded_night_narrative')
        from app.services.selected_news_rate_limit import disclose
        message = disclose(message, [prepared.base.source_stock.get('event_view', {})],
                           expected_count=1, allow_partition=include_summary)
    if private_holder is not None:
        if include_summary or message.get('NO_SEND') is not True:
            raise ValueError('private_holder_requires_exact_no_send_render')
        from app.services.exact_research_holder import project_holder

        projection, stock = private_holder
        message['personal_holder'] = project_holder(projection, stock, packet=packet, plan=plan,
            entry_context=entry_context, company_text_sha256=message['content_sha256'], include_evidence_use=True)
    return message


def stock_message(session, ticker, b2_row, *, execution_profile=None, include_summary=False, private_holder=None):
    prepared = prepare_stock_message(session, ticker)
    return finish_stock_message(prepared, session.b2_request(ticker),
        parse_authorization(b2_row['authorization'], execution_profile=execution_profile),
        b2_row['result'], include_summary=include_summary,
        **({'private_holder':private_holder} if private_holder is not None else {}))


def limitation_message(session, ticker, *, include_summary=False):
    from app.services.detailed_stock_message_service import build_unknown_plan, detailed_render
    from app.services.selected_news_rate_limit import disclose

    decision = session.limitation_decision(ticker)
    prepared = session.prepared[ticker]
    source = session.fresh_stocks[ticker]
    packet = DecisionEvidencePacket.model_validate(source['evidence_packet'])
    plan = build_unknown_plan(source_stock=source, source_authority=prepared['source_authority'],
        local_seed=session.limitation_seed(ticker), decision=decision, execution_generation_id=session.gen,
        valuation=parse_view(source['valuation_view']), context_only_display=True)
    rendered = detailed_render(packet, plan)
    if rendered.ticker != ticker or not rendered.validation.valid:
        raise ValueError('production_limitation_render_reject')
    message = dict(message_id=ticker, generation_id=session.gen,
        decision_mode='UNKNOWN_LIMIT', text=rendered.text, plan_sha256=plan.acceptance_sha256,
        limitation_decision_sha256=digest(decision))
    from app.services.detailed_stock_message_service import reference_price_display
    from app.services.monitoring_summary import preopen_source_context

    report_row = dict(ticker=ticker, status='UNKNOWN_LIMIT',
        price=reference_price_display(plan.valuation.price,plan.valuation.currency) if plan.valuation.price is not None else '미확보',
        plan_sha256=plan.acceptance_sha256,
        preopen=dict(version=1, market=session.market, security_id=plan.valuation.security_id,
                     **preopen_source_context(source)))
    if limited_financial := plan.acceptance.get('financial_limitation'):
        report_row['financial_limitation'] = limited_financial
    message['report_row'] = deepcopy(report_row)
    if include_summary:
        message['summary_row'] = report_row
    return disclose(message, [source.get('event_view', {})], expected_count=1,allow_partition=include_summary)
