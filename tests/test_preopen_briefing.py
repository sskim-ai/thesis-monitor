import asyncio
import json
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.jobs import preopen_briefing as job
from app.services import preopen_briefing as briefing
from app.services.monitoring_summary import summary_message
from app.services.research_no_send_run import PARTIAL, TERMINAL
from app.services.unified_run_artifacts import durable_json
from app.services.unified_snapshot_contract import digest


def _captured_quote(ticker, at):
    receipt = dict(receipt_sha256='a' * 64, receipt_path='source/receipt-' + 'a' * 64 + '.json')
    raw_sha = 'b' * 64
    quote = dict(security_id='sec:quote', market='us', currency='USD', adjustment_basis='unadjusted',
        share_basis_comparable=True, market_session='pre_market', observation_timestamp=at.isoformat(),
        retrieved_at=at.isoformat(), source='fixture', max_age_seconds=60, latency_seconds=1, value=90,
        receipt=receipt, raw_sha256=raw_sha)
    cover = dict(ticker=ticker, topic='quotes', provider='fixture', security_id='sec:quote', status='OBSERVED',
        http_receipts=[receipt], http_capture=dict(status='ATTEMPTED', attempts=[
            dict(**receipt, body_status='RETAINED', receipt_status='RETAINED', read_outcome='PARSED',
                 raw_sha256=raw_sha, received_at=at.isoformat())]))
    return quote, cover, receipt


@pytest.mark.parametrize('fault', [None, 'missing_receipt', 'raw_mismatch', 'failed_body', 'wrong_security'])
def test_normalized_quote_without_original_market_trade_does_not_render(fault):
    now = datetime.fromisoformat('2026-11-30T08:31:00-05:00')
    day = date(2026, 11, 27)
    stock = dict(ticker='SYN', status='COMPLETE', economic='ATTRACTIVE', preopen=dict(
        market='us', currency='USD', security_id='sec:quote', price_basis='adjusted_close', close=100,
        current_scenario=dict(stop_ref='saved', stop=95)))
    base_text = '직전 본 분석'
    base = SimpleNamespace(status='COMPLETE', session=day, cutoff=None, is_current=True, rows=[stock],
        messages=[dict(message_id='MARKET_US', text='기존 시장'),
                  dict(message_id='SUMMARY_US', text='기존 요약'), dict(message_id='SYN', text=base_text)])
    quote, coverage, receipt = _captured_quote('SYN', now)
    source_receipts = [] if fault == 'missing_receipt' else [receipt]
    if fault == 'raw_mismatch':
        quote['raw_sha256'] = 'c' * 64
    if fault == 'failed_body':
        coverage['http_capture']['attempts'][0]['body_status'] = 'BODY_WRITE_FAILED'
    if fault == 'wrong_security':
        coverage['security_id'] = 'sec:other'
    sources = dict(market=[], events={}, coverage=[coverage], quotes={'SYN': quote},
                   source_receipts=source_receipts)
    _, summary, detail = briefing.render_briefing(
        'us', briefing.preopen_window('us', now), base, sources, now)
    assert '장전 실제 가격 미확보' in summary['text']
    assert '장전 90 USD' not in detail['text']
    assert '기준 종가 대비' not in detail['text']
    assert '기존 무효화선 이하' not in detail['text']
    assert detail['base_content_sha256'] == digest(base_text)


@pytest.mark.parametrize('market,at,expected', [
    ('kr', '2026-11-30T07:30:00+09:00', ('2026-11-30', '2026-11-27', '07:45', '07:50')),
    ('kr', '2026-07-03T07:30:00+09:00', ('2026-07-03', '2026-07-02', '07:45', '07:50')),
    ('kr', '2026-11-29T07:30:00+09:00', None),
    ('kr', '2026-11-30T07:50:00+09:00', None),
    ('us', '2026-11-30T22:30:00+09:00', ('2026-11-30', '2026-11-27', '08:55', '09:00')),
    ('us', '2026-11-30T21:30:00+09:00', None),
    ('us', '2026-07-06T21:30:00+09:00', ('2026-07-06', '2026-07-02', '08:55', '09:00')),
    ('us', '2026-07-06T22:30:00+09:00', None),
    ('us', '2026-07-03T21:30:00+09:00', None),
    ('us', '2026-11-26T08:30:00-05:00', None),
])
def test_exchange_holidays_and_dst_candidates(market, at, expected):
    slot = briefing.preopen_window(market, datetime.fromisoformat(at))
    if expected is None:
        assert slot is None
    else:
        assert (str(slot.opening_session), str(slot.base_session),
                slot.collection_end.strftime('%H:%M'), slot.delivery_end.strftime('%H:%M')) == expected


