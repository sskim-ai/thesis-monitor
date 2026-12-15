import asyncio
import json
from copy import deepcopy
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


SUMMARY_SECTIONS = (
    '시장 환경', '신규 투자자 관찰', '매수 대기·회피와 보유 위험', '공시·뉴스 확인 사항', '오늘 할 일',
)


def _summary_sections(text, expected=SUMMARY_SECTIONS):
    sections = {}
    for line in text.splitlines():
        if line.startswith('[') and line.endswith(']') and line[1:-1] in SUMMARY_SECTIONS:
            key = line[1:-1]
            assert key not in sections
            sections[key] = []
        elif sections:
            sections[next(reversed(sections))].append(line)
    assert tuple(sections) == expected
    return {key: '\n'.join(lines) for key, lines in sections.items()}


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
    assert len(preview['messages']) == (4 if partial else 3)
    assert before == (cycle / 'terminal.json').read_bytes()
    rendered = {message['message_id']: message for message in preview['messages']}
    for original in originals:
        message = rendered[original['message_id']]
        assert message['base_content_sha256'] == digest(original['text'])
        assert message['presentation_version'] == briefing.PREOPEN_COMPACT_V3
    market, summary, detail = preview['messages'][:3]
    assert not market['text'].endswith(originals[0]['text'])
    sections = _summary_sections(summary['text'], SUMMARY_SECTIONS[1:])
    assert '2026-11-24' in summary['text'].splitlines()[0]
    assert '2026-11-23' in summary['text'].split('[시장 환경]', 1)[0]
    assert originals[1]['text'] not in summary['text']
    assert detail['message_id'] in (
        sections['신규 투자자 관찰'] + sections['매수 대기·회피와 보유 위험'])
    assert detail['text'].startswith('[미국 장전 종목]')
    assert not detail['text'].endswith(originals[2]['text'])
    if partial:
        assert 'ZZZ' in sections['매수 대기·회피와 보유 위험']
        assert '본 분석 시간 초과 · 상세 미완료' in summary['text']
        assert rendered['ZZZ']['text'].startswith('[미국 장전 종목] ZZZ')
        assert '본 분석 시간 초과 · 상세 미완료' in rendered['ZZZ']['text']
        assert preview['metadata']['source_coverage'][-1]['status'] == (
            'LOCK_BUSY' if mode == 'busy' else 'TIMEOUT')
    assert calls == ([True, False] if mode == 'timeout' else [False])
    frozen = Path(result['preview_path']).read_bytes()
    assert asyncio.run(job.run_preopen('us', **args))['duplicate'] is True
    assert Path(result['preview_path']).read_bytes() == frozen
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
    changes = _summary_sections(summary['text'])['공시·뉴스 확인 사항']
    assert changes.index(f'{expected} · 공급계약 공시') < changes.index('보도 내용 확인 필요 · 언론 보도 1')
    assert '외 2건' in changes and '언론 보도 2' not in changes
    assert detail['text'].index(f'{expected} · 공급계약 공시') < detail['text'].index('언론 보도 1')
    assert '보존 상세' in detail['text']
    assert ('공식 변경 · 기존 판단 적용 재검토' in market_message['text']) == (published is not None)


