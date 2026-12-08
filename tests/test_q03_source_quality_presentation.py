"""Source coverage and execution completion stay independent, without live I/O."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from app.services import source_quality_presentation as quality
from app.services import new_buyer_request_owner as owner
from app.services import new_buyer_v2_contract as contract
from app.services.monitoring_summary import summary_message, verify_summary_message
from app.services.regular_summary_presentation import REGULAR_ACTION_SUMMARY_V2, project_regular_summary
from app.services.unified_snapshot_contract import digest
from tests.test_newbuyer_b2_v2 import inputs
from tests.test_step2_quality_summary import _detail


def retained_context():
    return json.loads((Path(__file__).parent / 'fixtures/q03_cpng_native_context.json').read_text())


def test_actual_cpng_native_limits_keep_monthly_and_price_structure():
    context = retained_context()
    before = deepcopy(context)
    projection = quality.project(context)
    denied = quality.limitation_periods(projection)
    assert [r['timeframe'] for r in denied] == ['daily', 'weekly']
    assert all(r['status'] == 'INVALID' and r['withheld_indicator_count'] == 38
               and r['usable_indicator_count'] == 0 for r in denied)
    text = '\n'.join(quality.presentation_lines(projection))
    assert '일봉·주봉' in text and '원본 가격 자료의 오류' in text
    assert '월봉의 제공된 적격 지표' in text and '별도 수락된 가격 구조' in text
    assert context == before


def test_short_history_nulls_do_not_invalidate_qualified_available_timeframe():
    context = retained_context()
    context['native_technical_context']['periods'] = {
        'monthly': context['native_technical_context']['periods']['monthly']}
    value = quality.project(context)
    assert value['technical']['periods'][0]['withheld_indicator_count'] > 0
    assert quality.limitation_periods(value) == []
    assert quality.presentation_lines(value) == []


def test_new_request_binds_quality_and_old_request_stays_unmarked():
    data = inputs(legacy=False)
    old = owner.build_request(**data)
    assert 'source_quality_context' not in owner.semantic_input(old)
    assert owner.provider_payload(old, expected_request_sha256=old['request_sha256']) == old['provider_request']
    current = owner.build_request(**data, step2_quality=True, compact_wire=True)
    semantic = owner.semantic_input(current)
    assert quality.verify(semantic) == semantic['source_quality_context']
    assert quality.PROMPT in owner.provider_payload(current,
        expected_request_sha256=current['request_sha256'])['prompt']
    semantic['source_quality_context']['ticker'] = 'CHANGED'
    with pytest.raises(ValueError, match='source_quality_context_changed'):
        owner.provider_payload(current, expected_request_sha256=current['request_sha256'])


def test_projection_is_bound_to_native_state_and_price_structure():
    context = retained_context()
    quality.attach(context)
    context['native_technical_context']['periods']['daily']['status'] = 'AVAILABLE'
    with pytest.raises(ValueError, match='source_quality_context_changed'):
        quality.verify(context)
    assert quality.verify({}) is None


def test_summary_separates_completed_analysis_from_data_limits_and_keeps_legacy_text():
    subjects = ['CPNG', 'NORMAL']
    generation = 'q03-test'
    details = [_detail(ticker, generation) for ticker in subjects]
    roster = dict(market='us', generation=generation, rows=[dict(ticker=t) for t in subjects])
    roster['sha256'] = digest(roster)
    context = project_regular_summary(market='us', generation=generation, subjects=subjects, roster=roster,
        market_decision=dict(market='US', regime='MIXED'), cores={}, decisions={},
        b2_rows={ticker: {} for ticker in subjects}, presentation_version=REGULAR_ACTION_SUMMARY_V2)
    market = dict(message_id='MARKET_US', generation_id=generation, plan_sha256='market')
    args = dict(market='us', generation=generation, subjects=subjects, omitted={},
        completed='2026-12-04', cutoff='2026-12-05T12:05:00+00:00', market_message=market,
        presentation_version=REGULAR_ACTION_SUMMARY_V2, regular_context=context)
    legacy = summary_message(messages=details, **args)
    assert '미완료·제한 0' in legacy['text'] and '기술지표 자료 제한' not in legacy['text']
    details[0]['summary_row']['source_quality'] = quality.project(retained_context())
    normal = retained_context()
    normal['ticker'] = 'NORMAL'
    normal['native_technical_context']['periods'] = {
        'monthly': normal['native_technical_context']['periods']['monthly']}
    details[1]['summary_row']['source_quality'] = quality.project(normal)
    current = summary_message(messages=details, **args)
    assert '분석 완료 2/2' in current['text'] and '미완료 0' in current['text']
    assert '기술지표 자료 제한 1/2종목' in current['text'] and '일봉·주봉' in current['text']
    verify_summary_message(messages=[market, current, *details], market='us', subjects=subjects, omitted={})
    details[0]['summary_row']['source_quality']['technical']['periods'][0]['status'] = 'AVAILABLE'
    with pytest.raises(ValueError, match='source_quality_summary_changed'):
        summary_message(messages=details, **args)
    for detail in details:
        detail['summary_row']['source_quality'] = quality.project(dict(
            ticker=detail['message_id'], source_generation='source-without-native'))
    absent = summary_message(messages=details, **args)['text']
    assert '기술지표 자료 제한 집계 불가' in absent and '집계 미확인 2종목' in absent
    assert '기술지표 자료 제한 0/2종목 확인' not in absent


def test_new_guidance_requires_original_source_marker_and_preserves_old_prompt():
    from app.services.business_quality_guidance import filing_coverage_guidance
    assert filing_coverage_guidance({'economic_context': {'observations': []}}) == ''
    assert 'cash installments' in filing_coverage_guidance(dict(economic_context=dict(observations=[
        dict(observation=dict(selection_version='FILING_EVIDENCE_COVERAGE_V2'))])))
    old = owner.build_request(**inputs(legacy=False))
    assert 'cash installments' not in contract.prompt_for(owner.semantic_input(old))


@pytest.mark.parametrize('market', ['kr', 'us'])
def test_real_detail_and_summary_use_same_bound_limit_owner(monkeypatch, market):
    from tests.test_c58_native_model_delivery import (
        native_case, bound_b_input, renderer_case, b2_with_native, outputs, renderer, authorize_b2, SOL_HIGH_V1,
    )
    case = native_case(market, blocked=('daily', 'weekly'))
    session, ticker, source, _, _, _ = case
    context, entries, _ = bound_b_input(case)
    candidate = entries['tactical_candidates'][0]
    accepted, _, old = renderer_case(case, context, candidate)
    original_builder = owner.build_request
    def new_builder(**kwargs):
        return original_builder(**kwargs, step2_quality=True)
    monkeypatch.setattr(owner, 'build_request', new_builder)
    request = b2_with_native(context, security_id=source['valuation_view']['security_id'],
        frozen_authority=owner.semantic_input(old)['authority_digests'],
        selected_candidate=candidate['candidate_id'])
    output = next(row for row in outputs(request) if row['new_buyer'] == 'ATTRACTIVE')
    auth = authorize_b2(request, generation_id=session.gen, source_generation_id=session.source_gen,
        source_envelope_sha256=digest('synthetic envelope'), owner_sha256=digest('synthetic owner'),
        core_sha256=digest(session.cores[ticker]), pass_a_sha256=digest(session.arows[ticker]),
        pass_b_sha256=digest(session.brows[ticker]), execution_profile=SOL_HIGH_V1)
    raw = dict(new_buyer_shadow=output)
    result = dict(contract='production-b2-accepted-result-v1', generation_id=session.gen,
        ticker=ticker, security_id=source['valuation_view']['security_id'], request_sha256=auth.request_sha256,
        authorization_sha256=digest(auth.model_dump(mode='json')), output=raw, output_sha256=digest(raw),
        status='PASS', attempts=[], semantic_retries=0)
    session.b2_request = lambda key: request
    monkeypatch.setattr(renderer, 'stock_plan', lambda *args: accepted)
    message = renderer.stock_message(session, ticker, dict(result=result, authorization=auth.model_dump(mode='json')),
        execution_profile=SOL_HIGH_V1, include_summary=True)
    assert '일봉·주봉의 적격 기술지표를 확보하지 못했습니다.' in message['text']
    assert message['summary_row']['source_quality'] == quality.verify(owner.semantic_input(request))
    assert message['summary_row']['status'] == 'COMPLETE'
    assert message['summary_row']['economic'] == output['new_buyer'] == 'ATTRACTIVE'