def test_earlier_special_open_shortens_window(monkeypatch):
    monkeypatch.setattr(briefing, 'exchange_session_open',
                        lambda *_: datetime.fromisoformat('2026-11-30T08:52:00-05:00'))
    slot = briefing.preopen_window('us', datetime.fromisoformat('2026-11-30T08:30:00-05:00'))
    assert slot.delivery_end.strftime('%H:%M') == '08:52'
    assert slot.collection_end.strftime('%H:%M') == '08:47'
    assert briefing.preopen_window('us', datetime.fromisoformat('2026-11-30T08:52:00-05:00')) is None


def _terminal(root, monkeypatch, *, completed, partial):
    from app.services import production_message_renderer as renderer
    from app.services.vnext_execution_profile import SOL_HIGH_V1
    from tests.test_c44_renderer_replay import synthetic_renderer_case

    session, ticker, accepted, result, _ = synthetic_renderer_case('us')
    generation = f'local-us-{completed}-consumer'
    cutoff = f'{completed}T17:10:00-05:00'
    monkeypatch.setattr(renderer, 'stock_plan', lambda *_: accepted)
    # The accepted fixture retains its own identifiers while rendering. Only
    # the terminal fixture below supplies the synthetic regular run identity.
    detail = renderer.stock_message(session, ticker, result, execution_profile=SOL_HIGH_V1, include_summary=True)
    detail.update(generation_id=generation, NO_SEND=True)
    omitted = {'ZZZ': {'status': 'B2_UNISSUED_TIMEOUT'}} if partial else {}
    subjects = [ticker, *omitted]
    market = dict(message_id='MARKET_US', text='기존 시장 판단', generation_id=generation,
                  plan_sha256=digest('market'), NO_SEND=True)
    summary = summary_message(market='us', generation=generation, subjects=subjects,
                              messages=[detail], omitted=omitted, completed=completed, cutoff=cutoff)
    summary['NO_SEND'] = True
    messages = [market, summary, detail]
    cycle = root / f'us-{completed}'
    terminal = dict(status=PARTIAL if partial else TERMINAL, messages=messages,
        messages_sha256=digest(messages), normal_messages_sent=False, failure_notifications_sent=False,
        child_binding=dict(run_id=generation, market='us', cutoff=cutoff,
                           source_generation=f'local-us-{completed}-source', include_summary=True,
                           message_ids=['MARKET_US', 'SUMMARY_US', *subjects]), unissued=omitted)
    durable_json(cycle / 'intent.json', dict(market='us', session=completed, code_commit='c' * 40))
    durable_json(cycle / 'terminal.json', terminal)
    return cycle, messages


@pytest.mark.parametrize('partial,mode', [(False, 'offline'), (True, 'busy'), (True, 'timeout')])
def test_scheduled_run_keeps_actual_producer_originals_and_source_failure_fallback(tmp_path, monkeypatch, partial, mode):
    run_roots = {'us': tmp_path / 'us', 'kr': tmp_path / 'kr'}
    cycle, originals = _terminal(run_roots['us'], monkeypatch, completed='2026-11-23', partial=partial)
    before = (cycle / 'terminal.json').read_bytes()
    preview_root = tmp_path / 'preview'
    lease = tmp_path / 'existing.lock'
    lease.touch()
    calls = []

    async def sources(_market, *, enable_network, **_):
        calls.append(enable_network)
        if enable_network:
            raise TimeoutError
        return {'market': [], 'events': {}, 'coverage': []}

    monkeypatch.setattr(job, 'collect_preopen_sources', sources)
    def now():
        return datetime.fromisoformat('2026-11-24T08:30:00-05:00')

    args = dict(run_roots=run_roots, preview_root=preview_root, clock=now,
                collect=mode != 'offline', shared_lease_path=lease)
    if mode == 'busy':
        with job._local_lock(lease, existing=True):
            result = asyncio.run(job.run_preopen('us', **args))
    else:
        result = asyncio.run(job.run_preopen('us', **args))
    assert result['mode'] == 'NO_SEND' and result['status'] == 'COMPLETE'
    assert result['normal_messages_sent'] is False
    preview = json.loads(Path(result['preview_path']).read_text())
    assert preview['metadata']['model_calls'] == 0
    assert preview['metadata']['base_status'] == ('PARTIAL' if partial else 'COMPLETE')
    assert len(preview['messages']) == 3
    assert before == (cycle / 'terminal.json').read_bytes()
    for message, original in zip(preview['messages'], originals, strict=True):
        assert message['message_id'] == original['message_id']
        assert message['base_content_sha256'] == digest(original['text'])
    market, summary, detail = preview['messages']
    assert market['text'].endswith(originals[0]['text'])
    assert summary['text'].splitlines()[1].startswith('오늘 확인 · ')
    assert originals[1]['text'] not in summary['text']
    assert detail['message_id'] + ' · ' not in summary['text']
    assert preview['messages'][2]['text'].startswith('[장전 확인]\n')
    assert preview['messages'][2]['text'].endswith(originals[2]['text'])
    if partial:
        assert 'ZZZ · 본 분석 시간 초과 · 상세 미완료' in summary['text']
        assert preview['metadata']['source_coverage'][-1]['status'] == (
            'LOCK_BUSY' if mode == 'busy' else 'TIMEOUT')
    assert calls == ([True, False] if mode == 'timeout' else [False])
    assert asyncio.run(job.run_preopen('us', **args))['duplicate'] is True
    assert calls == ([True, False] if mode == 'timeout' else [False])


