"""Focused tests for the reporting boundary; no finance or model calls."""
from copy import deepcopy

from app.services.investor_report_data import (
    build_report_document, project_financial_pairs, project_market_display,
    project_valuation_rows,
)


def _stock(*, new='WAIT', action='WAIT', chart='kr'):
    reference = ({'contract': 'kr-completed-chart-reference-display-v1', 'completed_row': {
        'availability': 'AVAILABLE', 'target_integrity': {'valid': True}}}
        if chart == 'kr' else {'state': 'DENIED_TARGET_ROW_INTEGRITY'})
    return {'message_id': 'A', 'text': '원래 수락본 <raw> 0.003586', 'NO_SEND': True,
        'summary_row': {'ticker': 'A', 'status': 'COMPLETE', 'overall': 'BUY', 'holder': 'HOLD',
            'economic': new, 'action_class': action, 'action': '가격 조건 확인',
            'chart_reference': reference, 'rr': '0.01배 미만', 'valuation_metrics': [],
            'preopen': {'market': 'kr', 'currency': 'KRW', 'close': 100, 'close_session': '2026-12-11',
                'support': {'low': 90, 'high': 95, 'timeframe': 'weekly'},
                'current_scenario': {'stop': 80, 'target': 100.07172, 'rr': 0.003586},
                'security': {'company_name': 'A회사'}}}}


def _summary():
    return {'message_id': 'SUMMARY_KR', 'text': '요약 원문', 'NO_SEND': True,
        'summary_binding': {'market': 'kr', 'completed': '2026-12-11', 'generation': 'g',
            'regular_context': {'stocks': {'A': {'valuation_state': {'state': 'SUPPORTIVE'}}},
            'rows': []}}}


def test_five_axes_are_independent_and_tiny_rr_survives():
    source = [_summary(), _stock(new='ATTRACTIVE', action='WAIT')]
    before = deepcopy(source)
    document = build_report_document(source)
    stock = document['stocks'][0]
    assert stock['axes'] == {'overall': 'BUY', 'valuation': 'SUPPORTIVE',
        'new_buyer': 'ATTRACTIVE', 'entry': 'WAIT', 'holder': 'HOLD'}
    assert stock['prices']['rr'] == 0.003586
    assert stock['prices']['rr_text'] == '0.01배 미만'
    assert source == before
    assert document['original_messages'][1]['text'] == before[1]['text']


def test_valid_kr_chart_and_restricted_us_close_remain_distinct():
    kr = build_report_document([_stock()])['stocks'][0]
    restricted = build_report_document([_stock(chart='us')])['stocks'][0]
    assert kr['prices']['chart_available'] is True
    assert restricted['prices']['current'] == 100
    assert restricted['prices']['chart_available'] is False


def test_research_report_row_preserves_decisions_without_summary():
    message = _stock()
    message['report_row'] = message.pop('summary_row')
    message['report_detail'] = {'valuation_state': 'BURDENSOME',
        'holder_reason': '보유 이유', 'sections': [{'section': 'business', 'row_id': 'r', 'text': '사업 원문'}]}
    result = build_report_document([message], report_context={'kind': 'research', 'market': 'kr'})
    assert result['stocks'][0]['axes']['valuation'] == 'BURDENSOME'
    assert result['stocks'][0]['sections'][0]['text'] == '사업 원문'
    assert result['stocks'][0]['reasons']['holder_reason']['text'] == '보유 이유'


def test_preopen_reuses_regular_decision_but_keeps_live_observation_date():
    message = {'message_id': 'A', 'text': '장전 원문', 'NO_SEND': True}
    regular = [_summary(), _stock()]
    market_message = {'message_id': 'MARKET_KR', 'text': '장전 시장', 'report_opening_market': {
        'selected_rows': [{'series': 'USDKRW', 'value': 1400, 'unit': 'KRW',
            'observed_date': '2026-12-14', 'source_ref': 'opening-fx', 'report_observation_state': 'DATED'}],
        'conflicts': []}}
    result = build_report_document([message, market_message], report_context={'kind': 'preopen', 'market': 'kr',
        'opening_session': '2026-12-14', 'regular_messages': regular,
        'opening_sources': {'market': [{'series': 'USDKRW', 'value': 1400, 'unit': 'KRW',
            'observed_date': '2026-12-14', 'source_ref': 'opening-fx'}]}})
    assert result['completed'] == '2026-12-11'
    assert result['opening_session'] == '2026-12-14'
    assert result['stocks'][0]['decision_basis_session'] == '2026-12-11'
    assert result['market_data']['fx'][0]['observed_date'] == '2026-12-14'
    assert result['original_messages'][0] == {'message_id': 'A', 'text': '장전 원문'}
    assert result['regular_original_messages'][1]['text'] == regular[1]['text']


