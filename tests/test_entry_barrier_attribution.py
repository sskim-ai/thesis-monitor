from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.services import detailed_stock_message_v2 as msg
from app.services import production_message_renderer as renderer
from app.services.entry_candidate_basis import selected_entry_scenario
from app.services.ohlcv_structure_service import _candidate_scenario, project_entry_scenarios
from app.services.unified_snapshot_contract import digest
from tests import test_c50_chart_statement as fixture
from tests.test_c60_candidate_scenario import zone


def test_close_prices_keep_distinct_anchor_roles_and_hypothetical_blocker():
    support = zone(90, 95)
    near = dict(zone(119.99, 122, pivot='2026-10-02'), entry_role='unresolved',
                source='price_structure_wave_fibonacci_v3', zone_id='v3:unresolved',
                price_anchor_refs=['a'], entry_role_basis='ROLE_TRANSITION_UNCONFIRMED')
    target = dict(zone(120, 121, 'weekly'), pivot_type='high', entry_role_basis='ORIGINAL_RESISTANCE')
    lower = dict(zone(97, 99, pivot='2026-10-03'), entry_role='support', entry_role_basis='ORIGINAL_SUPPORT')
    inv = dict(available=True, price=85, status='intact')
    current = _candidate_scenario(support, [support, near, target, lower], 110, target, inv, {})
    assert current['possible_current_barrier'] == 119.99 and current['current_target'] == 120
    assert current['current_rr'] == 0.4 and 'band_rr' not in current
    assert current['band_reason'] == 'INTERMEDIATE_ROLE_UNCONFIRMED'
    assert current['possible_current_barrier_basis'] == dict(source=near['source'], timeframe='daily',
        zone_id='v3:unresolved', anchor_refs=['a'], role_basis=near['entry_role_basis'], zone_low=119.99, zone_high=122)
    assert current['band_blocker_basis'] == dict(source='deterministic_ohlcv_structure', timeframe='daily',
        zone_id=None, anchor_refs=['daily:2026-10-03:low'], role_basis='ORIGINAL_SUPPORT', zone_low=97, zone_high=99)
    same = _candidate_scenario(support, [support, near, target], 110, target, inv, {})
    assert same['band_blocker_basis'] == 'SAME_AS_CURRENT_BARRIER'
    assert same['current_rr'] == current['current_rr']


def test_same_anchor_alternatives_already_collapse_before_projection():
    support = zone(90, 95)
    target = dict(zone(120, 121, pivot='2026-11-03'), pivot_type='high')
    copy = dict(target, zone_low=119.99, source='price_structure_wave_fibonacci_v3',
                zone_id='alternate', price_anchor_refs=['original-price-pivot'])
    chart = fixture.chart_input('daily')
    quote = dict(value=110, currency='USD', basis='adjusted_close', as_of=fixture.SESSION)
    chart['timeframes']['daily']['candle']['close'] = 110
    projected = project_entry_scenarios(
        dict(as_of_date=fixture.SESSION, price_basis='adjusted_close', all_zones=[support, target],
             atr={'daily':{'value':1,'available':True}}),
        periods={'daily':[dict(date=fixture.SESSION, open=110, high=111, low=109, close=110, volume=100)]},
        timeframes=chart['timeframes'], quote=quote, session=fixture.SESSION, v3_proposals=[copy])
    retained, = projected['entry_resistances']
    scenario = projected['entry_supports'][0]['entry_scenario']
    assert retained['zone_id'] == scenario['current_target_basis']['zone_id'] == 'alternate'
    assert scenario['current_target'] == 119.99 and 'possible_current_barrier' not in scenario