def test_kr_summary_uses_bound_names_and_keeps_news_for_missing_detail():
    now = datetime.fromisoformat('2026-12-03T07:30:00+09:00')
    window = briefing.preopen_window('kr', now)

    def security(ticker, name):
        return dict(ticker=ticker, company_name=name, canonical_security_id=f'sec:{ticker}',
                    canonical_company_id=f'issuer:{ticker}')

    complete = dict(ticker='010120', status='COMPLETE', economic='WAIT', holder='HOLD',
                    preopen=dict(security=security('010120', 'LS일렉트릭')))
    omitted = dict(ticker='005930', status='B2_UNISSUED_TIMEOUT')
    mismatched = dict(ticker='000660', status='B2_UNISSUED_TIMEOUT',
                      preopen=dict(security=security('005930', '다른 회사')))
    unnamed = dict(ticker='005490', status='B2_UNISSUED_TIMEOUT',
                   preopen=dict(security=security('005490', '005490')))
    roster = [dict(ticker='005930', preopen=dict(security=security('005930', '삼성전자')))]
    base = SimpleNamespace(status='PARTIAL', is_current=True, cutoff=None, session=window.base_session,
                           messages=(dict(message_id='010120', text='보존 상세'),),
                           rows=[complete, omitted, mismatched, unnamed])
    events = {
        '010120': [dict(title='신규 여부 미확인 보도', official=False, incremental='UNCONFIRMED'),
                   dict(title=' 공급계약  관련 보도 ', official=False, incremental='CONFIRMED')],
        '005930': [dict(title=title, official=False, incremental='UNCONFIRMED')
                   for title in ('설비투자 보도', '신규 제품 보도')],
    }
    sources = dict(market=[], events=events, coverage=[])
    with_names = briefing.render_briefing('kr', window, base, sources, now, roster=roster)
    without_roster = briefing.render_briefing('kr', window, base, sources, now)
    assert with_names[0] == without_roster[0] and with_names[2:] == without_roster[2:]
    assert with_names[2]['text'].endswith('보존 상세')
    sections = _summary_sections(with_names[1]['text'])
    changes = sections['공시·뉴스 확인 사항']
    assert 'LS일렉트릭(010120) · 보도 내용 확인 필요 · 공급계약 관련 보도' in changes
    assert '신규 여부 미확인 보도' not in changes
    for title in ('설비투자 보도', '신규 제품 보도'):
        line, = [line for line in changes.splitlines() if title in line]
        assert line.startswith('삼성전자(005930) · 보도 내용 확인 필요')
        assert line.endswith('신규 여부 확인 필요 · 상세 미발행')
    disposition = sections['매수 대기·회피와 보유 위험']
    assert all(name in disposition for name in ('LS일렉트릭(010120)', '삼성전자(005930)', '000660'))
    assert '005490' in disposition and '005490(005490)' not in disposition
    assert '다른 회사' not in with_names[1]['text']


def test_summary_keeps_bound_holder_reason_and_qualified_price_constraints():
    now = datetime.fromisoformat('2026-12-03T08:30:00-05:00')
    window = briefing.preopen_window('us', now)
    basis = dict(zone_low=57.23, zone_high=59.27, role_basis='ROLE_TRANSITION_UNCONFIRMED')
    wait = dict(ticker='WAIT', status='COMPLETE', economic='WAIT', holder='HOLD', rr='2.85배',
                preopen=dict(currency='USD', technical_state='ADVERSE',
                             current_scenario=dict(rr=2.85, possible_barrier_basis=basis)))
    candidate = dict(currency='USD', low=247.31, high=297.64, quote_basis_comparable=False,
                     method_family='HISTORICAL_TRAILING_PE_QUANTILE')
    watch = dict(ticker='WATCH', status='COMPLETE', economic='ATTRACTIVE', holder='HOLD',
                 price_review=dict(candidate=candidate, preferred_boundary='NONE'))
    risk = dict(ticker='RISK', status='COMPLETE', economic='AVOID', holder='REVIEW',
                preopen=dict(active_material_risk=True))
    risk_text = ('보존 상세\n보유자: REVIEW\n장기 수요 회복 여부를 재확인한다.\n기준가격: $12\n\n'
                 '핵심 판단\n계약 종료로 매출과 현금흐름이 줄었다. 신규 계약은 완충 근거다.\n\n사업·실적')
    detail = dict(message_id='RISK', text=risk_text, summary_row=risk, content_sha256=digest(risk_text))
    base = SimpleNamespace(status='COMPLETE', is_current=True, cutoff=None, session=window.base_session,
                           messages=(detail,), rows=[wait, watch, risk])
    sources = dict(market=[], events={}, coverage=[])
    _, summary, original = briefing.render_briefing('us', window, base, sources, now)
    sections = _summary_sections(summary['text'])
    assert '조건부 PER 가치 범위 $247.31–$297.64 · 선호가 미선택 · 현재가 비교 기준 미확정' in sections['신규 투자자 관찰']
    assert '기술 구조 약세 · 기준본 당시 RR 2.85배 · 중간 장벽 $57.23–$59.27 역할 미확정' in sections['매수 대기·회피와 보유 위험']
    assert '보유 재검토 · 장기 수요 회복 여부를 재확인한다.' in summary['text']
    assert '본 분석 위험 요지 · 계약 종료로 매출과 현금흐름이 줄었다. 신규 계약은 완충 근거다.' in summary['text']
    assert '장전 공시·뉴스 추가 관측 미확보' in sections['공시·뉴스 확인 사항']
    assert original['text'].endswith(risk_text)
    base.messages = (dict(detail, content_sha256='invalid'),)
    _, unbound, _ = briefing.render_briefing('us', window, base, sources, now)
    assert '계약 종료' not in unbound['text']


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
    changes = _summary_sections(summary['text'])['공시·뉴스 확인 사항']
    assert '공식 변경 확인' not in changes
    assert '중요 유형 공시 접수' in changes and '본문 확인' in changes
    assert '0000123456-26-000001' in changes and filing['url'] in changes