def _eps(role, value, *, unit='KRW/shares', filing='filing-1', metric='basic_eps', ref=None):
    start, end = ('2026-07-01', '2026-09-30') if role == 'current' else ('2025-07-01', '2025-09-30')
    return {'ref_id': ref or role, 'kind': 'REPORTED_EPS_CONTEXT_ONLY', 'observation': {
        'value': value, 'unit': unit, 'source_document_id': filing, 'metric': metric,
        'role': role, 'statement_basis': 'CFS', 'period_type': 'QUARTER',
        'period_start': start, 'period_end': end, 'subject_class': 'ORDINARY', 'profit_scope': 'TOTAL'}}


def test_eps_pair_preserves_basic_basis_zero_and_reported_periods():
    core = {'economic_context': {'observations': [_eps('current', 0), _eps('prior', 2)]}}
    pairs = project_financial_pairs(core)
    assert len(pairs) == 1
    pair = pairs[0]
    assert pair['label'] == '기본 EPS'
    assert pair['current']['value'] == 0
    assert pair['previous']['value'] == 2
    assert pair['unit'] == 'KRW/shares'
    assert pair['change_pct'] is None
    assert pair['current']['period']['start'] == '2026-07-01'


def test_eps_different_filing_or_unit_never_pairs():
    assert project_financial_pairs({'economic_context': {'observations': [
        _eps('current', 3), _eps('prior', 2, filing='older-filing')]}}) == []
    assert project_financial_pairs({'economic_context': {'observations': [
        _eps('current', 3), _eps('prior', 2, unit='USD/shares')]}}) == []


def test_ambiguous_eps_pair_is_omitted_without_arbitrary_selection():
    assert project_financial_pairs({'economic_context': {'observations': [
        _eps('current', 3), _eps('current', 4, ref='duplicate'), _eps('prior', 2)]}}) == []


def test_reference_only_provider_multiple_keeps_original_caution():
    reason = {'valuation_lines': [{'text': 'PBR: 0.38배 · 참조 전용 · 공시 비양수 자본으로 판단에서 제외'}]}
    projection = project_valuation_rows({'valuation_metrics': []}, reason)
    assert projection[1]['reference_only'] is True
    assert projection[1]['eligible'] is False
    assert projection[1]['value'] is None  # no numeric extraction from text
    assert '비양수 자본' in projection[1]['display']


def test_existing_fper_receipt_used_without_dividing_price_by_eps():
    forward = {'kis': {'current_fper': {'allowed_roles': ['VALUATION'], 'display_value': '3.14',
        'value': '3.138965', 'basis': 'OWNER_BASIS', 'session': '2026-12-11'}}}
    row = project_valuation_rows({}, {}, forward=forward)[2]
    assert row['value'] == 3.138965
    assert row['display'] == '3.14배'
    assert row['eligible'] is True


def test_selected_market_binding_dates_and_unavailable_changes_preserved():
    source = {'fact_catalog': [{'fact_id': 'fx', 'as_of_date': '2026-12-10', 'source': 'ecos',
        'fields': {'series_code': 'USDKRW', 'value': 1321, 'change_pct': 999}}]}
    display = {'items': [{'block_id': 'fx', 'label': '원/달러', 'status': 'AVAILABLE', 'text': '원문',
        'fact_ids': ['fx'], 'bindings': [{'fact_id': 'fx', 'field_path': 'fields.value', 'value': 1321, 'unit': 'KRW'}]}]}
    row = project_market_display(display, source)['fx'][0]
    assert row['observed_date'] == '2026-12-10'
    assert row['change_pct'] is None  # an unselected source field is not shown
    assert row['value'] == 1321


