"""Reuse dated D; ordinary HTTP W/M; calendar-bounded historical technical input."""
from calendar import monthrange
from copy import copy
from dataclasses import replace
from datetime import date,timedelta
from functools import lru_cache
import hashlib,json
from pathlib import Path
import httpx
from app.schemas.thesis import PriceContext
from app.services.dated_technical_research import safe_endpoint,write_new,safe_service_diagnostic
from app.services.market_session import market_session_for_ticker,_exchange_calendar
from app.services.ohlcv_provider_integrity_service import inspect_normalized_ohlcv_rows
from app.services.provider_native_technical import MAX_COUNTS,FORMULAS


@lru_cache(maxsize=64)
def _extended_calendar(name,year):
    import exchange_calendars
    return exchange_calendars.get_calendar(name,start=date(year-1,1,1),end=date(year+2,1,1))


def period_end(label,timeframe,market):
    """Interpret an unchanged label by its containing calendar period."""
    if timeframe=='daily':return label
    if timeframe=='weekly':end=label+timedelta(days=6-label.weekday())
    elif timeframe=='monthly':end=label.replace(day=monthrange(label.year,label.month)[1])
    else:raise ValueError('unsupported_timeframe')
    calendar=_exchange_calendar('XKRX' if market=='kr' else 'XNYS')
    if end<calendar.first_session.date() or end>calendar.last_session.date():
        calendar=_extended_calendar('XKRX' if market=='kr' else 'XNYS',label.year)
    return calendar.date_to_session(end,direction='previous').date()


def select_historical(bars,*,timeframe,market,cutoff):
    if bars:
        from app.services.dated_bar_admission import admit_rows
        ticker=bars[0].get('_native_capture',{}).get('code')
        bars,_=admit_rows(bars,ticker=ticker,market=market,timeframe=timeframe,cutoff=cutoff)
    inspection=inspect_normalized_ohlcv_rows(bars,timeframe=timeframe)
    if bars and not inspection.valid:raise ValueError('invalid_historical_OHLCV')
    labels=[date.fromisoformat(b['date']) for b in bars]
    latest=max(labels) if labels else None
    used=[];excluded=[];ends={}
    for row,label in zip(bars,labels):
        end=period_end(label,timeframe,market);marker=str(row.get('bar_state') or row.get('completion_state') or '').upper()
        reason=None
        if marker in {'PARTIAL','PROVISIONAL','OPEN','LIVE','UNCONFIRMED','UNKNOWN','INVALID'}:reason='explicit_unconfirmed'
        elif label==latest:reason='latest_ambiguous_period_excluded'
        elif end>cutoff or label>cutoff:reason='period_ends_after_analysis_cutoff'
        if reason:excluded.append(dict(original_label=row['date'],period_end=end.isoformat(),reason=reason))
        else:used.append(row);ends[row['date']]=end.isoformat()
    return used,excluded,ends


