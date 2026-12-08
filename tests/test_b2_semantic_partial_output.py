"""Synthetic regular ledger, Summary and opening consumers after a B2 rejection."""

from copy import deepcopy
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from app.services import model_timeout_retry as retry, production_runtime_bridge as bridge
from app.services.model_execution_plan import FrozenCohort
from app.services.monitoring_summary import summary_message
from app.services.preopen_base import read_preopen_base
from app.services.preopen_briefing import effective_view, preopen_window, render_briefing
from app.services.research_no_send_run import PARTIAL, RESEARCH_STAGES, MarketResearchChild
from app.services.unified_run_artifacts import durable_json
from app.services.unified_snapshot_contract import digest
from app.services.vnext_execution_profile import SOL_HIGH_V1
from tests.test_c22bf_timeout import attempt, proof
from tests.test_c41_combined_retry import payload_for
from tests.test_c59_all_stage_retry import admitted
from tests.test_preopen_base import _terminal
from tests.test_step2_quality_summary import _detail


def _reject_evidence(call, request_sha):
    return dict(attempts=call['ordinal'], request_sha256=request_sha,
        authorization_sha256=digest('fixture authorization'), response_sha256=digest('fixture raw response'),
        failure_receipt_sha256=digest('fixture failure receipt'),
        semantic_errors=['V2_CLOSED_SHAPE_OR_BRANCH_PREDICATE', '$:no_anyOf_match'],
        **{key:call[key] for key in ('attempt_id', 'prompt_sha256', 'schema_sha256')})


@pytest.mark.parametrize('reject_index,rejects_after_timeout', (
    (0, False), (2, False), (4, False), (2, True),
), ids=('first','middle','last','rejection_on_timeout_retry'))
def test_final_render_and_campaign_keep_exact_mixed_omission_reasons(
        tmp_path, monkeypatch, reject_index, rejects_after_timeout):
    subjects = ('AAA','BBB','CCC','DDD','EEE')
    plan, budget, _ = admitted(tmp_path, 'us', subjects, batch_local=True)
    b2_slots = [slot for slot in plan.slots if slot.stage == 'B2']
    rejected = b2_slots[reject_index]
    timeout = next(slot for slot in b2_slots if slot != rejected)
    scopes = {}

    def reject(slot, call, scope):
        evidence = _reject_evidence(call, scope['payload_sha256'])
        for field in ('prompt_sha256', 'request_sha256'):
            with pytest.raises(ValueError, match='semantic_rejection_proof'):
                budget.run_ledger.model_b2_semantic_rejected(budget.run_intents[slot.slot_id],
                    {**evidence, field:digest('wrong frozen ' + field)})
        budget.record_semantic_rejection(slot.slot_id, evidence)
        assert budget.run_ledger.state()['pending'] is None
        assert budget.run_ledger.state()['failed_markets'] == {}
        return evidence

    for i, slot in enumerate(plan.slots, 1):
        request = payload_for(plan, slot)
        scope = scopes[slot.slot_id] = budget.bind_stage(slot.stage, request)
        call = attempt(i)
        budget.consume(None, slot.stage, scope['payload_sha256'], slot_scope=scope, attempt=call)
        if slot == timeout or (slot == rejected and rejects_after_timeout):
            assert budget.confirmed_timeout(slot.slot_id, proof(call))
        elif slot == rejected:
            evidence = reject(slot, call, scope)
        else:
            budget.record_acceptance(slot.slot_id, payload_sha256=scope['payload_sha256'],
                output_sha256=digest(slot.slot_id))
    pending = [slot for slot in b2_slots if slot == timeout or (slot == rejected and rejects_after_timeout)]
    for i, slot in enumerate(pending, len(plan.slots) + 1):
        scope = scopes[slot.slot_id]
        call = attempt(i, ordinal=2)
        budget.consume(None, 'B2', scope['payload_sha256'], slot_scope=scope, attempt=call)
        if slot == timeout:
            assert not budget.confirmed_timeout(slot.slot_id, proof(call))
        else:
            evidence = reject(slot, call, scope)
    assert budget.run_ledger.state()['model_total'] == len(plan.slots) + len(pending)
    assert budget.run_ledger.state()['retry_used'] == len(pending)
    assert set(budget.run_ledger.state()['semantic_rejected']) == {rejected.slot_id}

    omitted = retry.timeout_omissions(plan, budget.exhausted, budget.bound, budget.attempts)
    omitted.update(retry.semantic_omissions(plan, budget.semantic_rejected, budget.bound, budget.attempts))
    rejected_ticker, timeout_ticker = rejected.subjects[0], timeout.subjects[0]
    assert omitted[rejected_ticker] == dict(status=retry.B2_SEMANTIC_REJECTED, slot_id=rejected.slot_id, **evidence)
    assert omitted[timeout_ticker]['status'] == 'B2_UNISSUED_TIMEOUT'
    b2 = dict(rows={ticker: {'accepted': ticker} for ticker in subjects if ticker not in omitted}, unissued=omitted)
    owner = SimpleNamespace(relationship=lambda market: {'market':market}, source=lambda market: {'market':market})
    monkeypatch.setattr(FrozenCohort, 'verify_source_owner', lambda *_: None)
    child = MarketResearchChild(plan=plan, owner=owner, include_summary=True)
    generation = plan.cohort.run_id
    finished = plan.cohort.assessment_date
    session = SimpleNamespace(market='us', gen=generation, limitation_subjects=set(), unissued={},
        projected={'us': {'packet': {'market_context': {'session': {'latest_completed_regular_session_date':finished}}}}})
    collection = SimpleNamespace(production_envelope=SimpleNamespace(subjects=subjects))
    adapter = object.__new__(bridge.ProductionRuntimeBridgeV1)
    adapter.execution_profile = SOL_HIGH_V1
    adapter.child_binding = child.binding()
    adapter._render_market = lambda _: dict(message_id='MARKET_US', text='fixture market', generation_id=generation)
    def stock_render(current, ticker, row, **kwargs):
        assert current is session and row == b2['rows'][ticker] and kwargs['include_summary']
        return dict(_detail(ticker, generation), text='fixture stock ' + ticker)
    monkeypatch.setattr(bridge, 'stock_message', stock_render)
    request = dict(stage='RENDER', snapshot_sha256=digest('fixture source'), inputs={'B2': {'output':b2}})
    result = adapter._final_stage_messages(request, session, collection, budget, tail=True)
    messages = result['messages']
    assert [message['message_id'] for message in messages] == ['MARKET_US','SUMMARY_US',*b2['rows']]
    assert f'{rejected_ticker} — B2 응답 의미 검증 거절·분석 미완료' in messages[1]['text']
    assert f'{timeout_ticker} — B2 타임아웃·분석 미완료' in messages[1]['text']
    assert all(message['NO_SEND'] for message in messages)

    terminal = dict(status=PARTIAL, child_binding=child.binding(), messages=messages,
        unissued=omitted, expected_message_count=len(child.binding()['message_ids']),
        messages_sha256=digest(messages), normal_messages_sent=False,
        stage_receipts=[dict(stage=stage, status='PASS') for stage in RESEARCH_STAGES])
    bad = deepcopy(terminal)
    bad['unissued'][rejected_ticker]['failure_receipt_sha256'] = digest('changed receipt')
    with pytest.raises(ValueError, match='selected_partial_market_terminal_scope'):
        budget.run_ledger.rendered_market(child, bad)
    budget.run_ledger.rendered_market(child, terminal)
    assert budget.run_ledger.state()['state'] == 'RENDERED_NO_SEND'