@pytest.mark.parametrize('market', ['kr', 'us'])
def test_barriers_reach_selected_detail_and_preopen_with_prose_eligible_bounds(monkeypatch, market):
    chart = fixture.chart_input('daily')
    current_basis = dict(source='price_structure_wave_fibonacci_v3', timeframe='weekly', zone_id='v3:current',
        anchor_refs=['pivot:c'], role_basis='ROLE_TRANSITION_UNCONFIRMED', zone_low=13, zone_high=14)
    lower_basis = dict(current_basis, timeframe='daily', zone_id='v3:hypothetical', anchor_refs=['pivot:h'],
        role_basis='ORIGINAL_SUPPORT', zone_low=11.1, zone_high=11.5)
    chart['structure']['nearest_supports'][0]['entry_scenario'] = dict(
        chart_only=True, reference_price=10, invalidation=7.846774, status='intact', current_target=16,
        current_rr=2.78652, classification='attractive', possible_current_barrier=13,
        possible_current_barrier_basis=current_basis, band_blocker_basis=lower_basis,
        band_reason='INTERMEDIATE_ROLE_UNCONFIRMED', band_overlap=False, active_obstacle=False)
    monkeypatch.setattr(fixture, 'chart_input', lambda _: deepcopy(chart))
    case = fixture.produced_case(market, 'daily')
    session, ticker, source, stock, _, _ = case
    ctx, entries, _ = fixture.bound_b_input(case)
    candidate, = entries['tactical_candidates']
    selected = selected_entry_scenario(ctx, candidate)
    assert selected['possible_current_barrier_basis'] == current_basis and selected['band_blocker_basis'] == lower_basis
    build = fixture.b2.build_request

    def synthetic_request(**args):
        v1 = args['v1_request']
        v1['subject']['selected_entry_scenario'] = selected
        v1['output_schema'] = fixture.b1.output_schema(v1['subject'])
        v1['request_sha256'] = digest({k:v for k,v in v1.items() if k != 'request_sha256'})
        return build(**args)

    monkeypatch.setattr(fixture.b2, 'build_request', synthetic_request)
    accepted, row, request = fixture.renderer_case(case, ctx, candidate)
    shadow = row['result']['output']['new_buyer_shadow']
    assessment = msg._entry_assessment(request['provider_request']['input'], shadow['timing_context'], ctx,
                                       market, fixture.SESSION)
    monkeypatch.setattr(renderer, 'stock_plan', lambda *_: accepted)
    message = renderer.stock_message(session, ticker, row, execution_profile=fixture.SOL_HIGH_V1, include_summary=True)
    assert '현재가 기준 관찰 장벽 주봉' in message['text'] and '중간 구조 역할 미확정 (일봉' in message['text']
    preopen = message['summary_row']['preopen']
    assert preopen['current_scenario']['possible_barrier_basis'] == current_basis
    assert preopen['support_scenario']['blocker_basis'] == lower_basis
    assert preopen['current_scenario']['applicable_from'] is None and preopen['current_scenario']['rr'] == 2.78652
    key = 'fields.entry_scenario.band_blocker_basis.zone_high'
    reg = next(r for r in stock['numeric_registry'] if r['field_path'] == key)
    assert reg['semantic_type'] == 'chart_barrier_zone_price'
    reg['prose_allowed'] = False
    reduced = msg._entry_scenario_row(SimpleNamespace(ticker=ticker, market=market), SimpleNamespace(source_stock=source),
                                      assessment, fixture.SESSION)
    assert not any(ref.endswith(key) for ref in reduced.numeric_registry_keys)
    assert '중간 구조 역할 미확정 (일봉' not in reduced.text


def test_price_wording_preserves_priority_and_distinguishes_technical_state_and_change():
    def action(stance, scenario, quality='CAUTION', relation='ABOVE', confirmation=None):
        assessment = msg.EntryAssessment(quality=quality, reason_code='', location='', note='', scenario=scenario,
                                         next_confirmation=confirmation)
        return msg.final_entry_action(dict(new_buyer=stance, reason_class='VALUATION_NEUTRAL',
                                    timing_context=dict(relation=relation)), {}, assessment)
    poor = dict(classification='poor_chase', rr2_intersection='EMPTY')
    overlap = dict(current_rr_reason='ACTIVE_RESISTANCE_OVERLAP', band_reason='INTERMEDIATE_ROLE_UNCONFIRMED')
    assert '현재가 기준 손익비 불리' in action('ATTRACTIVE', poor) and '지지·목표 구조 변화' in action('ATTRACTIVE', poor)
    inside = action('ATTRACTIVE', poor, relation='INSIDE', confirmation='선택 지지와 손익비 2배 가격 조건 재확인')
    assert '현재가 기준 손익비 불리' in inside and '손익비 2배 구간 없음' in inside
    assert '저항 중첩 해소' in action('ATTRACTIVE', overlap) and '지지 접근 가정의 중간 장벽' in action('ATTRACTIVE', overlap)
    assert action('WAIT', overlap).startswith('가치평가 매력 개선 대기 · 가격 관찰')
    assert action('AVOID', poor).startswith('신규 매수 회피 · 가격 관찰')
    assert '가격 관찰' not in action('AVOID', poor, 'BLOCKED')
    assert msg._technical_label(dict(state='ADVERSE', change='IMPROVING')) == '구조 약세 · 최근 회복'
