"""The report is a second presentation of accepted results, never a new run."""
import asyncio
from copy import deepcopy
from datetime import date, datetime, timezone
import json
from pathlib import Path
import socket
import sqlite3
from types import SimpleNamespace

import pytest

from app.services.analysis_topology import BUSINESS, INTEGRATED, INTEGRATED_CONTRACT, research_stages
from app.services.investor_report import write_report_bundle, verify_report_bundle
from app.services.investor_report_integration import (
    opening_report_context, retain_terminal_report, session_report_context, verify_terminal_report,
)
from app.services.unified_snapshot_contract import digest


@pytest.fixture(autouse=True)
def no_external_work(monkeypatch):
    def denied(*_args, **_kwargs):
        raise AssertionError('report integration is offline and has no operating database')
    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.setattr(sqlite3, 'connect', denied)


def _market():
    return dict(message_id='MARKET_KR', generation_id='accepted-run', text='수락된 시장 원문', NO_SEND=True)


def test_render_context_uses_captured_business_inputs_without_rebuilding(tmp_path):
    folder = tmp_path / 'captured'
    folder.mkdir()
    contexts = {'ALPHA': {'economic_context': {'observations': [{'ref_id': 'already-reported'}]}}}
    path = folder / 'subject-context.json'
    path.write_text(json.dumps(contexts))
    source = {'prepared': {'ALPHA': {'view': {'projection': {'comparisons': []}},
                                     'core_input': {'economic_context': {'observations': []}}}},
              'forward_views': {'ALPHA': {'kis': {'current_fper': {'display_value': '3.14'}}}}}
    snapshot = dict(collection={'monitoring_input': source}, child_binding={'cutoff': '2026-12-11T07:00:00Z'})
    session = SimpleNamespace(market='kr', gen='accepted-run',
        captured={BUSINESS: [{'directory': str(folder)}]},
        projected={'kr': {'packet': {'market_context': {'session': {
            'latest_completed_regular_session_date': '2026-12-11'}}}}},
        build=lambda *_: pytest.fail('a report must not rebuild analysis inputs'))
    before = deepcopy(snapshot), path.read_bytes()
    result = session_report_context(session, {'snapshot': snapshot}, include_summary=False)
    assert result['kind'] == 'research'
    assert result['financial_contexts']['ALPHA']['core_input'] == contexts['ALPHA']
    assert result['financial_contexts']['ALPHA']['forward'] == source['forward_views']['ALPHA']
    result['financial_contexts']['ALPHA']['core_input']['economic_context']['observations'].clear()
    assert snapshot == before[0] and path.read_bytes() == before[1]


@pytest.mark.parametrize('market', ['kr', 'us'])
def test_research_report_row_uses_same_accepted_summary_without_adding_summary_message(monkeypatch, market):
    from app.services import production_message_renderer as renderer
    from app.services.vnext_execution_profile import SOL_HIGH_V1
    from tests.test_c44_renderer_replay import synthetic_renderer_case

    session, ticker, accepted, result, _ = synthetic_renderer_case(market, include_support=True)
    monkeypatch.setattr(renderer, 'stock_plan', lambda *_: accepted)
    before = deepcopy(result)
    regular = renderer.stock_message(session, ticker, result, execution_profile=SOL_HIGH_V1, include_summary=True)
    research = renderer.stock_message(session, ticker, result, execution_profile=SOL_HIGH_V1, include_summary=False)
    assert research['text'] == regular['text'] and research['plan_sha256'] == regular['plan_sha256']
    assert research['report_row'] == regular['summary_row'] == regular['report_row']
    assert 'summary_row' not in research
    assert research['report_detail']['valuation_state'] == result['result']['output'][
        'new_buyer_shadow']['valuation_context']['state']
    assert research['report_detail']['sections']
    assert result == before


