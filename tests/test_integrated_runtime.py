"""Integrated runtime wiring with fictional owners and explicit adapter isolation.

CORE/A and decision semantic validators, exact recorded requests, receipt binding
and phase envelopes execute locally. Source installation, the Source-view adapter
and model dispatch are synthetic; this suite does not claim a Mac FULL run.
"""
from copy import deepcopy
import json
import socket
import sqlite3
from types import SimpleNamespace

import pytest

from app.services.analysis_topology import BUSINESS, DECISION, INTEGRATED, INTEGRATED_CONTRACT, research_stages
from app.services import integrated_runtime as runtime
from app.services.integrated_monitoring_session import IntegratedMonitoringSession
from app.services.integrated_render_receipt import IntegratedDecisionRenderReceipt, verify_render_receipt
from app.services.unified_snapshot_contract import digest
from tests.test_integrated_business_core import runtime_fixture
from tests.test_integrated_investment_decision import decision_fixture
from app.services import integrated_investment_decision as decision
from app.services.unified_runtime_v2 import StageResultV2, validate_stage_v2


@pytest.fixture(autouse=True)
def no_external_work(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('integrated runtime tests forbid network and operating databases')
    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.setattr(sqlite3, 'connect', denied)


def test_integrated_session_partitions_one_bad_business_classification(monkeypatch, tmp_path):
    from app.services.analysis_topology import BUSINESS
    session, request, output = runtime_fixture(monkeypatch, tmp_path)
    output['classifications']['BETA']['archetype_supporting_claim_slots'] = [7]
    before = deepcopy(output)
    session.verify_model_build(BUSINESS, request)
    report = session.accept(BUSINESS, request, output, isolate_output=True)
    assert report['accepted_subjects'] == ['ALPHA', 'GAMMA']
    assert report['rejected']['BETA']['classification'] == 'SEMANTIC_REJECT'
    assert set(session.cores) == set(session.arows) == {'ALPHA', 'GAMMA'}
    assert output == before
    assert list(session.captured) == ['MARKET', BUSINESS]


@pytest.mark.parametrize('subjects', [('LIMIT',), ('LIMIT', 'NORMAL'), ('NORMAL', 'LIMIT')])
def test_integrated_session_limits_do_not_enter_nonempty_classification_owner(monkeypatch, tmp_path, subjects):
    from app.services.analysis_topology import BUSINESS
    session, request, output = runtime_fixture(monkeypatch, tmp_path, subjects=subjects, limited=('LIMIT',))
    report = session.accept(BUSINESS, request, output, isolate_output=True)
    assert report['accepted_subjects'] == list(subjects) and not report['rejected']
    assert session.limits['core'] == session.limits['pass-a'] == output['limits']
    assert set(session.cores) == set(session.arows) == set(subjects) - {'LIMIT'}
    assert session.limitation_decision('LIMIT') == output['limits']['LIMIT']


def accepted_decision_fixture(monkeypatch):
    """Real B/B2 owners; source-view adapter and transport ledger are synthetic."""
    session, ticker = decision_fixture(monkeypatch)
    prepared_source_view = decision.prepare_decision_context

    def source_context(session, ticker):
        result = prepared_source_view(session, ticker)
        result['context']['source_evidence_binding'] = {'source_generation_id': session.source_gen}
        result['context']['current_price'] = dict(value=100, currency='USD', basis='regular_close',
            as_of='2026-10-01', ref_id='price:current')
        return result

    monkeypatch.setattr(decision, 'prepare_decision_context', source_context)
    request = decision.build(session, ticker)
    raw = decision._schema_sample(request['schema'])
    derived = decision.accept(session, ticker, raw, request)
    session.gen = 'offline-integrated-execution'
    assert isinstance(session.arows[ticker], dict)
    session.brows = {ticker: derived['b_row']}
    session.integrated_decisions = {ticker: derived}
    session.integrated_decision_requests = {ticker: request}
    session.integrated_raw = {ticker: raw}
    slot = SimpleNamespace(stage=DECISION, subjects=(ticker,), slot_id='integrated-decision-1')
    payload_sha, raw_sha = digest(request), digest(raw)
    budget = SimpleNamespace(plan=SimpleNamespace(slots=(slot,)),
        bound={slot.slot_id: {'payload_sha256': payload_sha}}, accepted={slot.slot_id: raw_sha})
    model_rows = [dict(subjects=[ticker], output=raw, payload_sha256=payload_sha, raw_sha256=raw_sha)]
    return session, ticker, request, budget, model_rows


def test_render_readback_binds_actual_decision_and_never_creates_b2_authority(monkeypatch, tmp_path):
    session, ticker, request, budget, model_rows = accepted_decision_fixture(monkeypatch)
    before = deepcopy(session.integrated_decisions[ticker])
    rows = runtime._bind_render_rows(session, budget, model_rows, tmp_path)
    row = rows[ticker]
    receipt = IntegratedDecisionRenderReceipt.model_validate(row['render_receipt'])
    verify_render_receipt(receipt, row['result'], before['b2_request'])
    assert receipt.model_stage == DECISION
    assert receipt.model_dispatch_authority is False
    assert receipt.separate_b2_model_call is False
    assert receipt.integrated_raw_sha256 == model_rows[0]['raw_sha256']
    assert 'authorization' not in row and 'authorization_sha256' not in row['result']
    assert row['result']['execution_origin'] == INTEGRATED
    assert session.integrated_decisions[ticker] == before
    # Cold readback revalidates exactly the new execution, never a legacy B2 slot.
    cold_receipt = IntegratedDecisionRenderReceipt.model_validate_json(
        (tmp_path/ticker/'render-receipt.json').read_bytes())
    cold_result = json.loads((tmp_path/ticker/'accepted.json').read_bytes())
    cold_request = json.loads((tmp_path/ticker/'derived-request.json').read_bytes())
    verify_render_receipt(cold_receipt, cold_result, cold_request)
    assert json.loads((tmp_path/ticker/'integrated-build.json').read_bytes()) == request
    assert json.loads((tmp_path/ticker/'derived-decision.json').read_bytes()) == before


@pytest.mark.parametrize('field', ['accepted_raw', 'payload', 'output'])
def test_render_binding_rejects_unaccepted_transport_bytes(monkeypatch, tmp_path, field):
    session, ticker, _, budget, rows = accepted_decision_fixture(monkeypatch)
    slot = budget.plan.slots[0]
    if field == 'accepted_raw':
        budget.accepted[slot.slot_id] = digest('another response')
    elif field == 'payload':
        rows[0]['payload_sha256'] = digest('another input')
    else:
        rows[0]['output'] = deepcopy(rows[0]['output'])
        rows[0]['output']['decision']['overall']['overall_reason'] += ' 다른 응답.'
    with pytest.raises(ValueError, match='model_acceptance_not_bound'):
        runtime._bind_render_rows(session, budget, rows, tmp_path)
    assert not (tmp_path/ticker/'accepted.json').exists()


def test_render_receipt_cannot_be_relabelled_as_legacy_authority(monkeypatch, tmp_path):
    session, ticker, _, budget, rows = accepted_decision_fixture(monkeypatch)
    row = runtime._bind_render_rows(session, budget, rows, tmp_path)[ticker]
    with pytest.raises(ValueError):
        IntegratedDecisionRenderReceipt.model_validate(dict(row['render_receipt'], model_stage='B2'))
    with pytest.raises(ValueError):
        IntegratedDecisionRenderReceipt.model_validate(dict(row['render_receipt'], model_dispatch_authority=True))
    changed = deepcopy(row['result'])
    changed['integrated_execution']['raw_sha256'] = digest('stale B2 response')
    with pytest.raises(ValueError, match='integrated_render_binding_changed'):
        verify_render_receipt(IntegratedDecisionRenderReceipt.model_validate(row['render_receipt']),
            changed, session.integrated_decisions[ticker]['b2_request'])


def test_same_null_batch_decisions_are_isolated_by_ticker(monkeypatch, tmp_path):
    # First malformed subject must not settle the common batch=None key and
    # prevent the following subject's actual B/B2 semantic acceptance.
    semantic, ticker = decision_fixture(monkeypatch)
    prepared = decision.build(semantic, ticker)
    raw = decision._schema_sample(prepared['schema'])
    session, _, _ = runtime_fixture(monkeypatch, tmp_path, subjects=(ticker,))
    session.__dict__.update(semantic.__dict__)
    session.integrated_decision_requests = {ticker: prepared}
    requests = [session._capture_integrated(DECISION,
        dict(market=session.market, batch=None, subjects=[subject]),
        prepared['context'], prepared['schema'], prepared['prompt'])
        for subject in ('MALFORMED', ticker)]
    session.captured[DECISION] = deepcopy(requests)
    first = session.accept(DECISION, requests[0], {}, isolate_output=True)
    assert first['accepted_subjects'] == [] and set(first['rejected']) == {'MALFORMED'}
    second = session.accept(DECISION, requests[1], raw, isolate_output=True)
    assert second['accepted_subjects'] == [ticker] and not second['rejected']
    assert {(DECISION, 'MALFORMED'), (DECISION, ticker)} <= session._accepted_batches
    assert (DECISION, None) not in session._accepted_batches
    assert set(session.integrated_decisions) == {ticker}
    assert requests[0]['directory'] != requests[1]['directory']
    with pytest.raises(ValueError, match='scope_or_duplicate'):
        session.accept(DECISION, requests[1], raw, isolate_output=True)


def envelope(stage, outputs):
    snapshot = dict(collection={'production_envelope': {'generation_id': 'execution'}},
        child_binding={'analysis_topology': INTEGRATED})
    request = dict(contract=INTEGRATED_CONTRACT, run_id='offline-run', snapshot=snapshot,
        snapshot_sha256=digest(snapshot), stage=stage, inputs=deepcopy(outputs))
    result = StageResultV2(runtime_contract=INTEGRATED_CONTRACT, run_id=request['run_id'],
        generation_id='execution', snapshot_sha256=request['snapshot_sha256'],
        request_sha256=digest(request), stage=stage, status='PASS', output={})
    return request, result


def test_five_stage_envelopes_require_exact_new_topology_and_all_prior_results():
    outputs = {}
    for stage in research_stages(INTEGRATED):
        request, result = envelope(stage, outputs)
        validate_stage_v2(result, request)
        if stage == DECISION:
            missing = deepcopy(outputs)
            missing.pop(BUSINESS)
            wrong_request, wrong_result = envelope(stage, missing)
            with pytest.raises(ValueError, match='required_stage_omitted_or_reordered'):
                validate_stage_v2(wrong_result, wrong_request)
        outputs[stage] = result.model_dump(mode='json')
    assert tuple(outputs) == ('MARKET', BUSINESS, DECISION, 'VALIDATE', 'RENDER')
    wrong_request, wrong_result = envelope('B2', outputs)
    with pytest.raises(ValueError, match='outside_topology'):
        validate_stage_v2(wrong_result, wrong_request)
    changed = deepcopy(outputs)
    changed[DECISION]['generation_id'] = 'old-run'
    changed.pop('RENDER')
    wrong_request, wrong_result = envelope('RENDER', changed)
    with pytest.raises(ValueError, match='upstream_binding_mismatch'):
        validate_stage_v2(wrong_result, wrong_request)


def test_runtime_cache_requires_new_market_and_unchanged_live_state(tmp_path):
    state, checks = {'version': 1}, []
    session = SimpleNamespace(state_digest=lambda: digest(state),
        _verify_native_source=lambda: checks.append('native'))
    bridge = SimpleNamespace(_validate_stage_source=lambda r: checks.append('source'),
        _new_session=lambda r, d: (session, {'original': 'source'}))
    with pytest.raises(ValueError, match='fresh_market_start'):
        runtime._session(bridge, {'stage': BUSINESS, 'inputs': {}}, tmp_path)
    cached = runtime._session(bridge, {'stage': 'MARKET', 'inputs': {}}, tmp_path)
    cached['outputs']['MARKET'] = {'accepted': 'market'}
    request = {'stage': BUSINESS, 'inputs': deepcopy(cached['outputs'])}
    assert runtime._session(bridge, request, tmp_path) is cached
    state['version'] = 2
    with pytest.raises(ValueError, match='upstream_or_live_session_changed'):
        runtime._session(bridge, request, tmp_path)
    state['version'] = 1
    request['inputs']['MARKET']['accepted'] = 'replaced'
    with pytest.raises(ValueError, match='upstream_or_live_session_changed'):
        runtime._session(bridge, request, tmp_path)
    assert checks.count('native') == 2


def fictional_render_source(session, ticker):
    """Owned fictional numeric/evidence records, not a real Source admission.

    The renderer receives hashes, exact claim parents and a real current-value
    model. No renderer or semantic validator is monkeypatched by this helper.
    """
    from app.services.cross_market_decision_engine_service import DecisionEvidencePacket
    from app.services.current_fresh_valuation import CurrentMultiple, CurrentValuationView
    from app.services.numeric_semantic_registry import build_numeric_registry
    from app.services import canonical_monitoring_domain as domain

    day = '2026-10-01'
    core = session.cores[ticker]
    evidence = [dict(row, label='Fictional reported business', source_ref='fixture')
                for row in session.subjects[ticker]['decision_evidence']]
    packet = DecisionEvidencePacket.model_validate(dict(packet_id='fictional-render-packet',
        ticker=ticker, company_name='Fictional Company', market='us', assessment_date=day,
        horizon='12-36 months', evidence=evidence, prohibited_claims=[],
        evidence_sha256=digest(evidence)))
    quote = dict(contract='current-price-context-v1', current_price=100, currency='USD',
                 as_of_date=day, price_basis='regular_close')
    value = CurrentValuationView(ticker=ticker, security_id='security-A', run_id=session.source_gen,
        currency='USD', price=100, price_session=day, price_basis='regular_close',
        price_context_sha256=digest(quote), security_sha256=digest('fixture-security'),
        financial_projection_sha256=digest('fixture-financial'),
        owner_output_sha256=digest('fixture-current-owner'),
        metrics=tuple(CurrentMultiple(metric=metric, status='UNAVAILABLE', numerator=100,
            source_method='fictional-numeric-owner', input_hashes=(digest(metric),),
            denial_reason='UNAVAILABLE') for metric in ('PER', 'PBR', 'fPER')))
    fact = dict(fact_id='price:current', fact_type='price', ticker=ticker, as_of_date=day,
                fields={'current_price': 100, 'currency': 'USD'})
    stock = dict(ticker=ticker, current_price_context=quote, chart_context={},
        fact_catalog=[fact], numeric_registry=build_numeric_registry([fact]))
    source_packet = dict(stocks=[stock], source_time_domains={'run_id': session.source_gen})
    source = dict(contract='fresh-financial-stock-owner-v1', status='PASS', ticker=ticker,
        fresh_run_id=session.source_gen, packet=source_packet, packet_sha256=digest(source_packet),
        evidence_packet=packet.model_dump(mode='json'), valuation_view=value.model_dump(mode='json'),
        source_graph={fact['fact_id']: {'fact_sha256': digest(fact)}})
    session.fresh_stocks = {ticker: source}
    session.source = {}
    session.POLICY = domain.c.policy
    session.DETAILED_PRESENTATION = True
    session.TYPED_PRESENTATION = False
    derived = session.integrated_decisions[ticker]
    session.bctx = {ticker: derived['b_context']}
    session.caps = {ticker: derived['capability']}
    session.ranges = {ticker: derived['ranges']}
    session.entries = {ticker: derived['entries']}
    assert core['binding_sha256'] == digest({'atomic': core['atomic_claims'], 'effects': core['effects']})
    return packet


@pytest.mark.parametrize('include_summary', [False, True])
def test_actual_detailed_renderer_and_serialized_receipt_union(monkeypatch, tmp_path, include_summary):
    from app.services.production_message_renderer import prepare_stock_message, finish_stock_message
    from app.services.detailed_stock_message_v2 import (
        DetailedStockMessagePlanV2, build_detailed_plan_v2, render_detailed_v2,
    )
    from app.services.production_b2_execution import parse_authorization

    session, ticker, _, budget, model_rows = accepted_decision_fixture(monkeypatch)
    packet = fictional_render_source(session, ticker)
    row = runtime._bind_render_rows(session, budget, model_rows, tmp_path)[ticker]
    receipt = IntegratedDecisionRenderReceipt.model_validate(row['render_receipt'])
    request = session.integrated_decisions[ticker]['b2_request']
    prepared = prepare_stock_message(session, ticker)
    message = finish_stock_message(prepared, request, receipt, row['result'], include_summary=include_summary)
    assert message['status'] == 'PASS' and message['NO_SEND'] is True
    assert message['message_id'] == ticker and '보유자:' in message['text']
    assert message['content_sha256'] == digest(message['text'])
    assert ('summary_row' in message) is include_summary
    plan = build_detailed_plan_v2(packet=packet, base=prepared.base, b2_request=request,
        b2_result=row['result'], authorization=receipt, entry_context=prepared.entry_context)
    cold = DetailedStockMessagePlanV2.model_validate_json(plan.model_dump_json())
    assert type(cold.authorization) is IntegratedDecisionRenderReceipt
    assert render_detailed_v2(packet, cold, entry_context=prepared.entry_context)['text'] == message['text']
    with pytest.raises(ValueError):
        parse_authorization(row['render_receipt'])