def render_research_sr(context, *, ticker):
    """Apply the existing V3 display gate without promotion to a quote or rollout."""
    from app.services.kr_price_structure_selective_rollout_service import (
        KrPriceStructureEligibility, classify_kr_price_structure,
    )
    from app.services.price_structure_v3_renderer_service import (
        render_current_price_structure, validate_price_structure_render,
    )

    market, currency = ("KR", "KRW") if ticker.isdigit() else ("US", "USD")
    as_of = context.get("as_of")
    session = context.get("structure_basis_session")
    daily = context.get("coverage", {}).get("daily") or {}
    if (not as_of or not session or context.get("ticker") != ticker or context.get("market") != market
            or context.get("currency") != currency or context.get("security_basis") != f"{market}:{ticker}"
            or context.get("adjustment_basis") != "provider_adjusted_price_v1"
            or context.get("technical_source_scope") != "DATED_TECHNICAL_ANALYSIS"
            or context.get("native_current_price_qualified") is not False
            or context.get("current_quote") is not None
            or daily.get("actual_end_date") != session
            or session > as_of[:10]
            or not (context.get("native_dated_source") or {}).get("source_hash")):
        return None, "SOURCE_DATE_OR_PRICE_AUTHORITY_UNQUALIFIED"
    slots = ("nearest_support", "nearest_resistance", "major_structural_support", "major_structural_resistance")
    summary = {key: value for key, value in context["summary"].items() if key in slots}
    eligibility = classify_kr_price_structure({**context, "summary": summary})
    if eligibility == KrPriceStructureEligibility.BLOCKED:
        return None, "SR_CALC_FAILED"
    if eligibility == KrPriceStructureEligibility.OMIT_PRICE_STRUCTURE:
        return None, "SR_ZONE_NOT_USER_VISIBLE" if any(summary.values()) else "SR_ZONE_MISSING"
    rendered = render_current_price_structure(
        summary, ticker=ticker, as_of=as_of, current_price=context["current_price"], currency=currency,
        include_current_price=False, enforce_user_visible_proximity=True,
        security_basis=context["security_basis"], adjustment_basis=context["adjustment_basis"],
    )
    if not rendered.numeric_bindings:
        return None, "SR_ZONE_NOT_USER_VISIBLE"
    zones = {choice["zone"]["zone_id"]: choice["zone"] for choice in summary.values()
             if choice and choice.get("zone")}
    labels = {"daily": "일봉", "weekly": "주봉", "monthly": "월봉"}
    if any(binding["as_of"] != as_of or binding["currency"] != currency or not binding["source_refs"]
           or binding["source_timeframe"] not in labels
           or zones[binding["fact_ref"]]["ticker"] != ticker
           for binding in rendered.numeric_bindings):
        return None, "NUMERIC_BINDING_MISSING"
    lines = rendered.section.splitlines()[1:]
    if len(lines) != len(rendered.numeric_bindings):
        return None, "NUMERIC_BINDING_MISSING"
    section = "\n".join([f"{session} 차트 기준 참고 지지/저항", *[
        f"{line} · {labels[binding['source_timeframe']]}"
        for line, binding in zip(lines, rendered.numeric_bindings, strict=True)
    ]])
    bindings = tuple({**row, "chart_basis_session": session, "scope": "DATED_TECHNICAL_ONLY",
                      "current_price_qualified": False} for row in rendered.numeric_bindings)
    rendered = replace(rendered, section=section, numeric_bindings=bindings)
    if validate_price_structure_render(rendered).status != "PASS":
        return None, "NUMERIC_BINDING_MISSING"
    return rendered, eligibility.value


def project_research_sr(native, *, observed_at):
    """Reuse the native completion-selected bars and the same V3 construction."""
    from app.services.kr_price_structure_selective_rollout_service import build_kr_price_structure_runtime_context
    from app.services.us_price_structure_selective_rollout_service import build_us_price_structure_runtime_context

    daily = native.periods["daily"]
    if not daily.completed_as_of:
        return {}, None, "BAR_COMPLETION_NOT_PROVEN"
    builder = build_kr_price_structure_runtime_context if native.market == "kr" else build_us_price_structure_runtime_context
    try:
        context = builder(ticker=native.provider_code, cutoff=observed_at.isoformat(),
                          raw_by_timeframe=native.completed_periods(), observed_at=observed_at.isoformat(),
                          provider_limit=max(MAX_COUNTS.values()), provider_native=True)
    except (TypeError, ValueError):
        return {}, None, "SR_CALC_FAILED"
    rendered, status = render_research_sr(context, ticker=native.provider_code)
    return context, rendered, status


