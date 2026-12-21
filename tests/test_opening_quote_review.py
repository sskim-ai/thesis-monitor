from copy import deepcopy

import pytest

from app.services.investor_report_data import build_report_document
from app.services.preopen_briefing import _quote_from_capture
from app.services.preopen_collection_report import opening_quote_scope, opening_quote_scope_note
from tests.test_preopen_retained_kis import example, attach, base_fixture


@pytest.mark.parametrize('field', ['ticker','observed_at','received_at','tr_id','evidence_class'])
def test_retained_quote_cannot_cross_capture_scope(tmp_path,field):
    root = tmp_path.resolve()
    pin, _ = example(root)
    sources = attach(root, root/'output', pin)
    rows = deepcopy(sources['coverage'])
    assert _quote_from_capture(sources, rows, 'EXAMPLE')['observation_only'] is True
    next(row for row in rows if row['topic']=='quotes')[field]='different'
    assert _quote_from_capture(sources, rows, 'EXAMPLE') is None


def test_investor_document_preserves_request_without_promoting_a_price():
    rows = [dict(topic='quotes',provider='premarket',status='NOT_QUERIED',reason='ELIGIBLE_SOURCE_UNVERIFIED'),
            dict(topic='quotes',provider='kis',ticker='EXAMPLE',status='UNAVAILABLE',
                 queried_at='2026-12-01T08:30:15-05:00',reason='TIMEOUT',credential='not-for-report')]
    original = deepcopy(rows)
    doc = build_report_document(base_fixture().messages,
        report_context=dict(kind='preopen',market='us',opening_sources=dict(coverage=rows)))
    shown = doc['opening_coverage']
    assert opening_quote_scope(shown)==opening_quote_scope(rows)=='REQUESTED'
    assert opening_quote_scope_note(shown) is None
    assert 'credential' not in shown[-1] and rows == original


def test_summary_brief_and_html_count_only_current_quote_subjects():
    from app.services import preopen_briefing as briefing
    from app.services.investor_report_brief import _opening_actions
    from app.services.investor_report_html import _market_section
    from tests.test_batch4_render_compact import AT, fixture
    base, sources = fixture()
    skipped = dict(topic='quotes', provider='premarket', status='NOT_QUERIED',
                   reason='ELIGIBLE_SOURCE_UNVERIFIED')
    timeout = dict(topic='quotes', provider='kis', ticker='AAA', queried_at=AT.isoformat(),
                   status='UNAVAILABLE', reason='TIMEOUT')
    rows = [skipped, timeout, dict(timeout), dict(timeout, ticker='REMOVED')]
    sources['coverage'].extend(rows)
    before = deepcopy(sources)
    messages = briefing.render_briefing('us', briefing.preopen_window('us', AT), base, sources, AT,
        presentation_version=briefing.PREOPEN_COMPACT_V3)
    summary = next(r['text'] for r in messages if r['message_id']=='SUMMARY_US')
    report = build_report_document(messages, report_context=dict(market='us', kind='preopen',
        regular_messages=base.messages, opening_sources=dict(coverage=rows)))
    for text in (summary, _opening_actions(report), _market_section(report)):
        assert '장전 주식 시세 요청 1/1종목 · 요청 오류 1종목' in text
        assert '자동 요청 미실행' not in text
    assert '장전 실제 가격 미확보' in summary and sources == before
    assert not any(stock.get('opening_observation') for stock in report['stocks'])


def test_partial_outcomes_and_retained_or_unsent_rows_are_separate():
    from app.services.preopen_collection_report import opening_quote_report_line
    def item(ticker, status, **kwargs):
        return dict(topic='quotes', provider='kis', ticker=ticker, queried_at='2026-12-21T08:03:01+09:00',
                    status=status, **kwargs)
    rows = [item('A','NO_TRADE'), item('B','UNAVAILABLE',reason='WRONG_SESSION'),
            item('C','OBSERVED',reason='RETAINED_TRADE'), item('D','NOT_QUERIED'),
            item('E','FAILED',http_capture=dict(status='NO_REQUEST')),
            item('F','DENIED'), item('G','OBSERVED',evidence_class='SYNTHETIC_CONTRACT_FIXTURE'),
            dict(item('H','OBSERVED'),queried_at='not-a-date')]
    expected = '장전 주식 시세 요청 3/8종목 · 무체결 1종목 · 시각·세션 제한 1종목 · 요청 오류 1종목'
    doc = build_report_document(base_fixture().messages, report_context=dict(
        kind='preopen', market='kr', opening_sources=dict(coverage=rows)))
    for records in (rows, doc['opening_coverage']):
        assert opening_quote_report_line(records, list('ABCDEFGH')) == expected
    assert 'not-a-date' not in str(doc['opening_coverage'])
    assert opening_quote_report_line([], ['A']) is None
