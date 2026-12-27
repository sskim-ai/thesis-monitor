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


def previous_regular_context(run_root, *, market, completed, cutoff, current_source=None):
    """Read only the exact preceding scheduled COMPLETE result and its bound Source."""
    from datetime import date, datetime
    from app.services.investor_report_data import build_report_document
    from app.services.market_session import preceding_exchange_session_date
    from app.services.preopen_base import EXCHANGES, read_preopen_base
    from app.services.preopen_roster import roster_projection
    from app.services.research_artifact_budget import plain_path
    from app.services.unified_snapshot_contract import digest

    unavailable = dict(previous_lookup={'status': 'UNAVAILABLE'})
    try:
        as_of = datetime.fromisoformat(cutoff)
        previous = preceding_exchange_session_date(EXCHANGES[market], date.fromisoformat(completed))
        if previous is None or as_of.utcoffset() is None:
            return unavailable
        expected = previous.isoformat()
        unavailable = dict(expected_previous_completed=expected, previous_lookup={
            'status': 'UNAVAILABLE', 'expected_completed': expected, 'reason': 'EXACT_COMPLETE_REGULAR_REQUIRED'})
        base = read_preopen_base(run_root, market, previous, allow_reference=False, as_of=as_of)
        if (base.selected_kind != 'REGULAR' or base.selected_status != 'COMPLETE'
                or base.session != previous or base.completed_at is None or not base.terminal['child_binding'].get('include_summary')):
            return unavailable
        child_path = plain_path(base.consumer_dir / 'terminal.json')
        child = json.loads(child_path.read_bytes())
        if any(child.get(k) != base.terminal.get(k) for k in (
                'status', 'child_binding', 'messages', 'messages_sha256',
                'normal_messages_sent', 'failure_notifications_sent', 'stage_receipts')):
            return unavailable
        snapshot = base.source_snapshot()
        roster = roster_projection(snapshot, base.snapshot_pin)
        security = {row['ticker']: ((row.get('preopen') or {}).get('security') or {}).get(
                    'canonical_security_id') for row in roster['rows']}
        report = build_report_document(base.messages, report_context=dict(
            kind='regular', market=market, completed=expected, generation=base.generation_id))
        report['stocks'] = [r for r in report['stocks'] if r.get('status') == 'COMPLETE'
                            and r.get('security_id') and r['security_id'] == security.get(r['ticker'])]
        if not report['stocks']:
            return unavailable
        if current_source:
            from app.services.completed_observation_change import changed_observation
            for stock in report['stocks']:
                delta = changed_observation(_source(snapshot), current_source, stock, expected, completed, market)
                if delta:
                    stock['same_day_observation'] = delta
        return dict(expected_previous_completed=expected, previous_regular_document=report,
            previous_lookup=dict(status='VERIFIED_EXACT_PREVIOUS_REGULAR', completed=expected,
                generation=base.generation_id, source_generation=base.source_generation_id,
                messages_sha256=base.messages_sha256, consumed_snapshot_sha256=base.snapshot_pin,
                terminal_sha256=digest(child), eligible_securities=len(report['stocks'])))
    except (OSError, TypeError, ValueError, KeyError, AttributeError, OverflowError):
        return unavailable


def session_report_context(session, request, *, include_summary, regular_run_root=None):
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
    result = dict(kind='regular' if include_summary else 'research', market=session.market,
        generation=session.gen, completed=completed,
        cutoff=request['snapshot'].get('child_binding', {}).get('cutoff'),
        financial_contexts=_financial_contexts(source, contexts))
    if include_summary and regular_run_root is not None:
        result.update(previous_regular_context(regular_run_root, market=session.market,
            completed=completed, cutoff=result['cutoff'], current_source=source))
    return result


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


def preserved_report_context(record, reader, *, regular_run_root=None):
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
    if result['kind'] == 'regular' and regular_run_root is not None:
        result.update(previous_regular_context(regular_run_root, market=market,
            completed=result.get('completed'), cutoff=result['cutoff']))
    return result


def opening_report_context(market, window, base, sources, generated_at, effective, *, current_monitoring_subjects=None, unbased=()):
    """Keep opening observations separate from the reused regular decisions."""
    return dict(kind='preopen', market=market, generation=base.generation_id,
        completed=base.session.isoformat() if base.session else None,
        opening_session=window.opening_session.isoformat(),
        cutoff=min(window.collection_end, generated_at).isoformat(),
        generated_at=generated_at.isoformat(), base_status=base.status,
        regular_messages=deepcopy([m for m in effective.messages
            if current_monitoring_subjects is None or (m["message_id"] in current_monitoring_subjects and m["message_id"] not in unbased)
            or m["message_id"].startswith(("MARKET_", "SUMMARY_"))]),
        **({"current_monitoring_subjects":list(current_monitoring_subjects),
            "monitoring_cohort_changed":bool(unbased) or set(current_monitoring_subjects) != set(base.subjects)}
           if current_monitoring_subjects is not None else {}),
        expected_base_session=window.base_session.isoformat(),
        identity_only=(getattr(base, 'lookup_source', None) or {}).get('kind') == 'CURRENT_REGISTRATION_IDENTITY_ONLY',
        prior_collector_unknown=(sources.get('collection_report') or {}).get('prior_collector_outcome') == 'UNCONFIRMED',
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
