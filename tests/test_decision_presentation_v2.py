"""New explanatory displays preserve old frozen assessment and numeric ownership."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.services import decision_presentation as display
from app.services import detailed_stock_message_v2 as detail
from app.services.numeric_semantic_registry import semantic_spec, selected_invalidation_distance_label
from app.services.unified_snapshot_contract import digest
from tests.test_entry_execution_context import request_for
from tests.test_c43_offline import fixture
from app.services import new_buyer_request_owner as owner


NEW = {'decision_comparison_version': 'decision-comparison-v2'}


def _diagnostics():
    return dict(arithmetic_count=0, selectable_count=0, selection_limits=[],
        official={
            'PER': dict(denominator_status='BASIS_UNRESOLVED', history_status='MISSING',
                reasons=['DART_FY_CROSS_FILING_BASIS_UNRESOLVED', 'MISSING_HISTORICAL_PE_STATISTICS']),
            'PBR': dict(denominator_status='QUALIFIED', history_status='INSUFFICIENT',
                reported_per_share=dict(quote_basis_comparable=False))},
        provider={})


def test_present_diagnostics_do_not_borrow_old_history_causes_or_change_old_projection():
    diagnostics = _diagnostics()
    context = dict(economic_price_diagnostics=diagnostics)
    old = detail._economic_price_projection(context, {})
    assert 'current_denominator_diagnostics' not in old
    assert detail._economic_price_projection(dict(context, decision_comparison_version='decision-comparison-v1'), {}) == old
    projection = detail._economic_price_projection(dict(context, **NEW), {})
    current = projection['current_denominator_diagnostics']
    assert current['PER']['status'] == 'BASIS_UNRESOLVED'
    assert 'current_reasons' not in current['PER']
    assert current['PBR']['status'] == 'QUALIFIED' and current['PBR']['quote_comparable'] is False
    assert projection['inputs']['official']['PBR']['history_status'] == 'INSUFFICIENT'


def test_new_diagnostics_preserve_current_reason_scope_and_model_review_together():
    diagnostics = _diagnostics()
    current = diagnostics['official']['PER']
    current.update(diagnostic_version=display.CURRENT_DIAGNOSTIC_VERSION,
        current_reasons=['DART_FY_CROSS_FILING_BASIS_UNRESOLVED'],
        current_basis=dict(period_end='2026-09-30', statement_basis='CFS', subject_class='ORDINARY'),
        diagnostic_sha256='a' * 64)
    diagnostics['arithmetic_count'] = 1
    output = dict(economic_price_review=dict(method_reviews={
        'PER': dict(suitability='SECONDARY', reason='수락된 의견.', evidence_refs=['business:1'])}))
    context = dict(economic_price_diagnostics=diagnostics, **NEW)
    before = deepcopy(context)
    projection = detail._economic_price_projection(context, output)
    row = projection['current_denominator_diagnostics']['PER']
    assert row['current_reasons'] == ['DART_FY_CROSS_FILING_BASIS_UNRESOLVED']
    assert row['current_basis']['statement_basis'] == 'CFS'
    assert row['diagnostic_sha256'] == 'a' * 64
    assert row['diagnostics_sha256'] == digest(current)
    assert projection['methods'] == output['economic_price_review']['method_reviews']
    assert projection['inputs']['official']['PER']['history_status'] == 'MISSING'
    assert context == before


@pytest.mark.parametrize('current,band', [(False,False),(True,False),(False,True),(True,True)])
def test_reclaim_and_overlap_are_independent_observations(current, band):
    scenario = dict(candidate_id='selected', evidence_ref='canonical:zone',
        as_of='2026-12-10', timeframe='daily', status='intact', current_position='INSIDE_SUPPORT',
        current_overlap=current, band_overlap=band,
        observed_support_reclaim=dict(break_date='2026-06-22', reclaim_date='2026-12-10'))
    assessment = SimpleNamespace(scenario=scenario)
    before = deepcopy(scenario)
    assert display.entry_observations({}, assessment) is None
    assert display.entry_observations({'decision_comparison_version': 'decision-comparison-v1'}, assessment) is None
    projected = display.entry_observations(NEW, assessment)
    text = '\n'.join(projected['lines'])
    assert '종가 이탈 2026-06-22 → 재회복 2026-12-10' in text
    assert ('현재가에 적격 저항이 중첩' in text) == current
    assert ('가정 지지 접근 구간에도 저항' in text) == band
    assert '현재 돌파나 진입 조건 충족을 뜻하지 않습니다' in text
    assert scenario == before


@pytest.mark.parametrize('status,position', [('hard_invalid','BELOW_SUPPORT'),('intact','BELOW_SUPPORT')])
def test_reclaimed_then_failed_structure_is_only_a_past_event(status, position):
    scenario = dict(status=status, current_position=position,
        observed_support_reclaim=dict(break_date='2026-12-01', reclaim_date='2026-12-03'))
    text = '\n'.join(display.entry_observations(NEW, SimpleNamespace(scenario=scenario))['lines'])
    assert '과거 재회복 관측' in text and '현재 상태: 지지 구간 아래' in text


def test_new_entry_text_does_not_change_frozen_assessment_or_timing_after_early_return():
    context = fixture()
    context['decision_evidence'][2]['statement']['entry_scenario'] = dict(
        chart_only=True, reference_price=10, invalidation=8, current_target=11.4,
        current_rr_reason='ACTIVE_RESISTANCE_OVERLAP', current_overlap=True, active_obstacle=True,
        band_overlap=True, status='intact', current_position='INSIDE_SUPPORT',
        observed_support_reclaim=dict(break_date='2026-11-19', reclaim_date='2026-11-20'))
    request, output, bound = request_for(context)
    semantic = owner.semantic_input(request)
    result = detail._entry_assessment(semantic, output['timing_context'], bound, 'us', '2026-11-23')
    frozen = deepcopy(semantic['entry_execution_context'])
    old_lines, _ = detail._entry_lines(output, semantic, bound, 'us', '2026-11-23', assessment=result)
    new_lines, _ = detail._entry_lines(output, dict(semantic, **NEW), bound, 'us', '2026-11-23', assessment=result)
    assert '재회복 2026-11-20' not in '\n'.join(old_lines)
    assert '재회복 2026-11-20' in '\n'.join(new_lines)
    assert new_lines[-1] == old_lines[-1]
    assert semantic['entry_execution_context'] == frozen
    assert result.quality == 'CAUTION' and result.reason_code == 'SUPPORT_RESISTANCE_OVERLAP'
    assert detail._entry_assessment(semantic, output['timing_context'], bound, 'us', '2026-11-23') == result


def _source_case(timeframe='weekly', label='2026-11-30'):
    session = '2026-12-10'
    scenario = dict(chart_only=True, as_of=session, timeframe=timeframe, reference_price=100,
        invalidation=80, current_target=110, current_rr=0.5,
        current_upside_pct=10, current_downside_pct=20, classification='poor_chase',
        evidence_ref='canonical:zone', confirmation_bar='2026-08-10')
    if label:
        scenario[timeframe + '_bar_date'] = label
    fact = dict(fact_id='zone', ticker='X', fact_type='chart_support_zone', as_of_date=session,
                fields=dict(currency='USD', timeframe=timeframe, entry_scenario=scenario))
    registry = [dict(fact_id='zone', field_path='fields.entry_scenario.' + key,
        value=scenario[key], unit=unit, registered=True, prose_allowed=True)
        for key, unit in [('reference_price','USD'),('invalidation','USD'),('current_target','USD'),
                         ('current_rr','x'),('current_upside_pct','pct'),('current_downside_pct','pct')]]
    source = dict(packet=dict(stocks=[dict(ticker='X', fact_catalog=[fact], numeric_registry=registry,
        chart_context=dict(timeframes={timeframe: dict(as_of_date=label)}))]),
        source_graph=dict(zone=dict(ticker='X', fact_sha256=digest(fact))))
    assessment = detail.EntryAssessment(quality='CAUTION', reason_code='CURRENT_PRICE_RISK_REWARD_POOR_CHASE',
        location='', note='', scenario=scenario, invalidation_ref='canonical:zone',
        invalidation_price=80, invalidation_timeframe=timeframe)
    return SimpleNamespace(ticker='X', market='us'), SimpleNamespace(source_stock=source), assessment, session


@pytest.mark.parametrize('frame,label', [('weekly','2026-11-30'),('daily','2026-12-10'),('weekly',None)])
def test_new_date_labels_preserve_source_bar_labels_and_legacy_rows(frame, label):
    packet, base, assessment, session = _source_case(frame, label)
    old = detail._entry_invalidation_row(packet, base, assessment, session)
    new = detail._entry_invalidation_row(packet, base, assessment, session, presentation_v2=True)
    assert f'({session} ' in old.text and '사용 봉 라벨' not in old.text
    assert f'평가 {session}' in new.text
    assert '사용 봉 라벨 ' + (label or '미제공') in new.text
    assert '구조 확인 봉 2026-08-10' in new.text
    assert old.numeric_registry_keys == new.numeric_registry_keys
    assert old.source_hashes == new.source_hashes


def test_reference_distance_label_preserves_operands_and_legacy_semantics():
    packet, base, assessment, session = _source_case()
    before = deepcopy(base.source_stock)
    old = detail._entry_scenario_row(packet, base, assessment, session)
    new = detail._entry_scenario_row(packet, base, assessment, session, presentation_v2=True)
    assert '무효화선까지 하락 위험폭 20.00%' in old.text
    assert '무효화 참고선까지 거리 20.00%' in new.text
    assert new.text.count('최대 손실이 아닙니다') == 1
    assert '손익비 0.50배' in old.text and '손익비 0.50배' in new.text
    assert old.numeric_registry_keys == new.numeric_registry_keys
    assert old.source_hashes == new.source_hashes and base.source_stock == before
    assert selected_invalidation_distance_label() == semantic_spec('chart_upside_downside_pct').approved_labels[1]
    assert '무효화 참고선까지 거리' not in semantic_spec('chart_upside_downside_pct').approved_labels


@pytest.mark.parametrize('inside,registered,reason,shown', [
    (True, True, 'SUPPORT_RESISTANCE_OVERLAP', True),
    (False, True, 'SUPPORT_RESISTANCE_OVERLAP', False),
    (True, False, 'SUPPORT_RESISTANCE_OVERLAP', False),
    (True, True, 'INTERMEDIATE_ROLE_UNCONFIRMED', False),
])
def test_hypothetical_band_blocker_is_current_obstacle_only_with_registered_containment(inside, registered, reason, shown):
    packet, base, assessment, session = _source_case()
    scenario = assessment.scenario
    low, high = (98, 102) if inside else (90, 95)
    scenario.update(current_overlap=True, band_overlap=True, band_reason=reason,
        band_blocker_basis=dict(timeframe='daily', zone_low=low, zone_high=high,
                                role_basis='OBSERVED_RETEST:2026-06-18'))
    stock = base.source_stock['packet']['stocks'][0]
    for key, value in [('zone_low', low), ('zone_high', high)]:
        stock['numeric_registry'].append(dict(fact_id='zone',
            field_path='fields.entry_scenario.band_blocker_basis.' + key, value=value,
            unit='USD', registered=True, prose_allowed=registered))
    base.source_stock['source_graph']['zone']['fact_sha256'] = digest(stock['fact_catalog'][0])
    overlap = display.current_overlap_projection(packet, base, assessment, session)
    assert (overlap is not None) == shown
    rendered = detail._entry_scenario_row(packet, base, assessment, session, presentation_v2=True)
    assert ('현재가와 겹친 적격 저항: 일봉' in rendered.text) == shown
    if shown:
        assert overlap['low'] == 98 and overlap['high'] == 102
        assert 'fields.entry_scenario.reference_price' in ' '.join(overlap['numeric_registry_keys'])
        assert '현재가와 겹친 적격 저항' not in detail._entry_scenario_row(packet, base, assessment, session).text


def test_metric_projection_requires_registered_matching_typed_value_and_keeps_basis():
    fact = dict(metric='CURRENT_FY1_FPER', source_kind='KR_FORWARD',
        registry=dict(registered=True, prose_allowed=True, unit='x', value=4.393164835010433,
                      canonical_display_value='4.39배'),
        metadata=dict(fact_ref='forward', value='4.39316483501043259559699',
            period='2026.12E', estimate_date='2026-11-18', price_date='2026-12-10'),
        source_fact=dict(fact_id='forward'))
    context = dict(qualified_usable_valuation_facts=dict(forward=fact), **NEW)
    projected, = display.qualified_metric_projection(context)
    assert projected['value'] == fact['registry']['value']
    assert projected['display'] == '4.39배' and projected['period'] == '2026.12E'
    assert projected['estimate_date'] == '2026-11-18' and projected['price_date'] == '2026-12-10'
    assert display.qualified_metric_projection(dict(context, decision_comparison_version='decision-comparison-v1')) == []
    fact['metadata']['value'] = '5.0'
    assert display.qualified_metric_projection(context) == []


def test_new_judgment_keeps_overall_meaning_and_separates_economic_and_action():
    decision = dict(directional_buy_score=6.5, overall_direction='BUY', holder='HOLDABLE',
        holder_reason='보유 논지 유지.', confidence='MEDIUM')
    axes = dict(fundamental_attractiveness='ATTRACTIVE')
    lines = ('판단', '최종 신규매수 행동: 가격 확인 대기')
    old = detail._judgment_text(decision, axes, lines, step2=True)
    new = detail._judgment_text(decision, axes, lines, step2=True, presentation_v2=True)
    assert 'AI 분석 판단: BUY' in old and '신규 매수자: ATTRACTIVE' in old
    assert 'AI 분석 판단(Overall): BUY' in new and '경제적 매력: 투자 매력 있음' in new
    assert '최종 신규매수 행동: 가격 확인 대기' in new
    assert '기업 기준 보유 판단: HOLD' in new and '상승 확률 아님' in new


def test_official_metric_keeps_its_own_earnings_period_and_price_basis():
    official = dict(metric='PER', value=9.61, provider='opendart',
        denominator_period_start='2025-10-01', denominator_period_end='2026-09-30',
        publication_date='2026-11-16', price_session='2026-12-10', price_basis='adjusted_close',
        share_basis='FILING_CONFIRMED_COMMON_SECURITY')
    fact = dict(metric='PER', source_kind='OFFICIAL_CURRENT_MULTIPLE',
        registry=dict(registered=True, prose_allowed=True, unit='x', value=9.61,
                      canonical_display_value='9.61배'),
        metadata=dict(fact_ref='official', value=9.61),
        source_fact=dict(fact_id='official', official_current_multiple=official))
    projected, = display.qualified_metric_projection(dict(qualified_usable_valuation_facts={'official':fact}, **NEW))
    assert projected['denominator_period_start'] == '2025-10-01'
    assert projected['denominator_period_end'] == '2026-09-30'
    assert projected['price_date'] == '2026-12-10' and projected['price_basis'] == 'adjusted_close'
    assert projected['provider'] == 'opendart' and projected['period'] is None


@pytest.mark.parametrize('market', ['kr', 'us'])
def test_new_request_runs_through_real_detailed_build_render_and_summary(monkeypatch, market):
    """Only fictional accepted economics are supplied; production plumbing is real."""
    from tests import test_c50_chart_statement as pipeline
    from app.services import production_message_renderer as renderer
    from app.services.canonical_subject_preflight import synthetic_shape_probe
    from app.services.entry_candidate_basis import selected_entry_scenario
    from app.services.entry_execution_context import bind_subject
    from app.services import new_buyer_base_contract as base_contract
    from app.services.vnext_execution_profile import SOL_HIGH_V1

    chart = pipeline.chart_input('daily')
    chart['structure']['nearest_supports'][0]['entry_scenario'] = dict(
        chart_only=True, reference_price=10, invalidation=7.846774, current_target=16,
        current_rr=2.78652, current_upside_pct=60, current_downside_pct=21.53226,
        classification='attractive', active_obstacle=False, current_overlap=False,
        band_overlap=False, status='intact', current_position='INSIDE_SUPPORT',
        confirmation_bar='2026-11-16', daily_bar_date=pipeline.SESSION,
        observed_support_reclaim=dict(break_date='2026-11-18', reclaim_date='2026-11-20'))
    monkeypatch.setattr(pipeline, 'chart_input', lambda _: deepcopy(chart))
    case = pipeline.produced_case(market, 'daily')
    session, ticker, source, _, _, _ = case
    context, entries, _ = pipeline.bound_b_input(case)
    candidate, = entries['tactical_candidates']
    selected = selected_entry_scenario(context, candidate)
    build = owner.build_request

    def new_request(**args):
        frozen = args['v1_request']
        subject = frozen['subject']
        subject['selected_entry_scenario'] = deepcopy(selected)
        subject['entry_execution_context'] = bind_subject(subject, context)
        ref, metric = next((ref, fact) for ref, fact in subject['facts'].items() if fact['metric'] == 'PER')
        metric.update(source_kind='ATOMIC_PROVIDER_SNAPSHOT',
            registry=dict(registered=True, prose_allowed=True, unit='x', value=10,
                          canonical_display_value='10.00배'),
            metadata=dict(value=10, fact_ref=ref, provider='fictional-provider'),
            source_fact=dict(fact_id=ref))
        frozen['output_schema'] = base_contract.output_schema(subject)
        frozen['request_sha256'] = digest({k:v for k,v in frozen.items() if k != 'request_sha256'})
        return build(**args, step2_quality=True)

    def responses(request):
        rows = [synthetic_shape_probe(branch) for branch in request['output_schema']['anyOf']]
        for row in rows:
            if 'economic_reason' in row:
                row['economic_reason'] = '사업 근거와 현재 가격의 기대 보상을 함께 평가합니다.'
        return rows

    monkeypatch.setattr(pipeline.b2, 'build_request', new_request)
    monkeypatch.setattr(pipeline, 'outputs', responses)
    accepted, result, request = pipeline.renderer_case(case, context, candidate)
    assert owner.semantic_input(request)['decision_comparison_version'] == display.VERSION
    before = deepcopy((source, context, result, request))
    monkeypatch.setattr(renderer, 'stock_plan', lambda *_: accepted)
    message = renderer.stock_message(session, ticker, result, execution_profile=SOL_HIGH_V1, include_summary=True)
    row = message['summary_row']
    assert message['status'] == 'PASS' and message['NO_SEND'] is True
    assert 'AI 분석 판단(Overall): ' in message['text']
    assert '무효화 참고선까지 거리 21.53%' in message['text']
    assert '사용 봉 라벨 ' + pipeline.SESSION in row['invalidation']
    assert '재회복 2026-11-20' in message['text']
    assert row['entry_observations']['observed_support_reclaim']['reclaim_date'] == '2026-11-20'
    assert row['valuation_metrics'][0]['display'] == '10.00배'
    assert row['action'] in message['text'] and row['rr'] == '2.79배'
    assert (source, context, result, request) == before