def test_auxiliary_universe_is_only_copied_from_source_scope_or_venue():
    facts = [
        {'fact_id': 'large', 'fields': {'sector': '대형주', 'market_scope': 'KOSPI'}},
        {'fact_id': 'top100', 'fields': {'sector': 'KOSDAQ 100', 'venue': 'KOSDAQ'}},
        {'fact_id': 'unscoped', 'fields': {'sector': 'KOSPI처럼 보이는 이름'}},
        {'fact_id': 'style', 'fields': {'label': '동일가중', 'market_scope': 'US'}},
    ]
    items = [dict(block_id='sector_auxiliary', status='AVAILABLE', bindings=[
        dict(fact_id=ref, field_path='fields.return_pct', value=value, unit='pct')
        for ref, value in [('large', -5.62), ('top100', -4.64), ('unscoped', 1)]]),
        dict(block_id='style', status='AVAILABLE', fact_ids=['style'], bindings=[
            dict(fact_id='style', field_path='fields.return_pct', value=0.14, unit='pct')])]
    source, display = {'fact_catalog': facts}, {'items': items}
    before = deepcopy((source, display))
    result = project_market_display(display, source)['auxiliary']
    assert [row['universe'] for row in result] == ['KOSPI', 'KOSDAQ', None, 'US']
    assert [row['change_pct'] for row in result] == [-5.62, -4.64, 1, 0.14]
    assert (source, display) == before


def test_selected_sector_order_and_relative_negative_winners_preserved():
    facts = [{'fact_id': key, 'as_of_date': '2026-12-11', 'fields': {'sector': key}}
             for key in ('A','B','C')]
    item = {'block_id': 'sectors', 'label': 'KOSPI 상대 강세 TOP3', 'status': 'AVAILABLE',
        'proof': {'venue': 'KOSPI'}, 'bindings': [
            {'fact_id': key, 'field_path': 'fields.return_pct', 'value': value, 'unit': 'pct'}
            for key, value in [('C',-.1),('A',-.2),('B',-.3)]]}
    projection = project_market_display({'items': [item]}, {'fact_catalog': facts})
    assert [x['label'] for x in projection['sectors'][0]['top']] == ['C','A','B']
    assert projection['sectors'][0]['top'][0]['change_pct'] == -.1
    assert projection['sectors'][0]['bottom'] == []


def test_confirmed_opening_assessment_is_separate_from_regular_price_and_action():
    opening = {'message_id': 'A', 'text': '승인된 장전 표시', 'report_opening': {
        'state': '장전 가격 확인', 'action': '기존 조건 확인', 'review': 'CONFIRMED',
        'confirmed': True, 'value': 102.5, 'currency': 'KRW',
        'observed_at': '2026-12-14T08:10:00+09:00', 'synthetic_price': False,
        'reference_rr': 1.4, 'rr_label': '1.40배', 'base_session': '2026-12-11',
        'opening_session': '2026-12-14', 'base_is_current': True,
    }}
    document = build_report_document([opening], report_context={'kind': 'preopen', 'market': 'kr',
        'regular_messages': [_summary(), _stock()], 'NO_SEND': True})
    stock = document['stocks'][0]
    assert stock['prices']['current'] == 100
    assert stock['axes']['entry'] == 'WAIT'
    assert stock['opening_observation']['value'] == 102.5
    assert stock['opening_observation']['rr_label'] == '1.40배'
    assert stock['opening_observation']['observed_at'] == '2026-12-14T08:10:00+09:00'
    assert document['NO_SEND'] is True


def test_raw_quotes_and_prices_never_become_confirmed_opening_observations():
    opening = {'message_id': 'A', 'text': '기존 장전 원문'}
    result = build_report_document([opening], report_context={'kind': 'preopen',
        'regular_messages': [_summary(), _stock()], 'opening_sources': {
            'quotes': {'A': {'value': 999, 'confirmed': True}},
            'prices': {'A': {'value': 999, 'confirmed': True}}}})
    assert result['stocks'][0]['opening_observation'] is None
    assert result['stocks'][0]['opening_assessment'] is None
    assert result['NO_SEND'] is None  # absence is not evidence of sending
    assert result['original_messages'][0]['text'] == opening['text']


def test_unconfirmed_assessment_does_not_show_its_unqualified_value():
    opening = {'message_id': 'A', 'text': '장전 현재가 미확인', 'report_opening': {
        'confirmed': False, 'value': 999, 'state': '자료 부족', 'action': '기존 조건 점검'}}
    result = build_report_document([opening], report_context={'kind': 'preopen',
        'regular_messages': [_summary(), _stock()]})
    stock = result['stocks'][0]
    assert stock['opening_observation'] is None
    assert stock['opening_assessment']['value'] is None
    assert stock['opening_assessment']['action'] == '기존 조건 점검'


