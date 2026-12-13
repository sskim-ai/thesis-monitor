"""Focused delivery-presentation and preserved-source boundaries."""
from copy import deepcopy
import json

import pytest

from app.services.investor_report import (
    prepare_report_bundle, verify_report_bundle, write_report_bundle,
)
from app.services.investor_report_brief import render_telegram_brief
from app.services.unified_snapshot_contract import digest


def document():
    return {
        'version': 'investor-report-v1', 'market': 'kr', 'kind': 'regular',
        'completed': '2026-12-11', 'generation': 'fixture-generation',
        'market_data': {
            'regime_label': '시장 전반 위험 회피',
            'indices': [dict(label='KOSPI', value=5000, change_pct=-2, unit='index')],
            'sectors': [dict(universe='KOSPI', top=[dict(label='방어 업종', change_pct=-.2)],
                            bottom=[dict(label='약세 업종', change_pct=-3)])],
            'fx': [dict(label='원/달러', value=1300, unit='KRW', change_pct=.1,
                        observed_date='2026-12-10')],
            'night_futures': [dict(label='코스피200 계약', value=700, unit='points', change_pct=-1,
                observed_date='2026-12-11', session_start_at='2026-12-10T18:00:00+09:00',
                session_end_at='2026-12-11T06:00:00+09:00',
                comparison_note='동일 계약 직전 야간 종가 대비')],
        },
        'stocks': [dict(ticker='000001', name='표본기업',
            axes=dict(overall='BUY', valuation='SUPPORTIVE', new_buyer='ATTRACTIVE', entry='WAIT', holder='HOLD'))],
        'counts': dict(entry={'WAIT': 1}, new_buyer={'ATTRACTIVE': 1}),
        'original_messages': [], 'NO_SEND': True,
    }


def stub_renderers(monkeypatch, payload=None):
    import app.services.investor_report_data as data
    import app.services.investor_report_html as html
    value = payload or document()
    monkeypatch.setattr(data, 'build_report_document', lambda messages, report_context=None: deepcopy(value))
    monkeypatch.setattr(html, 'render_report_html', lambda doc: '<!doctype html><html lang="ko">표본</html>')


def test_brief_retains_numbers_dates_comparison_and_distinct_entry_axis():
    value = document(); before = deepcopy(value)
    text = render_telegram_brief(value)
    assert '5,000.00 | -2.00%' in text
    assert 'TOP3\n방어 업종 -0.20%' in text  # Relative strength is still negative.
    assert 'BOTTOM3\n약세 업종 -3.00%' in text
    assert '원/달러 1,300.00원 | +0.10% (2026-12-10)' in text
    assert '[국내 야간선물]' not in text
    assert '2026-12-10 18:00–2026-12-11 06:00' not in text
    assert '경제적 매력 · 표본기업' in text
    assert '신규 검토 0 · 조건부 0 · 대기 1 · 회피 0' in text
    assert value == before


def test_missing_data_is_not_zero_and_preopen_base_not_today():
    value = document()
    value.update(kind='preopen', opening_session='2026-12-14')
    value['market_data']['fx'][0]['change_pct'] = None
    value['market_data']['night_futures'] = []
    text = render_telegram_brief(value)
    assert '개장일 2026-12-14 · 정규 판단 기준 2026-12-11' in text
    assert '비교 자료 미확보 (2026-12-10)' in text
    assert '적격 야간선물 자료 미확보' in text
    assert '기준 정규 분석 재사용' in text


def test_preopen_current_futures_and_saved_sector_basis_stay_distinct():
    value = document()
    value.update(kind='preopen', market='us', opening_session='2026-12-14')
    value['market_data']['opening_futures'] = [dict(label='확인된 선물 계약', series='TEST_US_FUT', value=6000,
        unit='points', market='us', scope='OPENING_SELECTED_OBSERVATION', report_observation_state='CURRENT_FIXED_CONTRACT_TRADE', change_pct=None, observation_timestamp='2026-12-14T08:35:00-05:00')]
    text = render_telegram_brief(value)
    assert '[업종 상대 강세·약세 | 정규 보존]' in text
    assert '[국내 야간선물]' not in text and '[미국 장전 선물]' in text
    assert '6,000.00pt | 비교 자료 미확보 · 2026-12-14T08:35:00-05:00' in text


def test_bundle_new_artifacts_do_not_change_originals_and_reentry_is_exact(tmp_path, monkeypatch):
    stub_renderers(monkeypatch)
    messages = [dict(message_id='SYNTH', text='원문 <그대로> & 0.003586', NO_SEND=True)]
    before = deepcopy(messages)
    receipt = write_report_bundle(tmp_path/'new', messages)
    assert messages == before
    assert receipt['source_messages_sha256'] == digest(messages)
    assert receipt['delivery_items'] == [
        {'kind': 'text', 'file_role': 'brief'},
        {'kind': 'document', 'file_role': 'html', 'mime_type': 'text/html'}]
    assert set(receipt['files']) == {'html','brief','data'}
    assert receipt['NO_SEND'] is True
    verify_report_bundle(tmp_path/'new', receipt, messages)
    stats = {p.name: p.stat().st_mtime_ns for p in (tmp_path/'new').iterdir()}
    assert write_report_bundle(tmp_path/'new', messages) == receipt
    assert stats == {p.name: p.stat().st_mtime_ns for p in (tmp_path/'new').iterdir()}


def test_bundle_conflict_keeps_existing_bytes_and_readback_detects_changes(tmp_path, monkeypatch):
    stub_renderers(monkeypatch)
    messages = [dict(message_id='SYNTH', text='saved', NO_SEND=True)]
    receipt = write_report_bundle(tmp_path/'report', messages)
    path = tmp_path/'report'/receipt['files']['brief']['path']
    path.write_text('changed', encoding='utf8')
    with pytest.raises(ValueError, match='investor_report_file_changed'):
        verify_report_bundle(tmp_path/'report', receipt, messages)
    with pytest.raises(ValueError, match='investor_report_existing_content_differs'):
        write_report_bundle(tmp_path/'report', messages)
    assert path.read_text() == 'changed'


def test_pure_bundle_composes_with_existing_qc_writer(monkeypatch):
    stub_renderers(monkeypatch)
    receipt, files = prepare_report_bundle([dict(message_id='SYNTH', text='saved')])
    assert json.loads(files['manifest.json']) == receipt
    assert all(isinstance(body, bytes) and body.decode('utf8') for body in files.values())


def test_report_filenames_cannot_escape_bundle(tmp_path, monkeypatch):
    value = document(); value['market'] = '../private'
    stub_renderers(monkeypatch, value)
    with pytest.raises(ValueError, match='investor_report_market_or_kind'):
        write_report_bundle(tmp_path/'report', [])
    assert not (tmp_path/'report').exists()
