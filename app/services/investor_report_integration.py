"""Small render-boundary adapters; consume accepted inputs without new analysis."""
from __future__ import annotations

from copy import deepcopy
from collections.abc import Mapping
import json
from pathlib import Path

from app.services.analysis_topology import BUSINESS


def _source(snapshot):
    return snapshot.get('collection', {}).get('monitoring_input', {})


def _financial_contexts(source, business_contexts):
    result = {}
    for ticker, prepared in source.get('prepared', {}).items():
        if not isinstance(prepared, dict):
            continue
        result[ticker] = dict(
            core_input=deepcopy(business_contexts.get(ticker) or prepared.get('core_input') or {}),
            view=deepcopy(prepared.get('view') or {}),
            forward=deepcopy(source.get('forward_views', {}).get(ticker) or {}),
        )
    return result


def session_report_context(session, request, *, include_summary):
    """Use the captured BUSINESS_CORE context, never build another request."""
    source = _source(request['snapshot'])
    contexts = {}
    for row in getattr(session, 'captured', {}).get(BUSINESS, ()):
        context_file = Path(row['directory']) / 'subject-context.json'
        if context_file.is_file():
            contexts.update(json.loads(context_file.read_bytes()))
    market_source = session.projected[session.market]
    completed = market_source['packet']['market_context']['session'][
        'latest_completed_regular_session_date']
    return dict(kind='regular' if include_summary else 'research', market=session.market,
        generation=session.gen, completed=completed,
        cutoff=request['snapshot'].get('child_binding', {}).get('cutoff'),
        financial_contexts=_financial_contexts(source, contexts))


def attach_stock_report_context(messages, report_context):
    """Carry display pairs on freshly rendered messages before VALIDATE.

    The renderer's new report_row + report_detail identify fresh render
    objects. Untouched legacy messages are not enriched or reaccepted here.
    Reused metadata is retained verbatim; the caller owns the fresh-message
    scope and invokes this before the existing canonical validation digest.
    """
    from app.services.investor_report_data import project_financial_pairs, project_valuation_rows
    from app.services.investor_report_material import project_material_financials

    contexts = report_context.get('financial_contexts', {})
    for message in messages:
        row, detail = message.get('report_row'), message.get('report_detail')
        if not isinstance(row, Mapping) or not isinstance(detail, Mapping):
            continue
        ticker = row.get('ticker') or message.get('message_id')
        financial = contexts.get(ticker, {})
        if not isinstance(financial, Mapping):
            financial = {}
        view = financial.get('view') or {}
        reasons = {key: deepcopy(detail[key]) for key in
            ('overall_reason', 'holder_reason', 'economic_reason', 'technical_reason')
            if detail.get(key) is not None}
        if detail.get('valuation_state'):
            reasons['valuation_state'] = {'state': detail['valuation_state']}
        # Typed render rows already contain the accepted source/basis wording;
        # copy it rather than parsing the complete rendered message again.
        reasons['valuation_lines'] = [deepcopy(item) for item in detail.get('sections', ())
            if isinstance(item, Mapping) and item.get('section') == 'valuation']
        if 'report_financial_pairs' not in message:
            # This branch identifies a fresh render. Keep older stored messages
            # (including their absence of material metadata) byte-stable.
            if row.get('status') == 'COMPLETE' and 'report_material_financials' not in message:
                material = project_material_financials(financial.get('core_input'), ticker)
                if material:
                    message['report_material_financials'] = material
            message['report_financial_pairs'] = (project_financial_pairs(
                financial.get('core_input'), view) if row.get('status') == 'COMPLETE' else [])
        if 'report_valuation' not in message:
            message['report_valuation'] = project_valuation_rows(
                row, reasons, view, financial.get('forward'))


def preserved_report_context(record, reader):
    """Read frozen context beside verified old results; no accept/reseal path."""
    snapshot, binding = record['snapshot'], record['child_binding']
    source = _source(snapshot)
    market = binding['market']
    contexts = {}
    base = reader.root / 'market' / 'canonical' / 'sealed' / 'requests' / 'business-core' / market
    if base.is_dir():
        for path in sorted(base.glob('batch-*/subject-context.json')):
            value = reader.json(path.relative_to(reader.root).as_posix())
            if isinstance(value, dict):
                contexts.update(value)
    result = dict(market=market, kind='regular' if binding.get('include_summary') else 'research',
        generation=binding.get('run_id'), cutoff=binding.get('cutoff'),
        financial_contexts=_financial_contexts(source, contexts))
    market_source = source.get('markets', {}).get(market)
    if market_source:
        from app.services.market_display_plan import build_display_plan

        packet, context = market_source['packet'], market_source['context']
        display = build_display_plan(packet['market_context'], market=market,
            assessment_date=packet['assessment_date'], eligible_refs=context['request_eligible_refs'],
            display_view=market_source.get('views', {}).get('display'),
            sector_taxonomy_version='sector-universe-user-confirmed-v2')
        result.update(market_display=display.model_dump(mode='json'), market_source=market_source,
            completed=packet['market_context']['session']['latest_completed_regular_session_date'])
        response = record.get('stage_responses', {}).get('MARKET', {}).get('value', {})
        rows = response.get('output', {}).get('rows', [])
        if rows:
            result['market_decision'] = deepcopy(rows[0].get('output', {}))
    return result


def opening_report_context(market, window, base, sources, generated_at, effective):
    """Keep opening observations separate from the reused regular decisions."""
    return dict(kind='preopen', market=market, generation=base.generation_id,
        completed=base.session.isoformat() if base.session else None,
        opening_session=window.opening_session.isoformat(),
        cutoff=min(window.collection_end, generated_at).isoformat(),
        generated_at=generated_at.isoformat(), base_status=base.status,
        regular_messages=deepcopy(list(effective.messages)),
        opening_sources={'coverage': deepcopy(sources.get('coverage', []))})


def retain_terminal_report(state, render_output):
    """Additional presentation metadata never replaces the canonical messages."""
    if render_output.get('investor_report') is not None:
        state['investor_report'] = deepcopy(render_output['investor_report'])


def verify_terminal_report(cycle, terminal, render_output, messages):
    """Check the new artifacts only when a new render actually produced them."""
    receipt = render_output.get('investor_report')
    if receipt is None and terminal.get('investor_report') is None:
        return
    if receipt is None or terminal.get('investor_report') != receipt:
        raise ValueError('investor_report_terminal_reference_changed')
    from app.services.investor_report import verify_report_bundle

    verify_report_bundle(Path(cycle) / 'render' / 'investor-report', receipt, messages)
