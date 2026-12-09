"""Display regression boundaries for the observed long and mixed-cohort Summaries."""
from copy import deepcopy

import pytest

from app.services.monitoring_summary import summary_message, verify_summary_message, telegram_message_parts
from app.services.regular_summary_presentation import (
    REGULAR_ACTION_SUMMARY_V3, REGULAR_ACTION_SUMMARY_V4, project_regular_summary,
)
from app.services.unified_snapshot_contract import digest
from tests.test_step2_quality_summary import _detail
from tests.test_phase1_finalization import both, regular


def cohort(*, market='us', count=14, omitted=(), limited=(), version=REGULAR_ACTION_SUMMARY_V4):
    subjects = tuple(f'S{i:02d}' for i in range(count))
    generation = 'summary-v4-offline'
    omissions = {subjects[i]: dict(status='B2_UNISSUED_TIMEOUT', attempts=3) for i in omitted}
    details = [_detail(ticker, generation) for ticker in subjects if ticker not in omissions]
    economic = ('현재 가격의 경제적 매력은 인정하지만 재투자 부담과 후속 수익성을 함께 확인해야 한다. '
                '영업현금 개선은 지지 근거이고 재고 증가는 반대 근거다.')
    for i, detail in enumerate(details):
        row = detail['summary_row']
        row.update(status='UNKNOWN_LIMIT' if subjects.index(row['ticker']) in limited else 'COMPLETE',
            invalidation='선택 지지 무효화선 $8.00 · 일봉 완료봉 조건',
            rr_basis='ENTRY 적격 저항 기준 · 중간 장벽 역할 미확정',
            economic_method=dict(candidate=None, selection=dict(rationale='아주 긴 방법 설명 ' * 30),
                method_review_audit=[dict(method_id='FY1_EPS_MULTIPLE', state='SOURCE_UNAVAILABLE'),
                    dict(method_id='BOOK_VALUE_MULTIPLE', state='INSUFFICIENT_EVIDENCE')]))
        detail['text'] = '보존된 상세 문안과 전체 현금흐름·밸류에이션 사유 ' + str(i)
    market_message = dict(message_id='MARKET_' + market.upper(), generation_id=generation,
                          plan_sha256='market', text='보존된 시장 상세')
    roster = dict(market=market, generation=generation, rows=[dict(ticker=t) for t in subjects])
    roster['sha256'] = digest(roster)
    cores = {ticker: dict(business_assessment=dict(facets=[dict(facet='PROFIT_ENGINE',
        reason='여러 사업 부문의 분석과 반대 근거를 빠짐없이 기록했다. ' * 4, evidence_refs=['filing'])]))
        for ticker in subjects}
    decisions = {ticker: dict(holder='HOLDABLE') for ticker in subjects}
    b2_rows = {row['summary_row']['ticker']: dict(result=dict(output=dict(new_buyer_shadow=dict(
        economic_reason=economic, valuation_context=dict(valuation_evidence_refs=['valuation'],
                                                         business_evidence_refs=['filing'])))))
        for row in details if row['summary_row']['status'] == 'COMPLETE'}
    context = project_regular_summary(market=market, generation=generation, subjects=subjects,
        roster=roster, market_decision=dict(market=market.upper(), regime='MIXED'),
        cores=cores, decisions=decisions, b2_rows=b2_rows, presentation_version=version)
    args = dict(market=market, generation=generation, subjects=subjects, omitted=omissions,
        completed='2026-12-09', cutoff='2026-12-09T07:00:00+00:00', market_message=market_message,
        presentation_version=version, regular_context=context)
    return details, market_message, args


def checked(details, market, args):
    before = deepcopy((details, args['regular_context']))
    summary = summary_message(messages=details, **args)
    verify_summary_message(messages=[market, summary, *details], market=args['market'],
        subjects=args['subjects'], omitted=args['omitted'], expected_presentation=args['presentation_version'])
    assert (details, args['regular_context']) == before
    return summary


def test_mixed_completion_count_preserves_unknown_and_exhausted_timeout_without_decisions():
    details, market, args = cohort(count=4, omitted=(3,), limited=(2,))
    result = checked(details, market, args)
    text = result['text']
    assert '일반 분석 완료 2 · 제한 분석 1 · 미발행 1 / 전체 4' in text
    assert 'S02 — 판단 자료 부족 (OBSERVE) · 신규·보유 판단 미확정' in text
    assert 'S03 — B2 타임아웃' in text and 'B 단계 수락자료 보존 · 최종 종목 판단 미완료' in text
    assert '최종 종목 판단 미완료' not in text.split('\n제한 분석\n')[1].split('\n미발행\n')[0]
    assert 'S02 · $10.00' not in text and 'S03 · $10.00' not in text
    assert result['summary_binding']['rows'][-1]['attempts'] == 3
    assert '경제적 매력 있음 2종목' in text and '신규 검토 0 · 조건부 0 · 대기 2' in text


