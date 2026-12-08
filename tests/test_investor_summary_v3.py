"""Accepted investor conditions reach the display, without new decisions or calls."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.services.monitoring_summary import summary_message, verify_summary_message, telegram_message_parts
from app.services.regular_summary_presentation import (
    REGULAR_ACTION_SUMMARY, REGULAR_ACTION_SUMMARY_V2, REGULAR_ACTION_SUMMARY_V3,
    project_regular_summary, supplement_regular_context,
)
from app.services.unified_snapshot_contract import digest
from tests.test_step2_quality_summary import _detail
from tests.test_phase1_finalization import both, regular


def fixture(version, *, subjects=('ALPHA',), limitations=()):
    generation = 'investor-summary-offline'
    details = [_detail(ticker, generation) for ticker in subjects]
    for detail in details:
        detail['summary_row'].update(
            invalidation='선택 지지 무효화선 $8.00 · 일봉 완료봉 조건',
            rr_basis='ENTRY 적격 저항 기준 · 중간 장벽 역할 미확정')
        if detail['message_id'] in limitations:
            detail['summary_row']['status'] = 'UNKNOWN_LIMIT'
    market = dict(message_id='MARKET_US', generation_id=generation, plan_sha256='market')
    roster = dict(market='us', generation=generation, rows=[dict(ticker=t) for t in subjects])
    roster['sha256'] = digest(roster)
    cores = {ticker: dict(business_assessment=dict(facets=[
        dict(facet='PROFIT_ENGINE', reason='수주 증가는 출하와 대금 회수의 확인이 필요합니다.', evidence_refs=['orders']),
        dict(facet='CASH_AND_CAPITAL', reason='이익 증가와 운전자본 부담을 함께 검토합니다.', evidence_refs=['cash']),
    ], risk_materiality=[dict(assessment='ORDINARY_BURDEN',
        reason='투자 확대가 현금 전환을 늦출 수 있습니다.', evidence_refs=['risk'])])) for ticker in subjects}
    context = project_regular_summary(market='us', generation=generation, subjects=subjects,
        roster=roster, market_decision=dict(market='US', regime='MIXED'), cores=cores,
        decisions={ticker: dict(holder='HOLDABLE') for ticker in subjects},
        b2_rows={ticker: {} for ticker in subjects if ticker not in limitations}, presentation_version=version)
    args = dict(market='us', generation=generation, subjects=subjects, omitted={},
        completed='2026-12-07', cutoff='2026-12-08T00:00:00+00:00', market_message=market,
        presentation_version=version, regular_context=context)
    return details, market, args


def test_v3_reuses_exact_price_stop_rr_and_cash_reason_without_changing_action():
    details, market, args = fixture(REGULAR_ACTION_SUMMARY_V3)
    originals = deepcopy(details)
    result = summary_message(messages=details, **args)
    text = result['text']
    assert 'ALPHA · 기준가격 $10.00 · 기업 평가 HOLD · 신규 가격 조정 대기 · 보유 HOLD' in text
    assert '현금·주당가치 · 이익 증가와 운전자본 부담을 함께 검토합니다.' in text
    assert '점검 · 투자 확대가 현금 전환을 늦출 수 있습니다.' in text
    assert '기술 · 혼재·개선 · 현재 RR 1.00배 · 지지 진입 가정 RR2 교집합 없음' in text
    assert 'ENTRY 적격 저항 기준 · 중간 장벽 역할 미확정' in text
    assert '관찰 지지 · $9–$10' in text
    assert '선택 지지 무효화선 $8.00 · 일봉 완료봉 조건' in text
    assert details == originals
    verify_summary_message(messages=[market, result, *details], market='us', subjects=args['subjects'], omitted={})


@pytest.mark.parametrize('version', [REGULAR_ACTION_SUMMARY, REGULAR_ACTION_SUMMARY_V2])
def test_prior_summary_versions_do_not_gain_new_conditions_or_cash_fields(version):
    details, market, args = fixture(version)
    result = summary_message(messages=details, **args)
    assert '기준가격' not in result['text'] and '$8.00' not in result['text']
    assert '현금·주당가치' not in result['text']
    assert 'cash_and_share' not in args['regular_context']['stocks']['ALPHA']
    verify_summary_message(messages=[market, result, *details], market='us', subjects=args['subjects'], omitted={})


def test_blocked_structure_never_turns_existing_support_into_an_entry_condition():
    details, _, args = fixture(REGULAR_ACTION_SUMMARY_V3)
    details[0]['summary_row'].update(entry_quality='BLOCKED', rr='구조 재검토', rr2='구조 재검토')
    text = summary_message(messages=details, **args)['text']
    assert '관찰 지지' not in text and '현재 RR' not in text
    assert 'ENTRY 적격 저항 기준' not in text
    assert '신규 가격 조정 대기' in text


def test_stale_limitation_is_visible_without_a_hold_decision_or_current_financial_amounts(tmp_path):
    from app.services.bounded_financial_projection import project
    from app.services.financial_limitation_presentation import project as display, limitation_lines
    from tests.test_stale_reported_source_boundary import financial_fixture, selected_quality

    inputs = financial_fixture(tmp_path / 'stale', '005930', '2026-12-07T15:00:00+00:00')
    projection = project(**inputs)
    _, quality = selected_quality(inputs, projection)
    source = dict(financial_state=dict(status='STALE_REPORTED_FINANCIAL_LIMITATION'),
        projection=projection, quality_view=quality)
    view = display(source)
    assert view['age_days'] == 161 and view['cadence_days'] == 160
    assert all(key not in view for key in ('fields', 'snapshots', 'values', 'comparisons'))
    assert '현재 사업 방향과 공식 가치평가 분모에서 제외' in '\n'.join(limitation_lines(view))
    details, market, args = fixture(REGULAR_ACTION_SUMMARY_V3, subjects=('LIMITED',), limitations=('LIMITED',))
    details[0]['summary_row']['financial_limitation'] = view
    result = summary_message(messages=details, **args)
    assert '보고기간 말 2026-06-30 · 공시일 2026-08-14' in result['text']
    assert '2026-12-08 현지 기준 보고기간 말로부터 161일 경과 · 최신성 기준 160일' in result['text']
    assert '신규·보유 판단 미확정' in result['text']
    assert '보유 HOLD' not in result['text']
    verify_summary_message(messages=[market, result, *details], market='us', subjects=args['subjects'], omitted={})
    assert display(dict(financial_state=dict(status='FRESH_SELECTED_SOURCE'))) is None


@pytest.mark.parametrize('market,ticker,cutoff', [
    ('us', 'MU', '2026-12-08T05:00:00+00:00'),
    ('kr', '005930', '2026-12-07T15:00:00+00:00'),
])
def test_real_stale_source_owner_to_limitation_detail_and_summary(tmp_path, market, ticker, cutoff):
    from app.services.production_message_renderer import limitation_message
    from app.services.unified_source_policy import UnifiedSourcePolicy
    from scripts.r2b_r9_full_fresh_requalification import prepare_fresh_subject
    from tests.rev8_source_fixtures import POLICY, fresh_inputs
    from tests.rev28_native_fixtures import native_input
    from tests.test_r9_rev9_context_only import unknown_decision
    from tests.test_stale_reported_source_boundary import dated_plan

    generation = 'stale-render-offline'
    frozen = dated_plan(cutoff)
    policy = UnifiedSourcePolicy(POLICY.allowed_providers | frozenset({'finnhub', 'kiwoom_rest'}))
    inputs = fresh_inputs(tmp_path, ticker, verified_identity=True, plan=frozen, policy=policy)
    security = inputs['financial_inputs']['plan']['security']
    inputs['valuation_inputs'] = native_input(security, start=frozen.frozen_at, run=frozen.run_id, policy=policy)
    prepared = prepare_fresh_subject(inputs, execution_generation_id=generation)
    assert prepared['prepared']['mode'] == 'UNKNOWN_LIMIT'
    source = prepared['stock']
    before = digest(source)
    session = SimpleNamespace(gen=generation, market=market, fresh_stocks={ticker: source},
        prepared={ticker: dict(prepared['prepared'], source_authority=prepared['authority'])},
        limitation_decision=lambda _: unknown_decision(prepared['prepared']),
        limitation_seed=lambda _: inputs['technical_inputs']['local_seed'])
    detail = limitation_message(session, ticker, include_summary=True)
    assert '보고기간 말 2026-06-30' in detail['text']
    assert '161일 경과 · 최신성 기준 160일' in detail['text']
    assert '현재 사업 방향과 공식 가치평가 분모에서 제외' in detail['text']
    assert detail['decision_mode'] == detail['summary_row']['status'] == 'UNKNOWN_LIMIT'
    assert detail['summary_row']['financial_limitation']['age_days'] == 161
    assert digest(source) == before
    roster = dict(market=market, generation=generation, rows=[dict(ticker=ticker)])
    roster['sha256'] = digest(roster)
    context = project_regular_summary(market=market, generation=generation, subjects=[ticker], roster=roster,
        market_decision=dict(market=market.upper(), regime='MIXED'), cores={}, decisions={}, b2_rows={},
        presentation_version=REGULAR_ACTION_SUMMARY_V3)
    market_message = dict(message_id='MARKET_' + market.upper(), generation_id=generation, plan_sha256='market')
    summary = summary_message(market=market, generation=generation, subjects=[ticker], messages=[detail], omitted={},
        completed='2026-12-07', cutoff=cutoff, market_message=market_message,
        presentation_version=REGULAR_ACTION_SUMMARY_V3, regular_context=context)
    verify_summary_message(messages=[market_message, summary, detail], market=market, subjects=[ticker], omitted={})
    assert '신규·보유 판단 미확정' in summary['text'] and '161일 경과' in summary['text']


def test_v3_partial_supplement_and_long_cohort_keep_all_accepted_text():
    subjects = tuple(f'S{i:03d}' for i in range(100))
    details, market, args = fixture(REGULAR_ACTION_SUMMARY_V3, subjects=subjects)
    result = summary_message(messages=details, **args)
    parts = telegram_message_parts(result)
    assert len(parts) > 1
    assert max(len(part.encode('utf-16-le')) // 2 for part in parts) <= 4096
    assert ''.join(part.split('\n', 1)[1] for part in parts) == result['text']
    assert all(f'{ticker} · 기준가격' in result['text'] for ticker in subjects)
    before = deepcopy(args['regular_context'])
    context = supplement_regular_context(args['regular_context'], [])
    assert context == before and args['regular_context'] == before


def test_actual_validate_and_render_reuse_one_v3_prepared_summary(regular, tmp_path):
    regular.session.markets = {'us': dict(market='US', regime='MIXED')}
    regular.session.cores = {'AAA': {}}
    regular.session.brows = {'AAA': {}}
    snapshot = regular.req['snapshot']
    snapshot['collection']['monitoring_input']['source_generation_id'] = 'source'
    source_pin = digest(snapshot['collection']['monitoring_input'])
    regular.owned['source_generation_id'] = 'source'
    regular.session.source['source_generation_id'] = 'source'
    for binding in (regular.bridge.child_binding, snapshot['child_binding']):
        binding.update(summary_presentation_version=REGULAR_ACTION_SUMMARY_V3, consumed_source_sha256=source_pin)
    regular.req.update(snapshot_sha256=digest(snapshot), configuration_sha256=digest(regular.bridge.child_binding))
    for stage in regular.req['inputs'].values():
        stage['snapshot_sha256'] = regular.req['snapshot_sha256']
    validated, rendered = both(regular, tmp_path)
    messages = rendered.output['messages']
    assert messages == validated.output['prepared_bundle']['messages']
    assert messages[1]['summary_binding']['presentation_version'] == REGULAR_ACTION_SUMMARY_V3
    assert '기준가격 $10.00' in messages[1]['text']
    assert regular.counts['stocks'] == 1


@pytest.mark.parametrize('disposition,label', [('ADOPT', '해석 채택'), ('CONDITIONAL', '조건부 활용'), ('REJECT', '불채택')])
def test_holder_text_exposes_actual_b2_stock_disposition_without_changing_private_choice(monkeypatch, disposition, label):
    from app.services import monitoring_summary
    from app.services.exact_research_holder import project_holder
    from app.services.exact_research_holder_review import build_context, enrich_context
    from tests.test_exact_research_holder_review import reviewed_output
    from tests.test_exact_research_runtime import transport

    monkeypatch.setattr(monitoring_summary, 'accepted_stock_summary', lambda *args: dict(
        holder='REVIEW', economic='ATTRACTIVE', action_class='REVIEW_NOW', technical='ACCEPTED', action='공통 판단'))
    frame = transport(with_holder=True)
    projection = frame['holder_context']
    projection['context']['user_inputs']['average_cost'] = dict(status='KNOWN', value='11')
    projection['sha256'] = digest(projection['context'])
    private = build_context(projection, frame['stock_reference'], ticker='XACT',
        completed_session='2026-11-16', analysis_as_of=frame['request_scope']['analysis_as_of'])
    private = enrich_context(private, dict(value=10, currency='USD', as_of='2026-11-16',
        basis='adjusted_close', ref_id='canonical:accepted-price'))
    output = reviewed_output(private, 'REDUCE')
    output['stock_evidence_reviews'][0]['disposition'] = disposition
    plan = SimpleNamespace(base=SimpleNamespace(accepted_calibration=SimpleNamespace(
        decision={'holder_reason': '수락한 보유 검토 근거'})),
        b2_result={'output': {'new_buyer_shadow': {'active_risk_refs': ['risk'], 'personal_holder_review': output}}},
        b2_request={'provider_request': {'input': {'personal_holder_context': private}}}, acceptance_sha256='d' * 64)
    args = dict(packet=SimpleNamespace(ticker='XACT'), plan=plan, entry_context={}, company_text_sha256='e' * 64)
    before = deepcopy(plan.b2_result)
    old = project_holder(projection, frame['stock_reference'], **args)
    new = project_holder(projection, frame['stock_reference'], **args, include_evidence_use=True)
    assert new['current'] == old['current'] and new['review'] == old['review']
    assert new['adjudication'] == old['adjudication'] and plan.b2_result == before
    assert new['quantitative_context'] == old['quantitative_context'] == private['quantitative_context']
    assert '개인 수치 비교' in new['text'] and '-9.09%' in new['text']
    assert new['quantitative_context']['known_inputs']['current']['quantity'] is None
    assert '독립 기술 해석 · 조건부 반영' in new['text']
    assert f'Stock 근거 1 · {label}' in new['text']
    assert output['stock_evidence_reviews'][0]['reason'] in new['text']
    assert 'Stock 원본 근거 활용' not in old['text'] and 'presentation_version' not in old
    assert new['presentation_version'] == 'holder-evidence-use-v1'
    assert new['current']['actual_execution'] == 'ACTUAL_TRADE_PARAMETERS_NOT_SUPPLIED'