def test_opening_reuses_peers_and_timeout_supplement_without_replacing_rejected_b2(tmp_path):
    finished = date(2026, 11, 23)
    generation = f'local-us-{finished}-consumer'
    rejected = dict(status=retry.B2_SEMANTIC_REJECTED, failure_receipt_sha256=digest('bound rejection'))
    omitted = {'REJECTED': rejected, 'TIMEOUT': dict(status='B2_UNISSUED_TIMEOUT')}
    detail = dict(_detail('PEER', generation), text='원래 보존 상세')
    cycle, terminal = _terminal(tmp_path, market='us', session=str(finished), details=[detail], omitted=omitted)
    market = terminal['messages'][0]
    market['completed_kr_night_summary'] = [dict(fact_ref='night:fixture', label='코스피200 12월물',
        close=840.05, day_change_pct=None, date='2026-11-23')]
    original_summary = summary_message(market='us', generation=generation, subjects=('PEER','REJECTED','TIMEOUT'),
        messages=[detail], omitted=omitted, completed=str(finished), cutoff=terminal['child_binding']['cutoff'],
        market_message=market)
    terminal['messages'][1] = dict(original_summary, NO_SEND=True)
    pin = digest('original source')
    for message in terminal['messages']:
        message['snapshot_sha256'] = pin
    terminal['messages_sha256'] = digest(terminal['messages'])
    durable_json(cycle/'terminal.json', terminal)
    old_bytes = (cycle/'terminal.json').read_bytes()
    base = read_preopen_base(tmp_path, 'us', finished)
    assert base.is_current and base.status == 'PARTIAL'
    assert base.omitted == omitted and base.rows[1]['omission_sha256'] == digest(rejected)
    now = datetime.fromisoformat('2026-11-24T08:51:00-05:00')
    added = dict(_detail('TIMEOUT',generation), text='보충한 상세', content_sha256=digest('보충한 상세'),
        snapshot_sha256=pin, status='PASS', NO_SEND=True)
    candidates = {ticker:dict(status='RENDERED_COMPLETED', message=added, completed_at=now.isoformat())
                  for ticker in omitted}
    view = effective_view('us', base, candidates)
    assert [m['message_id'] for m in view.messages] == ['MARKET_US','SUMMARY_US','PEER','TIMEOUT']
    assert view.messages[2] is base.messages[2]
    assert view.metadata['effective_unissued'] == ['REJECTED']
    assert '코스피200 12월물' in view.messages[1]['text']
    assert view.rows[1]['status'] == retry.B2_SEMANTIC_REJECTED
    assert 'REJECTED' not in view.supplements
    _, summary, *_ = render_briefing('us', preopen_window('us', now), base,
        dict(market=[], events={}, coverage=[]), now, effective=view)
    # Compact opening summaries group the same immutable omission by reason;
    # test the classification, not the previous presentation's word order.
    rejected_lines = [line for line in summary['text'].splitlines() if 'REJECTED' in line]
    assert any('B2 응답 의미 검증 거절' in line for line in rejected_lines)
    assert not any('시간 초과' in line for line in rejected_lines)
    assert (cycle/'terminal.json').read_bytes() == old_bytes
