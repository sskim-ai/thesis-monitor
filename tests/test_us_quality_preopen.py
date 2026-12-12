"""Retained US/KR opening regressions without collecting or accepting data."""
import asyncio
from copy import deepcopy
from datetime import date, datetime
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.investor_display import AXIS_LABELS, DISPLAY_REVISION
from app.services.market_session import NEW_YORK
from app.services.preopen_briefing import PREOPEN_COMPACT_V2, PREOPEN_COMPACT_V3, preopen_window, render_briefing
from app.services.preopen_sources import _incremental, _sec_filings


FIXTURE = json.loads((Path(__file__).parent / 'fixtures/us_quality_preopen_market_20261212.json').read_text())


@pytest.mark.parametrize('case', FIXTURE['sec_submissions'], ids=lambda case: case['ticker'])
def test_retained_sec_submissions_have_no_false_document_gap(case):
    payload, coverage = deepcopy(case['payload']), case['coverage']
    before = deepcopy(payload)
    candidates, gap, unsupported = _sec_filings(payload, str(payload['cik']).zfill(10),
        first=date.fromisoformat(coverage['queried_from']), today=date(2026, 12, 11))
    assert not gap
    assert not _incremental(candidates + unsupported,
        lower=datetime.fromisoformat(coverage['prior_query_at']), base_cutoff=None, previous=(),
        checked=datetime.fromisoformat(coverage['received_at']), zone=NEW_YORK)
    assert payload == before


def submission(form='4', document='xslF345X06/form4.xml', accession='0000905148-26-005258'):
    return dict(cik='1234', filings=dict(recent=dict(form=[form], accessionNumber=[accession],
        primaryDocument=[document], filingDate=['2026-12-11'],
        acceptanceDateTime=['2026-12-11T13:00:00Z'], items=['2.02']), files=[]))


def parse(payload):
    return _sec_filings(payload, '0000001234', first=date(2026, 12, 10), today=date(2026, 12, 11))


def test_new_outside_scope_form_keeps_its_existing_incremental_warning_path():
    candidates, gap, unsupported = parse(submission())
    assert candidates == [] and not gap
    current = _incremental(unsupported, lower=datetime.fromisoformat('2026-12-10T23:10:04+00:00'),
        base_cutoff=None, previous=(), checked=datetime.fromisoformat('2026-12-11T13:30:00+00:00'),
        zone=NEW_YORK)
    assert len(current) == 1 and current[0]['title'] == '4'
    assert current[0]['url'] is None and current[0]['incremental'] == 'CONFIRMED'


@pytest.mark.parametrize('form,document,accession', [
    ('10-Q', 'xsl/report.htm', '0000905148-26-005258'),
    ('8-K', '../report.htm', '0000905148-26-005258'),
    ('10-K', 'https://other.invalid/report.htm', '0000905148-26-005258'),
    ('4', 'xslF345X06/form4.xml', 'invalid-accession'),
])
def test_reviewed_documents_and_all_accessions_keep_their_identity_boundary(form, document, accession):
    candidates, gap, unsupported = parse(submission(form, document, accession))
    assert gap and candidates == unsupported == []


def test_reviewed_primary_document_remains_linked():
    candidates, gap, unsupported = parse(submission('8-K', 'report.htm'))
    assert not gap and not unsupported
    event, = candidates
    assert event['url'].endswith('/1234/000090514826005258/report.htm')
    assert event['material'] is True


def retained_view(market):
    binding = deepcopy(FIXTURE[market + '_summary'])
    rows = binding['rows']
    at = datetime.fromisoformat('2026-12-11T08:30:26-05:00' if market == 'us'
                                else '2026-12-11T07:30:00+09:00')
    messages = [dict(message_id='MARKET_' + market.upper(), text='보존 시장 판단'),
                dict(message_id='SUMMARY_' + market.upper(), text='보존 요약', summary_binding=binding)]
    base = SimpleNamespace(status='COMPLETE', expected_cycle_status='COMPLETE', selected_status='COMPLETE',
        selected_kind='REGULAR', session=date(2026, 12, 10), cutoff=None, is_current=True,
        generation_id='retained-preopen-fixture', source_generation_id='retained-source-fixture',
        rows=rows, messages=messages)
    sources = dict(market=[], events={}, coverage=[])
    return at, base, sources


def render(market, base, sources, at, *, version=PREOPEN_COMPACT_V3, revision=DISPLAY_REVISION):
    return render_briefing(market, preopen_window(market, at), base, sources, at,
        presentation_version=version, display_revision=revision)


def test_retained_avoid_reasons_are_lossless_distinct_and_keep_material_risk():
    at, base, sources = retained_view('us')
    before = deepcopy((base.rows, base.messages, sources))
    summary = render('us', base, sources, at)[1]['text']
    context = base.messages[1]['summary_binding']['regular_context']['stocks']
    for ticker in ('CPNG', 'TSLA', 'WULF'):
        reason = context[ticker]['economic_reason']['text']
        assert reason in summary
        line = next(line for line in summary.splitlines() if reason in line)
        assert line.startswith('신규 회피 · ')
        assert '기존 중대 위험' in line
        assert all(context[other]['economic_reason']['text'] not in line
                   for other in ('CPNG', 'TSLA', 'WULF') if other != ticker)
    assert context['MU']['economic_reason']['text'] in summary
    assert (base.rows, base.messages, sources) == before