async def fetch_wm(client,*,symbol,market,timeframe,observed_at,analysis_cutoff,output,run_id,remaining):
    if timeframe not in {'weekly','monthly'}:raise ValueError('WM_only_no_daily_refetch')
    endpoint=safe_endpoint(client.settings.ohlcv_base_url);output=Path(output)
    if output.exists() or any(p.is_symlink() for p in (output,*output.parents)):raise ValueError('new_plain_output_required')
    output.mkdir(parents=True)
    params=dict(symbol=symbol,market=market.upper(),periods=timeframe,count=MAX_COUNTS[timeframe],
        include_indicators='true',indicator_limit=5,adjusted='true',include_investor_flows='false')
    headers={'X-Research-Run':run_id,'X-Research-Remaining-Max':str(remaining)}
    key=client.settings.ohlcv_api_key or client.settings.action_api_key
    if key:headers['X-API-Key']=key
    receipt=dict(symbol=symbol,market=market,timeframe=timeframe,params=params,
        observed_at=observed_at.isoformat(),analysis_cutoff=analysis_cutoff.isoformat(),
        scope='dated_technical_analysis',current_price_qualified=False,valuation_qualified=False)
    try:
        async with httpx.AsyncClient(base_url=endpoint,transport=client.transport,
                timeout=client.settings.ohlcv_timeout_seconds,follow_redirects=False) as c:
            response=await c.get('/ohlcv',params=params,headers=headers)
        raw=response.content;write_new(output/'response.body',raw)
        receipt.update(HTTP_status=response.status_code,body_sha256=hashlib.sha256(raw).hexdigest(),bytes=len(raw),
            physical_cumulative_count=int(response.headers.get('X-Research-Physical-Count','-1')),
            budget_instance=response.headers.get('X-Research-Budget-Instance'))
        service_pid = response.headers.get('X-Research-Service-PID')
        if service_pid and service_pid.isdigit():
            receipt['service_pid'] = int(service_pid)
        diagnostic=safe_service_diagnostic(response)
        if diagnostic:receipt['service_diagnostic']=diagnostic
        if response.headers.get('X-Research-Budget-Protocol')!='simple-research-budget-v1':raise ValueError('cost_meter_missing')
        if response.status_code!=200:raise ValueError('HTTP_error_STOP_no_retry')
        if len(raw)>8*1024**2:raise ValueError('response_too_large')
        payload=response.json()
        if payload.get('meta',{}).get('provider')!='kiwoom' or set(payload.get('periods',{}))!={timeframe}:raise ValueError('response_provider_or_period_mismatch')
        bars,_,_=client._decode_period_payload(payload,ticker=symbol,period=timeframe,adjusted=True,
            response_body_sha256=receipt['body_sha256'])
        from app.services.dated_bar_admission import admit_rows
        original_returned=len(bars);original_last_label=bars[-1]['date'] if bars else None
        bars,qa=admit_rows(bars,ticker=symbol,market=market,timeframe=timeframe,cutoff=analysis_cutoff)
        if qa:write_new(output/'DEBUG_SOURCE_EXCLUSION.json',json.dumps(qa,ensure_ascii=False,indent=2).encode())
        used,excluded,ends=select_historical(bars,timeframe=timeframe,market=market,cutoff=analysis_cutoff)
        write_new(output/'valid-historical-bars.json',json.dumps(used,ensure_ascii=False,indent=2).encode())
        receipt.update(returned=original_returned,used=len(used),excluded=excluded,
            latest_original_label=original_last_label,
            last_used_original_label=used[-1]['date'] if used else None,
            last_used_period_end=ends[used[-1]['date']] if used else None,
            period_end_by_original_label=ends,status='DATED_WM_RECEIVED' if used else 'TIMEFRAME_UNAVAILABLE')
        return bars,receipt
    except Exception as exc:
        receipt.update(status='FAILED_NO_RETRY',failure_type=type(exc).__name__)
        if isinstance(exc,ValueError) and str(exc).replace('_','').isalnum():receipt['failure_code']=str(exc)
        raise
    finally:write_new(output/'receipt.json',json.dumps(receipt,ensure_ascii=False,indent=2).encode())