def test_opening_summary_keeps_richer_duplicate_and_filing_beyond_detail_limit():
    now = datetime.fromisoformat('2026-11-30T08:31:00-05:00')
    window = briefing.preopen_window('us', now)
    base = SimpleNamespace(status='COMPLETE', is_current=True, cutoff=None, session=window.base_session,
        messages=(dict(message_id='AAA', text='보존 상세'),),
        rows=[dict(ticker='AAA', status='COMPLETE', economic='WAIT')])

    def filing(number):
        accession = f'0000123456-26-{number:06}'
        return dict(id=accession, title=f'공시 {number}', official=True, material=True,
            provider='sec_edgar', incremental='CONFIRMED', published_at=now.isoformat(),
            document_checked=True, evidence_scope='FILING_DOCUMENT',
            url=f'https://www.sec.gov/Archives/edgar/data/123456/{accession}/8k.htm')

    first, second, third, fourth = [filing(i) for i in range(1, 5)]
    receipt = dict(first, document_checked=False, evidence_scope='FILING_METADATA')
    sources = dict(market=[], events={'AAA': [receipt, first, second, third, fourth]}, coverage=[])
    _, summary, detail = briefing.render_briefing('us', window, base, sources, now)
    changes = _summary_sections(summary['text'])['공시·뉴스 확인 사항']
    assert changes.count(first['id']) == 1
    assert any(first['id'] in line and '중요 공식 변경 확인' in line for line in changes.splitlines())
    assert all(row['id'] in changes for row in (second, third, fourth))
    fourth_line, = [line for line in changes.splitlines() if fourth['id'] in line
                    and '중요 공식 변경 확인' in line]
    assert '상세 참조' not in fourth_line
    assert fourth['url'] in changes and fourth['id'] not in detail['text']


