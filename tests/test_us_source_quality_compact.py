"""Known price-integrity limitations stay denied and become understandable."""
from copy import deepcopy
import json
from pathlib import Path
import socket

import pytest

from app.services import source_quality_presentation as quality
from app.services.unified_snapshot_contract import digest


RETAINED = json.loads((Path(__file__).parent / 'fixtures/us_20261212_source_quality_display.json').read_text())['rows']
BY_TICKER = {row['ticker']: row for row in RETAINED}


@pytest.fixture(autouse=True)
def no_external(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('source-quality display checks are offline')
    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.setattr(socket, 'getaddrinfo', denied)


@pytest.mark.parametrize('saved', RETAINED, ids=lambda row: row['ticker'])
def test_existing_projection_hash_legacy_text_and_native_values_remain_unchanged(saved):
    before = digest(saved)
    value = quality.verify(saved['context'])
    assert quality.presentation_lines(value) == saved['expected_legacy_lines']
    quality.presentation_lines(value, investor_clarity=True, source_stock=saved['source'])
    assert quality.verify(saved['context']) == value
    assert digest(saved) == before


@pytest.mark.parametrize('ticker,monthly,price_line', [
    ('GOOGL', '31/38개', '별도 정규장 종가도 원본 가격 범위 검증을 통과하지 못해'),
    ('SKHY', '10/38개', '정규장 종가는 별도로 확보했으나 조정 차트와의 연결은 미확정'),
    ('TSM', '31/38개', '정규장 종가는 별도로 확보했으나 조정 차트와의 연결은 미확정'),
])
def test_known_ohlc_failure_has_one_concrete_cause_and_correct_price_scope(ticker, monthly, price_line):
    saved = BY_TICKER[ticker]
    text = '\n'.join(quality.presentation_lines(saved['context']['source_quality_context'],
        investor_clarity=True, source_stock=saved['source']))
    assert '종가가 고가보다 높게 기록돼' in text
    assert '주봉 원본 이력은 있지만 현재 적격 완료봉이 없어' in text
    assert price_line in text
    assert '월봉 적격 지표 ' + monthly in text
    assert '현재 일·주봉을 통한 진입 구간·RR 확정은 보류' in text
    assert '수집 종료 사유' not in text and 'BB_300' not in text and 'MA288' not in text
    assert '세부 원인 미확인' not in text and len(text) < 500
    periods = saved['context']['native_technical_context']['periods']
    assert periods['daily']['status'] == periods['weekly']['status'] == 'UNAVAILABLE'
    assert periods['monthly']['status'] == 'AVAILABLE'


def test_a_valid_adjusted_chart_is_not_denied_by_separate_raw_price_injection_flag():
    saved = BY_TICKER['MU']
    stock = saved['source']['packet']['stocks'][0]
    assert stock['current_price_state']['field_eligibility']['technical_injection'] is False
    assert stock['technical_chart_state']['integrity']['valid'] is True
    assert quality.presentation_lines(saved['context']['source_quality_context'],
        investor_clarity=True, source_stock=saved['source']) == []


def test_proven_short_history_is_explained_without_new_indicator_calculation():
    saved = BY_TICKER['SKHY']
    text = '\n'.join(quality.presentation_lines(saved['context']['source_quality_context'],
        investor_clarity=True, source_stock=saved['source']))
    assert '필요한 선행 이력 부족 28개' in text
    assert '상장 이후 이력을 모두 확보' not in text
    assert '주봉: 필요한 선행 이력 부족' not in text


def test_old_source_without_typed_cause_gets_no_invented_ohlc_explanation():
    saved = BY_TICKER['GOOGL']
    text = '\n'.join(quality.presentation_lines(saved['context']['source_quality_context'], investor_clarity=True))
    assert '종가가 고가보다' not in text and '정규장 종가도' not in text
    assert '적격 일봉의 기준일이 현재 대상 세션과 다름' in text
    assert '원본 이력은 있으나 현재 적격 완료봉이 없음' in text


def test_a_different_subjects_typed_cause_cannot_replace_unknown_context():
    saved = deepcopy(BY_TICKER['GOOGL'])
    saved['source']['ticker'] = 'OTHER'
    text = '\n'.join(quality.presentation_lines(saved['context']['source_quality_context'],
        investor_clarity=True, source_stock=saved['source']))
    assert '종가가 고가보다' not in text and '정규장 종가도' not in text


@pytest.mark.parametrize('reason,expected', [
    ('NATIVE_INDICATOR_ARTIFACT_UNAVAILABLE', '원본 지표 자료 미확보'),
    ('FINALITY_OR_PERIOD_LABEL_UNPROVEN', '봉 완료 또는 기간 기준 미확정'),
    ('UNKNOWN_OLD_REASON', '세부 원인 미제공'),
])
def test_absent_artifact_unproven_period_and_unknown_cause_are_distinct(reason, expected):
    # Fictional boundary based on an isolated copy of the retained projection.
    value = deepcopy(BY_TICKER['GOOGL']['context']['source_quality_context'])
    value['technical']['periods'] = [value['technical']['periods'][0]]
    value['technical']['periods'][0]['reasons'] = [reason]
    text = '\n'.join(quality.presentation_lines(value, investor_clarity=True))
    assert expected in text
    assert '종가가 고가보다' not in text and '수집 종료 사유' not in text


def test_existing_separate_structure_and_recorded_collection_boundary_remain_visible():
    value = deepcopy(BY_TICKER['GOOGL']['context']['source_quality_context'])
    value['technical']['price_structure_available'] = True
    for row in value['technical']['periods'][:2]:
        row['reasons'].append('PAGE_BUDGET_REACHED')
    text = '\n'.join(quality.presentation_lines(value, investor_clarity=True))
    assert '별도 수락된 가격 구조는 그 근거 범위에서 유지' in text
    assert text.count('조회 페이지 상한 도달') == 1
    assert '진입 구간·RR 확정은 보류' not in text


@pytest.mark.parametrize('chart_state', ['TARGET_ROW_INTEGRITY_PASS_AUTHORITY_SEPARATE',
                                        'DENIED_TARGET_ROW_INTEGRITY'])
def test_detail_cold_readback_and_summary_share_opt_in_without_mutating_old_rows(monkeypatch, tmp_path, chart_state):
    from tests.test_integrated_runtime import accepted_decision_fixture, fictional_render_source
    from app.services import integrated_runtime
    from app.services.production_message_renderer import prepare_stock_message, finish_stock_message
    from app.services.integrated_render_receipt import IntegratedDecisionRenderReceipt
    from app.services.detailed_stock_message_v2 import (
        DetailedStockMessagePlanV2, build_detailed_plan_v2, render_detailed_v2,
    )
    from app.services.investor_display import DISPLAY_REVISION

    session, ticker, _, budget, model_rows = accepted_decision_fixture(monkeypatch)
    packet = fictional_render_source(session, ticker)
    # Add only a fictional descriptive owner before the fixture's first bind.
    # No preserved Source or accepted live result is edited by this check.
    source = session.fresh_stocks[ticker]
    chart = dict(contract='chart-target-availability-v1', state=chart_state,
                 target_session='2026-10-01', reason='FICTIONAL_RECORDED_STATE',
                 receipt_sha256=digest(chart_state))
    source['packet']['stocks'][0]['technical_chart_state'] = chart
    source['packet_sha256'] = digest(source['packet'])
    row = integrated_runtime._bind_render_rows(session, budget, model_rows, tmp_path)[ticker]
    receipt = IntegratedDecisionRenderReceipt.model_validate(row['render_receipt'])
    request = session.integrated_decisions[ticker]['b2_request']
    prepared = prepare_stock_message(session, ticker)
    inputs_before = digest((source, request, row['result'], receipt.model_dump(mode='json')))
    old = finish_stock_message(prepared, request, receipt, row['result'], include_summary=True)
    assert 'display_revision' not in old and 'chart_reference' not in old['summary_row']
    old_hash = digest(old['summary_row'])
    for revision in (None, DISPLAY_REVISION):
        plan = build_detailed_plan_v2(packet=packet, base=prepared.base, b2_request=request,
            b2_result=row['result'], authorization=receipt, entry_context=prepared.entry_context,
            display_revision=revision)
        cold = DetailedStockMessagePlanV2.model_validate_json(plan.model_dump_json())
        message = finish_stock_message(prepared, request, receipt, row['result'], include_summary=True,
            display_revision=revision)
        assert message['status'] == 'PASS' and message['NO_SEND'] is True
        assert render_detailed_v2(packet, cold, entry_context=prepared.entry_context)['text'] == message['text']
        assert message['summary_row']['plan_sha256'] == message['plan_sha256'] == cold.acceptance_sha256
        if revision is None:
            assert digest(message['summary_row']) == old_hash and message == old
        else:
            assert message['summary_row']['chart_reference'] == chart
            for key in ('economic', 'technical', 'entry_quality', 'rr', 'rr2', 'support', 'action', 'holder'):
                assert message['summary_row'][key] == old['summary_row'][key]
    assert digest((source, request, row['result'], receipt.model_dump(mode='json'))) == inputs_before
