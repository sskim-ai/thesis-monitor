"""New investor wording uses preserved decisions and keeps archived display bytes.

Retained fixtures are display-only excerpts, not admitted Source or new model
acceptances. The separate full-render test uses the existing fictional owners.
"""
from copy import deepcopy
import json
from pathlib import Path
import socket
from types import SimpleNamespace

import pytest

from app.services.detailed_stock_message_v2 import _cited_filing_rows, _judgment_text
from app.services.integrated_valuation_policy import current_denominator_lines
from app.services.investor_display import (
    AXIS_LABELS, DISPLAY_REVISION, REFINED_DISPLAY_REVISION, FINAL_DISPLAY_REVISION, NEW_BUYER_LABELS, VALUATION_LABELS,
    comparison_limit_text, reason_label,
)
from app.services.unified_snapshot_contract import digest


RETAINED = json.loads((Path(__file__).parent / 'fixtures' / 'kr_1600_investor_display.json').read_text())['rows']


@pytest.fixture(autouse=True)
def no_external(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('investor display checks are offline')
    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.setattr(socket, 'getaddrinfo', denied)


@pytest.mark.parametrize('saved', RETAINED, ids=lambda row: row['ticker'])
def test_retained_axes_keep_decisions_and_old_judgment_bytes(saved):
    before = deepcopy(saved)
    args = dict(step2=True, price=SimpleNamespace(**saved['price']), presentation_v2=True)
    legacy = _judgment_text(saved['decision'], saved['axes'], [saved['entry_line']], **args)
    assert legacy == saved['expected_legacy_judgment']
    current_action = saved['entry_line'].replace('최종 신규매수 행동:', AXIS_LABELS['action'] + ':', 1)
    current = _judgment_text(saved['decision'], saved['axes'], [current_action],
                             investor_clarity=True, **args)
    assert current.startswith(current_action + '\n')
    assert AXIS_LABELS['overall'] + ': ' + saved['decision']['overall_direction'] in current
    assert AXIS_LABELS['valuation'] + ': ' + VALUATION_LABELS[saved['axes']['valuation_judgment']] in current
    assert AXIS_LABELS['new_buyer'] + ': ' + NEW_BUYER_LABELS[saved['axes']['fundamental_attractiveness']] in current
    assert AXIS_LABELS['holder'] + ': ' in current
    assert saved['decision']['holder_reason'] in current
    assert '경제적 매력:' not in current and 'AI 분석 판단(Overall):' not in current
    assert current.split('판단 균형:', 1)[1] == legacy.split('판단 균형:', 1)[1]
    assert saved == before


def test_distinct_actual_axes_include_supportive_attractive_wait_and_neutral_avoid():
    combinations = {(r['axes']['valuation_judgment'], r['axes']['fundamental_attractiveness']) for r in RETAINED}
    assert {('SUPPORTIVE', 'ATTRACTIVE'), ('NEUTRAL', 'AVOID'), ('BURDENSOME', 'WAIT')} <= combinations
    for row in RETAINED:
        if row['axes']['fundamental_attractiveness'] == 'ATTRACTIVE':
            assert '대기' in row['entry_line']


@pytest.mark.parametrize('saved', RETAINED, ids=lambda row: row['ticker'])
def test_retained_reasons_translate_only_new_display_and_preserve_diagnostics(saved):
    projection = saved['diagnostic_projection']
    before = deepcopy(projection)
    legacy = current_denominator_lines(projection)
    assert legacy == saved['expected_current_diagnostics']
    current = current_denominator_lines(projection, investor_clarity=True)
    for line in legacy:
        assert line.split(' · ', 1)[0] in '\n'.join(current)
    for state in projection['current_denominator_diagnostics'].values():
        for code in state.get('current_reasons') or ():
            assert reason_label(code) in '\n'.join(current)
        if state.get('quote_comparable') is False:
            assert '현재 가격·주식 기준 비교 제한' in '\n'.join(current)
    assert projection == before


def test_unknown_reason_is_visible_without_guessed_economic_meaning():
    code = 'UNRECOGNIZED_FILING_BASIS'
    assert reason_label(code) == '세부 기준 확인 필요 (진단 코드: UNRECOGNIZED_FILING_BASIS)'
    assert reason_label(code, fallback='기간 비교 미확정') == '기간 비교 미확정'
    projection = {'current_denominator_diagnostics': {'PER': {
        'status': 'BASIS_UNRESOLVED', 'current_reasons': [code], 'quote_comparable': False}}}
    text = '\n'.join(current_denominator_lines(projection, investor_clarity=True))
    assert '현재 공시 EPS · 기준 미확정' in text and code in text
    assert '현재 가격·주식 기준 비교 제한' in text and '자료 없음' not in text


@pytest.mark.parametrize('saved', RETAINED, ids=lambda row: row['ticker'])
def test_retained_business_audit_removed_without_touching_evidence_or_material_rows(saved):
    before = deepcopy(saved)
    old_rows = _cited_filing_rows(saved['context'], saved['output'], saved['source'])
    new_rows = _cited_filing_rows(saved['context'], saved['output'], saved['source'], investor_clarity=True)
    audit = [row for row in old_rows if row.row_id.startswith('business:comparative-coverage-')]
    assert len(audit) == 1
    assert all(line in audit[0].text for line in saved['expected_audit_lines'])
    assert new_rows == [row for row in old_rows if row not in audit]
    text = '\n'.join(row.text for row in new_rows)
    assert '공시 비교표 점검 범위' not in text and '이 수치는 자료 선택 과정' not in text
    prior_text = '\n'.join(row.text for row in old_rows)
    for restriction in ('부분 조정표 또는 합계 미대조', '세금·이자 등 현금 지급 이후',
                         '연결 영업이익·순이익으로 간주하거나 기여율을 산출하지 않습니다.',
                         '연결 조정과 합계는 중복 합산하지 않습니다.'):
        if restriction in prior_text:
            assert restriction in text
    assert saved == before


def test_material_comparison_limits_survive_audit_compaction():
    from app.services.dart_batch2_context import display_comparison_coverage

    coverage = next(row['observation']['comparison_coverage']
        for row in RETAINED[0]['context']['economic_context']['observations']
        if 'comparison_coverage' in row['observation'])
    limited = deepcopy(coverage)
    # A fictional boundary case, never a rewrite of the retained coverage.
    limited['selected_group_count'] -= 1
    limited['excluded_group_count'] += 1
    limited['exclusion_reasons'] = {'TOTAL_MODEL_BYTE_LIMIT': 1}
    limited['candidate_period_group_count'] += 1
    limited['unpaired_period_group_count'] += 1
    limited['period_candidate_exclusion_reasons'] = {'PRIOR_YEAR_PERIOD_UNMATCHED': 1}
    limited['comparison_proof_status'] = 'UNAVAILABLE'
    before = deepcopy(limited)
    compact = comparison_limit_text(limited)
    assert '일부 비교 적격 자료는 입력 크기 한도' in compact
    assert '누락 내용을 추정하거나 0으로 가정하지 않습니다.' in compact
    assert '일부 자료는 대응 기간·계정·부문의 비교 기준을 확정하지 못해' in compact
    assert '연결 재무제표에서 이 비교표에 필요한 기간·계정 대조 근거' in compact
    assert '공시 비교표 점검 범위' in display_comparison_coverage(limited)
    assert limited == before


@pytest.mark.parametrize('revision', [None, DISPLAY_REVISION, REFINED_DISPLAY_REVISION, FINAL_DISPLAY_REVISION])
def test_real_plan_serialization_keeps_legacy_shape_and_new_revision_binding(monkeypatch, tmp_path, revision):
    from tests.test_integrated_runtime import accepted_decision_fixture, fictional_render_source
    from app.services import integrated_runtime
    from app.services.production_message_renderer import prepare_stock_message, finish_stock_message
    from app.services.integrated_render_receipt import IntegratedDecisionRenderReceipt
    from app.services.detailed_stock_message_v2 import (
        DetailedStockMessagePlanV2, build_detailed_plan_v2, render_detailed_v2,
    )

    session, ticker, _, budget, model_rows = accepted_decision_fixture(monkeypatch)
    packet = fictional_render_source(session, ticker)
    row = integrated_runtime._bind_render_rows(session, budget, model_rows, tmp_path)[ticker]
    receipt = IntegratedDecisionRenderReceipt.model_validate(row['render_receipt'])
    request = session.integrated_decisions[ticker]['b2_request']
    prepared = prepare_stock_message(session, ticker)
    inputs_before = digest((request, row['result'], receipt.model_dump(mode='json')))
    plan = build_detailed_plan_v2(packet=packet, base=prepared.base, b2_request=request,
        b2_result=row['result'], authorization=receipt, entry_context=prepared.entry_context,
        display_revision=revision)
    encoded = plan.model_dump_json()
    if revision is None:
        assert 'display_revision' not in plan.model_dump()
        assert 'display_revision' not in json.loads(encoded)
    else:
        assert json.loads(encoded)['display_revision'] == revision
    cold = DetailedStockMessagePlanV2.model_validate_json(encoded)
    message = finish_stock_message(prepared, request, receipt, row['result'], include_summary=False,
                                   display_revision=revision)
    assert render_detailed_v2(packet, cold, entry_context=prepared.entry_context)['text'] == message['text']
    assert message['plan_sha256'] == plan.acceptance_sha256
    assert message['content_sha256'] == digest(message['text'])
    assert ('display_revision' in message) is (revision is not None)
    assert digest((request, row['result'], receipt.model_dump(mode='json'))) == inputs_before

    if revision is not None:
        changed = plan.model_copy(update={'display_revision': None})
        with pytest.raises(ValueError, match='plan_changed'):
            render_detailed_v2(packet, changed, entry_context=prepared.entry_context)