def test_bound_business_risk_and_economic_reason_survive_together():
    at, base, sources = retained_view('us')
    row = base.rows[0]
    row['price_review']['business'] = dict(assessment='CURRENT_MATERIAL', reason='별도 현재 사업 위험 원문.')
    summary = render('us', base, sources, at)[1]['text']
    reason = base.messages[1]['summary_binding']['regular_context']['stocks'][row['ticker']]['economic_reason']['text']
    line = next(line for line in summary.splitlines() if reason in line)
    assert '별도 현재 사업 위험 원문.' in line and '기존 중대 위험' in line


@pytest.mark.parametrize('bad_reason', [None, {'text': '연결되지 않은 문장', 'path': 'path', 'refs': []}])
def test_missing_or_unbound_avoid_reason_keeps_legacy_fallback(bad_reason):
    at, base, sources = retained_view('us')
    for context in base.messages[1]['summary_binding']['regular_context']['stocks'].values():
        context['economic_reason'] = bad_reason
    summary = render('us', base, sources, at)[1]['text']
    assert '기존 중대 위험' in summary and '연결되지 않은 문장' not in summary


@pytest.mark.parametrize('market', ['us', 'kr'])
def test_shared_axis_titles_apply_only_to_new_opening_views(market):
    at, base, sources = retained_view(market)
    before = deepcopy((base.rows, base.messages, sources))
    modern = render(market, base, sources, at)
    legacy = render(market, base, sources, at, revision=None)
    row = base.rows[0]
    assert f"{AXIS_LABELS['overall']} {row['overall']}" in modern[2]['text']
    assert f"{AXIS_LABELS['new_buyer']} {row['economic']}" in modern[2]['text']
    assert f"{AXIS_LABELS['holder']} {row['holder']}" in modern[2]['text']
    assert f"종합 {row['overall']} / 신규 {row['economic']} / 보유 {row['holder']}" in legacy[2]['text']
    assert all(message['display_revision'] == DISPLAY_REVISION for message in modern)
    assert all('display_revision' not in message for message in legacy)
    assert '장전 현재가 미확인 · 기존 가격 조건 충족 여부 미확인' in modern[2]['text']
    assert (base.rows, base.messages, sources) == before


def test_old_v2_v3_keep_previous_avoid_summary_and_new_revision_does_not_reinterpret_them():
    at, base, sources = retained_view('us')
    reason = base.messages[1]['summary_binding']['regular_context']['stocks']['CPNG']['economic_reason']['text']
    for version in (PREOPEN_COMPACT_V2, PREOPEN_COMPACT_V3):
        messages = render('us', base, sources, at, version=version, revision=None)
        assert reason not in messages[1]['text']
        assert all('display_revision' not in message for message in messages)
    with pytest.raises(ValueError, match='preopen_display_revision'):
        render('us', base, sources, at, version=PREOPEN_COMPACT_V2)


def test_attractive_and_wait_actions_are_unchanged_by_the_avoid_reason_fix():
    at, base, sources = retained_view('us')
    row = next(row for row in base.rows if row['ticker'] == 'MU')
    base.rows[:] = [row]
    for economic in ('WAIT', 'ATTRACTIVE'):
        row['economic'] = economic
        old = render('us', base, sources, at, revision=None)[1]['text']
        new = render('us', base, sources, at)[1]['text']
        assert old == new


def test_new_scheduled_opening_records_revision_and_reuses_frozen_duplicate(tmp_path, monkeypatch):
    from app.jobs import preopen_briefing as job
    from test_preopen_briefing import _terminal

    run_roots = {'us': tmp_path / 'us', 'kr': tmp_path / 'kr'}
    cycle, _ = _terminal(run_roots['us'], monkeypatch, completed='2026-11-23', partial=False)
    original = (cycle / 'terminal.json').read_bytes()
    calls = []

    async def retained_only(_market, *, enable_network, **_):
        calls.append(enable_network)
        return dict(market=[], events={}, coverage=[])

    monkeypatch.setattr(job, 'collect_preopen_sources', retained_only)
    args = dict(run_roots=run_roots, preview_root=tmp_path / 'preview', collect=False,
                clock=lambda: datetime.fromisoformat('2026-11-24T08:30:00-05:00'))
    first = asyncio.run(job.run_preopen('us', **args))
    path = Path(first['preview_path'])
    frozen = path.read_bytes()
    view = json.loads(frozen)
    assert view['metadata']['display_revision'] == DISPLAY_REVISION
    assert all(message['display_revision'] == DISPLAY_REVISION for message in view['messages'])
    assert asyncio.run(job.run_preopen('us', **args))['duplicate'] is True
    assert path.read_bytes() == frozen and (cycle / 'terminal.json').read_bytes() == original
    assert calls == [False]