@pytest.mark.parametrize('size', [8, 14, 100])
def test_opening_summary_keeps_all_subjects_and_utf16_parts(size, monkeypatch):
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
    sections = _summary_sections(summary['text'])
    assert '중요 공식 변경' in sections['공시·뉴스 확인 사항']
    assert official_subject in sections['공시·뉴스 확인 사항']
    assert quote_subject in summary['text'] and '무효화선' in summary['text']
    assert '기존 판단 적용 재검토' in sections['공시·뉴스 확인 사항']
    assert all(ticker in summary['text'] for ticker in subjects)
    assert '장전 보충 · B2 시간 초과' in summary['text']
    assert summary['base_content_sha256'] == digest('기존 요약')
    assert messages[0]['base_content_sha256'] == digest('기존 시장')
    assert [message['message_id'] for message in messages[2:]] == [m['message_id'] for m in original]
    parts = render_preopen_messages(messages)
    if size <= 14:
        assert len(parts[1]['telegram_parts']) == 1
        assert len(summary['text'].encode('utf-16-le')) // 2 <= 3600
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
    subjects = [ticker(i) for i in range(210)]
    missing = {ticker(i) for i in range(65, 210)}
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

    events = {ticker(i): [event(i, checked=True)] for i in range(6)}
    # A duplicate acquisition of the same filing is still one change.
    events[ticker(5)].append(event(5, checked=True))
    events[ticker(60)] = [event(60)]
    events.update({ticker(i): [event(i)] for i in range(65, 210)})
    events[ticker(99)] = [event(99, at=None)]
    messages = briefing.render_briefing('us', briefing.preopen_window('us', now), base,
        dict(market=[], events=events, coverage=[]), now)
    market, summary, *rendered_details = messages
    assert '장전 요약 참조' in market['text']
    sections = _summary_sections(summary['text'])
    changes = sections['공시·뉴스 확인 사항']
    assert all(ticker(i) in changes for i in (*range(6), 60, 98, 99))
    assert changes.count('0001000000-26-000005') <= 1
    assert '0001000000-26-000098' in changes and '0001000000-26-000099' in changes
    assert '상세 미발행' in changes and '본문 확인' in changes
    assert all(t in changes for t in missing)
    assert summary['base_content_sha256'] == digest(originals[1]['text'])
    assert originals[1]['text'] not in summary['text']
    assert [m['message_id'] for m in rendered_details] == [m['message_id'] for m in details]
    for original, rendered in zip(details, rendered_details, strict=True):
        assert rendered['base_content_sha256'] == digest(original['text'])
        assert rendered['text'].endswith(original['text'])
        if original['message_id'] == ticker(60):
            assert '기존 보유 판단 · 축소 · 새 조건 적용 여부 확인' in rendered['text']
    rendered = render_preopen_messages(messages)
    assert len(rendered[1]['telegram_parts']) > 1
    for item in rendered:
        chunks = item['telegram_parts']
        assert all(len(part['text'].encode('utf-16-le')) // 2 <= 4096 for part in chunks)
        assert (''.join(part['text'].split('\n', 1)[1] for part in chunks) if len(chunks) > 1
                else chunks[0]['text']) == item['text']


def test_opening_summary_keeps_close_actions_and_actual_review_separate(monkeypatch):
    from decimal import Decimal

    from app.services.preopen_applicability import Applicability, PriceComparison
    from app.services.preopen_base import PreopenBase

    now = datetime.fromisoformat('2026-11-30T08:35:00-05:00')
    window = briefing.preopen_window('us', now)
    rows = (
        dict(ticker='WATCH', status='COMPLETE', economic='ATTRACTIVE', holder='HOLD',
             action_class='REVIEW_NOW', rr='3.12배', support='95–98 USD', rr2='95–97 USD'),
        dict(ticker='CHECK', status='COMPLETE', economic='ATTRACTIVE', holder='HOLD',
             action_class='CONDITIONAL', rr='2.15배'),
        dict(ticker='BLOCKED', status='COMPLETE', economic='ATTRACTIVE', holder='HOLD',
             action_class='WAIT', entry_quality='BLOCKED', preopen=dict(
                 currency='USD', support=dict(candidate_id='stored', low=90, high=98),
                 support_scenario=dict(intersection='DISPLAYABLE', rr2_low=91, rr2_high=95))),
        dict(ticker='WAIT', status='COMPLETE', economic='WAIT', holder='REVIEW', action_class='WAIT'),
        dict(ticker='RISK', status='COMPLETE', economic='AVOID', holder='REDUCE', action_class='AVOID'),
        dict(ticker='LEGACY', status='LEGACY'),
    )
    before = deepcopy(rows)
    price = PriceComparison('RR_AVAILABLE', value=Decimal('99'), currency='USD', observed_at=now,
        source='fixture', latency_seconds=Decimal('1'), close_change_pct=Decimal('0'),
        reference_rr=Decimal('2.12'), scenario='SUPPORT', rr_at_least_two=True)
    assess = briefing.assess_stock

    def assessed(row, **kwargs):
        if row['ticker'] == 'CHECK':
            return Applicability('기존 조건 확인', '조건부 검토', price, 'CONFIRMED_CONDITIONAL')
        return assess(row, **kwargs)

    monkeypatch.setattr(briefing, 'assess_stock', assessed)
    base = PreopenBase(window.base_session, 'COMPLETE', session=window.base_session, rows=rows)
    summary = briefing.render_briefing('us', window, base, dict(market=[], events={}, coverage=[]), now)[1]
    sections = _summary_sections(summary['text'])
    observation = sections['신규 투자자 관찰']
    assert 'WATCH' in observation and '종가 기준 검토 가능' in observation
    assert 'CHECK' in observation and '종가 기준 조건부 검토' in observation
    assert '3.12배' not in observation
    assert '2.12배' in observation
    assert 'BLOCKED · 경제적 매력 · 진입 조건 확인 대기 · 지지 구조 재검토' in observation
    assert '$91.00' not in observation
    waiting = sections['매수 대기·회피와 보유 위험']
    assert all(label in waiting for label in ('매수 대기', '신규 회피', '보유 유지', '보유 재검토', '보유 축소'))
    assert all(ticker in waiting for ticker in ('WAIT', 'RISK', 'LEGACY'))
    assert '장전 신규 검토 0종목 · 조건부 1종목' in sections['오늘 할 일']
    assert rows == before


@pytest.mark.parametrize('legacy', [False, True])
def test_failed_expected_session_remains_visible_with_reference_only(tmp_path, monkeypatch, legacy):
    from app.services.preopen_base import read_preopen_base
    from tests.test_preopen_base import _terminal as retained_terminal

    now = datetime.fromisoformat('2026-11-30T08:31:00-05:00')
    window = briefing.preopen_window('us', now)
    older = '2026-11-25'
    stock = dict(message_id='AAA', text='이전 상세 원문', plan_sha256='legacy')
    if legacy:
        retained_terminal(tmp_path, market='us', session=older, details=[stock], include_summary=False)
    else:
        _terminal(tmp_path, monkeypatch, completed=older, partial=False)
    retained_terminal(tmp_path, market='us', session=str(window.base_session), status='FAILED_NO_SEND')
    base = read_preopen_base(tmp_path, 'us', window.base_session)
    messages = briefing.render_briefing('us', window, base, dict(market=[], events={}, coverage=[]), now)
    summary = messages[1]['text']
    header = summary.split('[시장 환경]', 1)[0]
    assert str(window.base_session) in header and '실패' in header
    assert older in header and '참고' in header
    assert '종가 기준 검토 가능' not in summary
    assert messages[-1]['text'].endswith(base.messages[-1]['text'])
    if legacy:
        sections = _summary_sections(summary)
        assert 'AAA' in sections['매수 대기·회피와 보유 위험']


def test_detailed_metadata_only_filing_keeps_form_and_scope_in_summary():
    now = datetime.fromisoformat("2026-11-30T08:31:00-05:00")
    event = dict(official=True, material=False, provider="sec_edgar", id="retained",
                 filing_form="8-K", filing_items=["7.01"], evidence_scope="FILING_METADATA",
                 document_checked=False, published_at="2026-11-30T07:05:00-05:00",
                 incremental="CONFIRMED")
    events = {"AAA": [event]}
    lines = briefing._summary_changes(events, [], {"AAA": {}}, events, now, now.tzinfo, "ET", {})
    text = " ".join(lines)
    assert all(value in text for value in ("8-K", "본문 확인 필요", "07:05:00 ET", "상세 참조"))
    assert "중요 공식 변경" not in text
