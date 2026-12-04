"""Saved B2 output rejections retain their reasons and cannot use timeout supplements."""

from datetime import date, datetime

import pytest

from app.services import production_b2_execution as b2, stock_render_context
from app.services.preopen_b2_supplement import prepare_supplement
from app.services.preopen_base import read_preopen_base
from app.services.preopen_briefing import effective_view, preopen_window, render_briefing
from app.services.unified_run_artifacts import durable_json
from app.services.unified_snapshot_contract import digest
from tests.test_preopen_base import _terminal
from tests.test_step2_quality_summary import _detail


@pytest.mark.parametrize('market,now', [
    ('kr', '2026-11-24T07:45:00+09:00'),
    ('us', '2026-11-24T08:51:00-05:00'),
])
@pytest.mark.parametrize('overflow', [False, True])
def test_cold_opening_retains_b2_output_reasons_without_reauthorizing(
        tmp_path, monkeypatch, market, now, overflow):
    session = date(2026, 11, 23)
    generation = f'local-{market}-{session}-consumer'
    statuses = {
        'JSON': ('B2_RESPONSE_FORM_FAILURE', 'B2 응답 JSON 형식 오류'),
        'WIRE': ('B2_PROVIDER_SCHEMA_FAILURE', 'B2 응답 전송 스키마 불일치'),
        'SEMANTIC': ('B2_SEMANTIC_REJECTED', 'B2 응답 의미 검증 거절'),
    }
    omitted = {
        ticker: dict(status=status, failure_receipt_sha256=digest(ticker))
        for ticker, (status, _) in statuses.items()
    }
    omitted['TIMEOUT'] = dict(status='B2_UNISSUED_TIMEOUT')
    if overflow:
        omitted.update({ticker: dict(status='CORE_UNISSUED_TIMEOUT')
                        for ticker in ('AAA', 'AAB', 'AAC', 'AAD')})
    detail = dict(_detail('PEER', generation), text='보존된 종목 상세 원문')
    cycle, terminal = _terminal(tmp_path, market=market, session=str(session), details=[detail], omitted=omitted)
    terminal_file = cycle / 'terminal.json'
    original = terminal_file.read_bytes()
    baseline = read_preopen_base(tmp_path, market, session)

    def unexpected_validation(*args, **kwargs):
        pytest.fail('Opening reauthorized or revalidated a frozen output rejection')

    monkeypatch.setattr(b2, 'file_sha', lambda _: '0' * 64)
    monkeypatch.setattr(b2, 'verify_authorization', unexpected_validation)
    monkeypatch.setattr(b2, 'verify_b2_semantic_rejection', unexpected_validation)
    base = read_preopen_base(tmp_path, market, session)
    assert base.is_current and base.status == 'PARTIAL'
    assert base.messages == baseline.messages and base.messages_sha256 == baseline.messages_sha256
    assert {row['ticker']: row['status'] for row in base.rows} == {
        'PEER': 'COMPLETE', **{ticker: row['status'] for ticker, row in omitted.items()},
    }

    requested = []

    def unavailable_context(*, ticker, **kwargs):
        requested.append(ticker)
        raise FileNotFoundError('Offline fixture has no saved timeout context')

    monkeypatch.setattr(stock_render_context, 'load_saved_render_context', unavailable_context)
    now = datetime.fromisoformat(now)
    window = preopen_window(market, now)
    assert window.base_session == session
    opening = tmp_path / 'opening' / market / window.opening_session.isoformat()
    opening.mkdir(parents=True)
    plan = prepare_supplement(opening, market, window, base, tmp_path)
    assert not plan.contexts and requested == ['TIMEOUT']
    upstream = {'AAA', 'AAB', 'AAC', 'AAD'} if overflow else set()
    assert set(plan.statuses) == {'TIMEOUT'} | upstream
    assert all(plan.statuses[ticker] == 'EARLIER_STAGE_CONTINUATION_UNAVAILABLE' for ticker in upstream)

    proposed = dict.fromkeys(statuses, {'status': 'RENDERED_COMPLETED'})
    view = effective_view(market, base, proposed)
    assert view.messages == base.messages and not view.supplements
    market_message, summary, peer = render_briefing(market, window, base,
        dict(market=[], events={}, coverage=[]), now, effective=view)
    assert market_message['message_id'] == f'MARKET_{market.upper()}'
    assert peer['text'].endswith(detail['text']) and peer['base_content_sha256'] == digest(detail['text'])
    for ticker, (_, label) in statuses.items():
        assert f'{ticker} — {label}·분석 미완료' in base.messages[1]['text']
        # Current opening summaries group identical limitations. The ticker and
        # exact failure category must remain on that same line at any cohort size.
        expected = f'제한 · {ticker} · {label}'
        assert expected in summary['text']
    if not overflow:
        assert '제한 · TIMEOUT · B2 · 본 분석 시간 초과 · 상세 미완료' in summary['text']
    assert terminal_file.read_bytes() == original

    terminal['unissued']['JSON']['status'] = 'B2_PROVIDER_SCHEMA_FAILURE'
    durable_json(terminal_file, terminal)
    assert read_preopen_base(tmp_path, market, session, allow_reference=False).status == 'CORRUPT'