def test_render_eligible_quote_keeps_price_and_observation_scope(monkeypatch):
    from decimal import Decimal

    from app.services.preopen_applicability import Applicability, PriceComparison

    now = datetime.fromisoformat('2026-11-30T08:35:00-05:00')
    price = PriceComparison('RR_AVAILABLE', value=Decimal('55.21'), currency='USD',
        observed_at=now, source='fixture', latency_seconds=Decimal('5'), close_change_pct=Decimal('0.21'),
        reference_rr=Decimal('2.12'), scenario='SUPPORT', rr_at_least_two=True,
        preference_relation='AT_OR_BELOW', preference_conditional=True)
    monkeypatch.setattr(briefing, 'assess_stock', lambda *_a, **_kw:
                        Applicability('조건 확인', '조건부 검토', price, 'CONFIRMED_CONDITIONAL'))
    base = SimpleNamespace(status='COMPLETE', is_current=True, cutoff=None, session=date(2026, 11, 27),
                           messages=(), rows=[dict(ticker='AAA', status='COMPLETE', economic='ATTRACTIVE')])
    result = briefing.render_briefing('us', briefing.preopen_window('us', now), base,
                                     dict(market=[], events={}, coverage=[]), now)
    summary = result[1]['text']
    assert '55.21 USD' in summary and '08:35:00 ET · fixture · 지연 5초' in summary
    assert '선택 지지 시나리오 참고 RR 2.12배' in summary and '경제적 선호가 이내(조건부)' in summary


@pytest.mark.parametrize('market,at,published,expected', [
    ('us', '2026-11-30T08:31:00-05:00', '2026-11-30T08:01:00-05:00', '중요 공식 변경 확인'),
    ('kr', '2026-11-30T07:31:00+09:00', None, '정정 공시 접수 · 본문 확인 필요 · 발표시각 미확인'),
])
def test_official_filing_precedes_news_in_the_summary(market, at, published, expected):
    now = datetime.fromisoformat(at)
    base_day = date(2026, 11, 27)
    row = dict(ticker='AAA', status='COMPLETE', economic='WAIT')
    base = SimpleNamespace(status='COMPLETE', is_current=True, cutoff=None, session=base_day,
                           messages=(dict(message_id='AAA', text='보존 상세'),), rows=[row])
    news = [dict(title=f'언론 보도 {i}', official=False) for i in range(1, 4)]
    filing = dict(title='공급계약 공시', published_at=published, published_date='2026-11-30',
                  official=True, material=True, revision=published is None,
                  timestamp_uncertain=published is None, incremental='CONFIRMED')
    if published:
        filing.update(evidence_scope='FILING_DOCUMENT', document_checked=True)
    market_message, summary, detail = briefing.render_briefing(market, briefing.preopen_window(market, now),
        base, dict(market=[], events={'AAA': [*news, filing]}, coverage=[]), now)
    assert f'{expected} · 공급계약 공시' in summary['text']
    assert '언론 보도' not in summary['text']
    assert detail['text'].index(f'{expected} · 공급계약 공시') < detail['text'].index('언론 보도 1')
    assert '보존 상세' in detail['text']
    assert ('공식 변경 · 기존 판단 적용 재검토' in market_message['text']) == (published is not None)