def assemble(client,*,daily_root,wm_sources,symbol,market,observed_at,output):
    """Original daily response/selection remains immutable, no source recollection."""
    daily_root=Path(daily_root);receipt=json.loads((daily_root/'receipt.json').read_text())
    raw=(daily_root/'response.body').read_bytes()
    if hashlib.sha256(raw).hexdigest()!=receipt['body_sha256']:raise ValueError('daily_source_changed')
    cutoff=date.fromisoformat(receipt['actual_historical_as_of'])
    daily,_,_=client._decode_period_payload(json.loads(raw),ticker=symbol,period='daily',adjusted=True,
        response_body_sha256=receipt['body_sha256'])
    from app.services.dated_bar_admission import admit_rows
    snapshot_cutoff=date.fromisoformat(receipt.get('latest_completed_session') or receipt['actual_historical_as_of'])
    daily,daily_qa=admit_rows(daily,ticker=symbol,market=market,timeframe='daily',cutoff=snapshot_cutoff)
    internal_qa=[daily_qa] if daily_qa else []
    chosen=json.loads((daily_root/'valid-historical-bars.json').read_text())
    if not all(row in daily for row in chosen):raise ValueError('daily_selection_changed')
    approved={'daily':{r['date'] for r in chosen}};periods={'daily':daily};selection={}
    for tf,(bars,wm_receipt) in wm_sources.items():
        bars,qa=admit_rows(bars,ticker=symbol,market=market,timeframe=tf,cutoff=snapshot_cutoff)
        if qa:internal_qa.append(qa)
        used,excluded,ends=select_historical(bars,timeframe=tf,market=market,cutoff=cutoff)
        approved[tf]={r['date'] for r in used};periods[tf]=bars
        selection[tf]=dict(original_label=used[-1]['date'] if used else None,
            completed_period_end=ends[used[-1]['date']] if used else None,returned=len(bars),used=len(used),excluded=excluded)
    analysis=copy(client)
    analysis.completion_verifier=lambda row,tf,bound:row['date'] in approved.get(tf,set())
    context=analysis._finalize_native_context(ticker=symbol,context=PriceContext(price_source_scope='dated_technical_only'),
        adjusted_bars=periods,technical_acquisition={'request_count':0,'retry_count':0,'failure_classes':[]},
        as_of=observed_at,price_structure_enabled=True,dated_analysis_as_of=cutoff)
    from app.services.packet_owned_technical_context_service import load_packet_owned_technical_context
    from app.services.cross_market_decision_engine_service import build_decision_evidence_packet,compact_ai_context
    from app.services.kr_price_structure_selective_rollout_service import build_kr_price_structure_rollout_decision
    from app.services.us_price_structure_selective_rollout_service import build_us_price_structure_rollout_decision
    technical=load_packet_owned_technical_context(context.technical_context_payload(),ticker=symbol)
    packet=build_decision_evidence_packet(packet={'packet_id':'dated-DWM-'+symbol,'market':market,'assessment_date':cutoff.isoformat()},
        stock={'ticker':symbol,'company_name':symbol,'fact_catalog':[]},technical_context=technical)
    prompt=compact_ai_context(packet)
    prompt['dated_period_labels_and_ends']=selection
    prompt['native_field_semantics']=dict(FORMULAS,RETURN_20D='20 bars of the stated timeframe, NOT always20 calendar days',
        RETURN_60D='60 bars of the stated timeframe, NOT always60 calendar days')
    renderer=build_kr_price_structure_rollout_decision if market=='kr' else build_us_price_structure_rollout_decision
    rendered=renderer(context.chart.structure['price_structure_v3'],ticker=symbol,monitored_subject=True,enabled=True)
    if rendered.render_validation_errors:raise ValueError('SR_numeric_binding_failed')
    result=dict(symbol=symbol,market=market,daily_as_of=cutoff.isoformat(),observed_at=observed_at.isoformat(),
        WM_selection=selection,technical_input=context.technical_context_payload(),model_input_preview=prompt,
        SR=rendered.to_dict(),NO_SEND=rendered.section or 'NO_SR_CONFIRMED',models_called=0,
        current_price_qualified=False,valuation_qualified=False)
    output=Path(output)
    if output.exists():raise ValueError('new_combined_output_required')
    output.mkdir(parents=True)
    if internal_qa:write_new(output/'DEBUG_SOURCE_EXCLUSIONS.json',json.dumps(internal_qa,ensure_ascii=False,indent=2).encode())
    write_new(output/'TECHNICAL_MODEL_INPUT.json',json.dumps(prompt,ensure_ascii=False,indent=2).encode())
    write_new(output/'NO_SEND.json',json.dumps(result,ensure_ascii=False,indent=2).encode())
    write_new(output/'NO_SEND.md',('DATED D/W/M / NO-SEND\nDaily historical as-of: '+cutoff.isoformat()
        +'\nW/M original labels and completed ends: '+json.dumps(selection,ensure_ascii=False)+'\n'+result['NO_SEND']).encode())
    return result