def test_preopen_roster_includes_missing_base_subject_without_old_extra_subjects():
    missing = {'message_id': 'B', 'text': '본 분석 미확보',
        'report_row': {'ticker': 'B', 'status': 'NO_BASE_ANALYSIS'},
        'report_opening': {'confirmed': False, 'state': '본 분석 미완료·제한', 'action': '분석 자료 확보 후 판단'}}
    result = build_report_document([missing], report_context={'kind': 'preopen',
        'regular_messages': [_summary(), _stock()], 'base_status': 'PARTIAL'})
    assert [stock['ticker'] for stock in result['stocks']] == ['B']
    assert result['stocks'][0]['status'] == 'NO_BASE_ANALYSIS'
    assert result['stocks'][0]['axes']['entry'] == 'UNKNOWN'
    assert result['base_status'] == 'PARTIAL'


def test_old_preopen_export_missing_structured_subject_remains_explicit():
    original = {'message_id': 'NEW', 'text': '신규 종목 자료 제한 원문'}
    result = build_report_document([original], report_context={'kind': 'preopen',
        'regular_messages': [_summary(), _stock()], 'base_status': 'UNKNOWN'})
    assert result['stocks'] == []
    assert result['missing_subjects'] == ['NEW']
    assert result['original_messages'][0] == original


def test_preopen_capture_objects_are_not_copied_into_user_report():
    import json
    class Capture:
        pass
    result = build_report_document([{'message_id': 'A', 'text': '장전'}], report_context={
        'kind': 'preopen', 'regular_messages': [_summary(), _stock()],
        'opening_sources': {'quotes': {'A': Capture()}, 'capture': Capture(),
            'coverage': [{'ticker': 'A', 'topic': 'quote', 'status': 'PARTIAL', 'capture': Capture()}]}})
    json.dumps(result, ensure_ascii=False)
    assert 'opening_sources' not in result
    assert result['opening_coverage'] == [{'ticker': 'A', 'topic': 'quote', 'status': 'PARTIAL'}]


def test_opening_missing_base_state_does_not_inherit_an_old_complete_row():
    opening = {'message_id': 'A', 'text': '이번 기준본 제한',
        'report_row': {'ticker': 'A', 'status': 'UNKNOWN_LIMIT'},
        'report_opening': {'confirmed': False, 'state': '본 분석 미완료·제한'}}
    result = build_report_document([opening], report_context={'kind': 'preopen',
        'regular_messages': [_summary(), _stock()]})
    assert result['stocks'][0]['status'] == 'UNKNOWN_LIMIT'
    assert result['stocks'][0]['axes']['entry'] == 'UNKNOWN'
    assert result['stocks'][0]['financial_pairs'] == []


def test_native_row_count_difference_does_not_invent_in_progress_warning():
    message = _stock()
    message['summary_row']['source_quality'] = {'technical': {'periods': [{
        'timeframe': 'monthly', 'usable_indicator_count': 31, 'indicator_count': 38,
        'completed_row_count': 20, 'calculation_row_count': 21}]}}
    result = build_report_document([message])
    limits = result['stocks'][0]['limitations']
    assert any('31/38' in text for text in limits)
    assert not any('진행 중' in text for text in limits)


def test_raw_opening_market_rows_are_ignored_without_display_owner_capture():
    regular_market = {'message_id': 'MARKET_KR', 'text': '정규 원문', 'preopen_market': [{
        'series': 'USDKRW', 'value': 1321, 'unit': 'KRW', 'observed_date': '2026-12-10'}]}
    result = build_report_document([{'message_id': 'MARKET_KR', 'text': '장전 시장 원문'}],
        report_context={'kind': 'preopen', 'regular_messages': [regular_market], 'opening_sources': {
            'market': [{'series': 'USDKRW', 'value': 9999, 'observed_date': '2099-01-01'}]}})
    assert result['market_data']['fx'][0]['value'] == 1321
    assert result['market_data']['fx'][0]['observed_date'] == '2026-12-10'
    assert result['market_data']['opening_capture_status'] == 'METADATA_NOT_INCLUDED'
    assert any('구조화 자료 미포함' in text for text in result['market_data']['notes'])


def test_opening_market_conflict_suppresses_ambiguous_base_metric():
    regular_market = {'message_id': 'MARKET_KR', 'text': '정규', 'preopen_market': [{
        'series': 'USDKRW', 'value': 1321, 'unit': 'KRW', 'observed_date': '2026-12-10'}]}
    opening = {'message_id': 'MARKET_KR', 'text': '기준 상충', 'report_opening_market': {
        'selected_rows': [], 'conflicts': [{'series': 'USDKRW', 'fields': ['currency']}]}}
    result = build_report_document([opening], report_context={'kind': 'preopen', 'regular_messages': [regular_market]})
    assert result['market_data']['fx'] == []
    assert any('상충' in row['text'] for row in result['market_data']['unavailable'])