def test_integrated_render_writes_bundle_and_propagates_it_without_changing_messages(monkeypatch, tmp_path):
    from app.services import integrated_runtime as runtime
    from app.services.model_timeout_retry import ALL_MODEL_STAGE_TWO_RETRY_V2
    from tests.test_integrated_runtime import envelope

    messages = [_market()]
    validated = dict(prepared_messages=deepcopy(messages), content_sha256=digest(messages), limitation_receipts={})
    outputs = {}
    for stage in research_stages(INTEGRATED)[:-1]:
        _, result = envelope(stage, outputs)
        result = result.model_copy(update={'output': validated if stage == 'VALIDATE' else {}})
        outputs[stage] = result.model_dump(mode='json')
    request, _ = envelope('RENDER', outputs)
    session = SimpleNamespace(market='kr', gen='execution', captured={}, state_digest=lambda: 'unchanged',
        projected={'kr': {'packet': {'market_context': {'session': {
            'latest_completed_regular_session_date': '2026-12-11'}}}}})
    cached = dict(session=session, outputs=deepcopy(outputs), validated_content=digest(validated))
    monkeypatch.setattr(runtime, '_session', lambda *_: cached)
    bridge = SimpleNamespace(execution_profile={'name': 'existing'},
        child=SimpleNamespace(plan=SimpleNamespace(topology=INTEGRATED,
            cohort=SimpleNamespace(run_id='execution')), include_summary=True),
        model=SimpleNamespace(call_budget=SimpleNamespace(
            b2_retry_policy={'policy': ALL_MODEL_STAGE_TWO_RETRY_V2, 'slot_dependencies': {}}, split_core=True)))
    before = deepcopy(request)
    result = asyncio.run(runtime.stage(bridge, request, tmp_path / 'render'))
    output = result.output
    assert result.runtime_contract == INTEGRATED_CONTRACT and output['messages'] == messages
    assert request == before and output['investor_report']['source_messages_sha256'] == digest(messages)
    assert len(output['investor_report']['delivery_items']) == 2
    state = {'messages': deepcopy(messages)}
    retain_terminal_report(state, output)
    verify_terminal_report(tmp_path, state, output, messages)
    assert state['messages'] == messages
    html = tmp_path / 'render' / 'investor-report' / output['investor_report']['files']['html']['path']
    html.write_text(html.read_text() + 'changed')
    with pytest.raises(ValueError, match='investor_report_file_changed'):
        verify_terminal_report(tmp_path, state, output, messages)


def test_old_terminal_needs_no_report_and_new_terminal_reference_cannot_disappear(tmp_path):
    verify_terminal_report(tmp_path, {}, {}, [_market()])
    with pytest.raises(ValueError, match='terminal_reference_changed'):
        verify_terminal_report(tmp_path, {'investor_report': {'version': 'new'}}, {}, [_market()])


def test_preserved_qc_bundle_is_written_with_new_terminal_and_original_messages_unchanged(monkeypatch, tmp_path):
    from app.services import quality_comparison_render
    from tests.test_quality_comparison_render import fake_origin, fake_detail

    origin, record = fake_origin(tmp_path, monkeypatch, limited=True)
    monkeypatch.setattr(quality_comparison_render, '_detail', fake_detail)
    before = deepcopy(record)
    output = tmp_path / 'presentation-only'
    terminal = quality_comparison_render.render_preserved(origin=origin, output_root=output)
    response = json.loads((output / 'render' / 'response.json').read_bytes())
    assert terminal['investor_report'] == response['output']['investor_report']
    assert terminal['messages'] == response['output']['messages']
    assert terminal['model_calls'] == terminal['new_financial_calls'] == 0
    verify_report_bundle(output / 'render' / 'investor-report', terminal['investor_report'], terminal['messages'])
    assert record == before


def test_preopen_report_is_saved_once_with_existing_freeze_and_duplicate_readback(tmp_path):
    from app.services.preopen_delivery import freeze_opening, reconcile_opening, render_preopen_messages

    market = 'kr'; opening_session = date(2026, 12, 14)
    opening = tmp_path / 'openings' / market / opening_session.isoformat()
    messages = render_preopen_messages([dict(_market(), text='장전 원문')])
    regular = [_market()]
    now = datetime(2026, 12, 13, 22, 40, tzinfo=timezone.utc)
    base = SimpleNamespace(generation_id='accepted-run', session=date(2026, 12, 11), status='COMPLETE')
    window = SimpleNamespace(opening_session=opening_session, collection_end=now, base_session=base.session)
    sources = {'market': [], 'events': {}, 'coverage': []}
    context = opening_report_context(market, window, base, sources, now, SimpleNamespace(messages=regular))
    assert context['regular_messages'] == regular and context['completed'] == '2026-12-11'
    assert context['opening_session'] == '2026-12-14'
    receipt = write_report_bundle(opening / 'investor-report', messages, report_context=context)
    scope = dict(opening=opening, root=tmp_path, market=market, opening_session=opening_session,
                 recipient_fingerprint=digest('local-no-send'))
    metadata = dict(investor_report=receipt,
        investor_report_directory=(opening / 'investor-report').relative_to(tmp_path).as_posix())
    first = asyncio.run(freeze_opening(**scope, messages=messages, metadata=metadata))
    second = asyncio.run(reconcile_opening(**scope))
    assert first['status'] == second['status'] == 'COMPLETE'
    assert first['normal_messages_sent'] is second['normal_messages_sent'] is False
    assert first['logical_count'] == second['logical_count'] == 1
    assert second['duplicate'] and second['investor_report'] == receipt
    assert json.loads(Path(second['preview_path']).read_text())['messages'] == messages
    verify_report_bundle(opening / 'investor-report', receipt, messages)