def test_opening_does_not_treat_sec_metadata_as_document_findings():
    now = datetime.fromisoformat('2026-11-30T08:31:00-05:00')
    base = SimpleNamespace(status='COMPLETE', is_current=True, cutoff=None, session=date(2026, 11, 27),
        messages=(), rows=[dict(ticker='AAA', status='COMPLETE', economic='ATTRACTIVE')])
    filing = dict(title='8-K', published_at='2026-11-30T08:01:00-05:00', published_date='2026-11-30',
                  provider='sec_edgar', official=True, material=True, incremental='CONFIRMED',
                  document_checked=False, evidence_scope='FILING_METADATA', materiality_basis='FILING_ITEM',
                  id='0000123456-26-000001', filing_form='8-K', filing_items=['2.02'],
                  url='https://www.sec.gov/Archives/edgar/data/123456/000012345626000001/8k.htm')
    market, summary = briefing.render_briefing('us', briefing.preopen_window('us', now), base,
        dict(market=[], events={'AAA': [filing]}, coverage=[]), now)
    assert 'AAA 중요 유형 공시 접수 · 본문 확인 필요' in market['text'] and '공식 변경' not in market['text']
    assert '공시 본문을 확인한 뒤 기존 판단의 적용 여부 재평가' in summary['text']
    assert '본문 확인 필요 · 8-K (SEC · 2026-11-30 08:01:00 ET · 0000123456-26-000001 · Item 2.02)' in summary['text']
    assert filing['url'] in summary['text']