@pytest.mark.parametrize('market,count', [('kr', 8), ('us', 14)])
def test_observed_cohort_sizes_fit_compact_transport_and_keep_accepted_conditions(market, count):
    details, market_message, args = cohort(market=market, count=count)
    result = checked(details, market_message, args)
    parts = telegram_message_parts(result)
    assert len(parts) <= (1 if market == 'kr' else 2)
    assert all(len(part.encode('utf-16-le')) // 2 <= 4096 for part in parts)
    text = result['text']
    assert all(f'S{i:02d} · 기준가격 $10.00 · 신규 가격 조정 대기' in text for i in range(count))
    assert text.count('현재 RR 1.00배') == count
    assert text.count('관찰 지지 $9–$10') == count
    assert text.count('선택 지지 무효화선 $8.00 · 일봉 완료봉 조건') == count
    assert '아주 긴 방법 설명' not in text
    assert 'FY1 이익법: 주당 기준값 미확보 · 장부가법: 가정 근거 부족' in text
    assert '현재 가격의 경제적 매력은 인정하지만 재투자 부담과 후속 수익성을 함께 확인해야 한다.' in text
    assert details[0]['text'].startswith('보존된 상세 문안')


def test_unknown_limit_is_not_execution_failure_and_blocked_support_not_entry_signal():
    details, market, args = cohort(count=2, limited=(1,))
    details[0]['summary_row'].update(entry_quality='BLOCKED', rr='구조 재검토', rr2='구조 재검토')
    result = checked(details, market, args)
    text = result['text']
    assert '제한 분석 1 · 미발행 0' in text
    assert '지지 이탈 구조 재검토' in text
    assert '관찰 지지' not in text and '현재 RR' not in text


def test_backend_exclusion_and_source_limit_reasons_are_not_model_nonproposal():
    details, market, args = cohort(count=1)
    audit = details[0]['summary_row']['economic_method']['method_review_audit']
    audit[0]['state'] = 'PROPOSAL_EXCLUDED'
    audit[1]['state'] = 'REVIEW_SOURCE_RESTRICTED'
    text = checked(details, market, args)['text']
    assert 'FY1 이익법: 제안 검증 미통과 · 장부가법: 사용 가능한 근거 제한' in text
    assert '공시 분모 기준 미확보' not in text


def test_incomplete_or_long_sentence_is_not_cut_and_legacy_v3_does_not_gain_v4_fields():
    details, market, args = cohort(count=1)
    quote = args['regular_context']['stocks']['S00']['economic_reason']
    quote['text'] = '완료되지 않은 문장으로 끝'
    assert '판단 ·' not in checked(details, market, args)['text']
    quote['text'] = '길어진 조건과 반대 근거 ' * 30 + '모두 확인한다.'
    assert '판단 ·' not in checked(details, market, args)['text']
    prior_details, prior_market, prior_args = cohort(count=1, version=REGULAR_ACTION_SUMMARY_V3)
    old = checked(prior_details, prior_market, prior_args)
    assert 'economic_reason' not in prior_args['regular_context']['stocks']['S00']
    assert '일반 분석 완료' not in old['text'] and '분석 완료 1/1' in old['text']
    assert '사업 ·' in old['text']


def test_v4_is_prepared_once_for_validate_and_render_with_the_same_details(regular, tmp_path):
    regular.session.markets = {'us': dict(market='US', regime='MIXED')}
    regular.session.cores = {'AAA': {}}
    regular.session.brows = {'AAA': {}}
    snapshot = regular.req['snapshot']
    snapshot['collection']['monitoring_input']['source_generation_id'] = 'source'
    source_pin = digest(snapshot['collection']['monitoring_input'])
    regular.owned['source_generation_id'] = 'source'
    regular.session.source['source_generation_id'] = 'source'
    for binding in (regular.bridge.child_binding, snapshot['child_binding']):
        binding.update(summary_presentation_version=REGULAR_ACTION_SUMMARY_V4,
                       consumed_source_sha256=source_pin)
    regular.req.update(snapshot_sha256=digest(snapshot), configuration_sha256=digest(regular.bridge.child_binding))
    for stage in regular.req['inputs'].values():
        stage['snapshot_sha256'] = regular.req['snapshot_sha256']
    validated, rendered = both(regular, tmp_path)
    messages = rendered.output['messages']
    assert messages == validated.output['prepared_bundle']['messages']
    assert messages[1]['summary_binding']['presentation_version'] == REGULAR_ACTION_SUMMARY_V4
    assert '일반 분석 완료 1 · 제한 분석 0 · 미발행 0' in messages[1]['text']
    assert messages[-1]['text'] == '준비한 원문 📈\n'
    assert regular.counts['stocks'] == 1