@pytest.mark.parametrize('size', [30, 60, 100])
def test_opening_summary_bounds_updates_and_keeps_all_details_and_utf16_parts(size, monkeypatch):
    from app.services.preopen_delivery import render_preopen_messages

    now = datetime.fromisoformat('2026-11-30T08:31:00-05:00')
    base_day = date(2026, 11, 27)
    subjects = [f'SYN{i:03}' for i in range(size)][::-1]
    quote_subject, official_subject, unsupported_subject, missing_subject = subjects[:4]
    assert len({quote_subject, official_subject, unsupported_subject, missing_subject}) == 4
    rows = [dict(ticker=ticker, status=('B2_UNISSUED_TIMEOUT' if ticker == missing_subject else 'COMPLETE'),
                 economic='WAIT') for ticker in subjects]
    rows[0]['preopen'] = dict(security_id='sec:quote', market='us', currency='USD', price_basis='regular_close',
                             close=100, current_scenario=dict(stop_ref='frozen', stop=95))
    original_text = '상세 근거와 이모지 📈' * 600
    original = [dict(message_id=ticker, text=original_text) for ticker in subjects if ticker != missing_subject]
    base = SimpleNamespace(status='PARTIAL', is_current=True, cutoff=None, session=base_day,
        messages=(dict(message_id='MARKET_US', text='기존 시장'),
                  dict(message_id='SUMMARY_US', text='기존 요약'), *original), rows=rows)
    effective = briefing.EffectiveView(base.messages, rows, {missing_subject: dict(status='TIMEOUT')},
                                       dict(rendered_completed=0))
    news = dict(title='긴 보고 제목 📈' * 600, official=False)
    events = {ticker: [news] for ticker in subjects[4:]}
    events[official_subject] = [news, dict(title='confirmed filing', published_at=now.isoformat(),
        official=True, material=True, incremental='CONFIRMED', document_checked=True,
        evidence_scope='FILING_DOCUMENT')]
    coverage = [dict(ticker=ticker, topic=topic, provider=provider,
                     status='NO_SIGNIFICANT_CHANGE' if ticker == quote_subject else 'PARTIAL')
                for ticker in subjects for topic, provider in [('filings', 'sec_edgar'), ('news', 'google_news_rss')]]
    scope = next(r for r in coverage if r['ticker'] == unsupported_subject and r['topic'] == 'filings')
    scope['unsupported_filing_forms'] = ['40-F']
    quote, quote_coverage, receipt = _captured_quote(quote_subject, now)
    # Exercise layout with a hypothetical independently verified comparable price.
    monkeypatch.setattr(briefing, '_quote_from_capture',
                        lambda _sources, _coverage, ticker: quote if ticker == quote_subject else None)
    messages = briefing.render_briefing('us', briefing.preopen_window('us', now), base,
        dict(market=[], events=events, coverage=[*coverage, quote_coverage], quotes={quote_subject: quote},
             source_receipts=[receipt]), now,
        effective=effective)
    summary = messages[1]
    assert summary['text'].index(official_subject) < summary['text'].index(quote_subject)
    assert '기존 무효화선 이하' in summary['text'] and '공식 근거' in summary['text']
    assert f'추가 자료 확인 {size - 4}종목' in summary['text']
    assert '장전 보충 · B2 시간 초과' in summary['text']
    assert len(summary['text'].encode('utf-16-le')) // 2 < 1500
    assert summary['base_content_sha256'] == digest('기존 요약')
    assert messages[0]['base_content_sha256'] == digest('기존 시장')
    assert [message['message_id'] for message in messages[2:]] == [m['message_id'] for m in original]
    parts = render_preopen_messages(messages)
    for message in parts[2:]:
        ticker = message['message_id']
        assert message['base_content_sha256'] == digest(original_text)
        assert message['text'].endswith(original_text)
        if ticker == unsupported_subject:
            assert '확인 범위 밖 SEC 공시 유형 · 40-F' in message['text']
        chunks = message['telegram_parts']
        assert len(chunks) > 1
        assert all(len(part['text'].encode('utf-16-le')) // 2 <= 4096 for part in chunks)
        assert ''.join(part['text'].split('\n', 1)[1] for part in chunks) == message['text']
    assert {r['ticker'] for r in coverage} == set(subjects)


def test_opening_summary_indexes_critical_updates_and_stocks_without_details():
    from app.services.preopen_delivery import render_preopen_messages

    now = datetime.fromisoformat('2026-11-30T08:31:00-05:00')
    day = date(2026, 11, 27)
    ticker = lambda i: f'SYN{i:03}'
    subjects = [ticker(i) for i in range(100)]
    missing = {ticker(i) for i in range(65, 100)}
    rows = [dict(ticker=t, status='B2_UNISSUED_TIMEOUT' if t in missing else 'COMPLETE',
                 economic='WAIT', holder='REDUCE') for t in reversed(subjects)]
    details = [dict(message_id=t, text=f'{t} 보존 문안 🙂') for t in reversed(subjects) if t not in missing]
    originals = (dict(message_id='MARKET_US', text='보존 시장'),
                 dict(message_id='SUMMARY_US', text='보존된 전체 요약'), *details)
    base = SimpleNamespace(status='PARTIAL', is_current=True, cutoff=None, session=day,
                           messages=originals, rows=rows)

    def event(i, *, checked=False, at=now):
        return dict(provider='sec_edgar', official=True, material=True, incremental='CONFIRMED',
                    id=f'0001000000-26-{i:06}', filing_form='8-K', filing_items=['1.01'], title='8-K',
                    published_date=str(now.date()), published_at=at.isoformat() if at else None,
                    timestamp_uncertain=at is None, document_checked=checked,
                    evidence_scope='FILING_DOCUMENT' if checked else 'FILING_METADATA')

    events = {ticker(i): [event(i, checked=True)] for i in range(4)}
    events[ticker(60)] = [event(60)]
    events[ticker(98)] = [event(98)]
    events[ticker(99)] = [event(99, at=None)]
    messages = briefing.render_briefing('us', briefing.preopen_window('us', now), base,
        dict(market=[], events=events, coverage=[]), now)
    market, summary, *rendered_details = messages
    assert '장전 요약 참조' in market['text']
    assert '그 외 중요 유형 공시 2종목' in summary['text']
    assert '상세 참조 · 중요 유형 공시 · SYN060' in summary['text']
    assert '상세 미발행 · 중요 유형 공시 · SYN098 (0001000000-26-000098)' in summary['text']
    assert '상세 미발행 · 공시 본문·시각 확인 · SYN099 (0001000000-26-000099)' in summary['text']
    assert all(t in summary['text'] for t in missing)
    assert summary['base_content_sha256'] == digest(originals[1]['text'])
    assert originals[1]['text'] not in summary['text']
    assert [m['message_id'] for m in rendered_details] == [m['message_id'] for m in details]
    for original, rendered in zip(details, rendered_details, strict=True):
        assert rendered['base_content_sha256'] == digest(original['text'])
        assert rendered['text'].endswith(original['text'])
        if original['message_id'] == ticker(60):
            assert '기존 보유 판단 · 축소 · 새 조건 적용 여부 확인' in rendered['text']
    for item in render_preopen_messages(messages):
        chunks = item['telegram_parts']
        assert all(len(part['text'].encode('utf-16-le')) // 2 <= 4096 for part in chunks)
        assert (''.join(part['text'].split('\n', 1)[1] for part in chunks) if len(chunks) > 1
                else chunks[0]['text']) == item['text']
