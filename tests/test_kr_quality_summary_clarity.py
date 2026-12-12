"""KR-Q01/Q02/Q05: existing decision data, clarified display, retained V7 bytes.

The bundled fixture contains four preserved 16:00 response documents, together
with their original file SHA-256 provenance. It is an offline display unit-test
fixture, not an admitted Source or a runtime result. TM_KR_RUN_DIRECTORY may
instead select the preserved run directory. Neither path performs owner
acceptance, financial collection, model invocation or retained-file mutation.
"""
from copy import deepcopy
import json
import os
from pathlib import Path

import pytest

from app.services.investor_display import AXIS_LABELS, DISPLAY_REVISION
from app.services.monitoring_summary import summary_message, verify_summary_message, telegram_message_parts
from app.services.regular_summary_compact import _coverage_lines
from app.services.regular_summary_presentation import (
    REGULAR_ACTION_SUMMARY_V7, bind_v7_detail_quotes, project_regular_summary,
)
from app.services.unified_snapshot_contract import digest


@pytest.fixture(scope='module')
def retained_run():
    configured = os.environ.get('TM_KR_RUN_DIRECTORY')
    if configured:
        root = Path(configured)
        documents = {stage: json.loads((root / stage / 'response.json').read_text())
                     for stage in ('render', 'business_core', 'investment_decision', 'market')}
    else:
        fixture = json.loads((Path(__file__).parent / 'fixtures/kr_quality_summary.json').read_text())
        documents = fixture['documents']
    messages = documents['render']['output']['messages']
    saved = next(m for m in messages if m['message_id'] == 'SUMMARY_KR')
    binding = saved['summary_binding']
    return documents, messages, saved, dict(market='kr', generation=binding['generation'],
        subjects=binding['subjects'], omitted={}, completed=binding['completed'], cutoff=binding['cutoff'],
        market_message=messages[0], presentation_version=REGULAR_ACTION_SUMMARY_V7)


def _new_context(retained_run):
    documents, messages, saved, args = retained_run
    rows = saved['summary_binding']['rows']
    roster = dict(market='kr', generation=args['generation'], rows=[
        dict(ticker=row['ticker'], preopen=dict(security=(row.get('preopen') or {}).get('security', {})))
        for row in rows])
    roster['sha256'] = digest(roster)
    core = documents['business_core']['output']
    decision = documents['investment_decision']['output']
    market = documents['market']['output']['rows'][0]['output']
    return project_regular_summary(market='kr', generation=args['generation'], subjects=args['subjects'],
        roster=roster, market_decision=market,
        cores={ticker: value['core'] for ticker, value in core['derived_views'].items()},
        decisions=decision['derived_company_decisions'], b2_rows=decision['rows'],
        presentation_version=REGULAR_ACTION_SUMMARY_V7)


def _new_summary(retained_run):
    _, messages, _, args = retained_run
    before = digest(messages)
    result = summary_message(messages=messages[2:], regular_context=_new_context(retained_run), **args)
    assert digest(messages) == before
    verify_summary_message(messages=[messages[0], result, *messages[2:]], market='kr',
        subjects=args['subjects'], omitted={}, expected_presentation=REGULAR_ACTION_SUMMARY_V7)
    return result


def test_retained_v7_reconstructs_original_text_and_binding(retained_run):
    _, messages, saved, args = retained_run
    old_context = saved['summary_binding']['regular_context']
    assert 'display_revision' not in old_context['market_view']
    rebuilt = summary_message(messages=messages[2:], regular_context=old_context, **args)
    assert rebuilt['text'] == saved['text']
    assert rebuilt['plan_sha256'] == saved['plan_sha256']
    verify_summary_message(messages=messages, market='kr', subjects=args['subjects'], omitted={},
                           expected_presentation=REGULAR_ACTION_SUMMARY_V7)


def test_new_summary_separates_chart_denominator_and_quote_coverage(retained_run):
    new = _new_summary(retained_run)
    text = new['text']
    assert '표시용 완료종가 8/8 · 표시가격 미확보 0/8' in text
    assert '차트 기준 상태 미확인 8/8' in text
    assert '공시 PER · EPS 적격 1/8 · 가격 비교 가능 1 · 가격 비교 제한 0 · 분모 기준 미확정 7' in text
    assert '공시 PBR · BPS 적격 6/8 · 가격 비교 가능 2 · 가격 비교 제한 4 · 분모 기준 미확정 2' in text
    stock = new['summary_binding']['regular_context']['stocks']
    assert {t for t, value in stock.items() if value.get('price_basis_lines')} == {
        '000660', '005490', '010120', '012450', '047810'}
    assert '101,500원' in text and '108,700원' in text
    assert 'fPER(FY1) 55.82배' in text
    # Numeric equality in the two remaining FY1 quotes is never promoted to
    # a new price-equivalence fact by this display.
    assert not stock['005930'].get('price_basis_lines')
    assert not stock['086280'].get('price_basis_lines')
    assert new['summary_binding']['rows'] == retained_run[2]['summary_binding']['rows']


def test_barrier_sensitivity_is_exact_detail_quote_not_a_new_calculation(retained_run):
    _, messages, _, _ = retained_run
    new = _new_summary(retained_run)
    stocks = new['summary_binding']['regular_context']['stocks']
    found = {}
    for message in messages[2:]:
        matches = [line for line in message['text'].splitlines()
                   if line.startswith('중간 관찰 장벽 기준 RR 민감도 ')]
        quote = stocks[message['message_id']].get('barrier_sensitivity')
        if matches:
            assert len(matches) == 1
            assert quote['text'] == matches[0]
            assert quote['parent_plan_sha256'] == message['plan_sha256']
            assert quote['parent_content_sha256'] == message['content_sha256']
            assert new['text'].count(matches[0]) == 1
            found[message['message_id']] = matches[0]
        else:
            assert quote is None
    assert set(found) == {'000660', '005930'}
    assert '0.50배–0.54배' in found['000660'] and '0.08배–0.12배' in found['005930']
    assert '기준가격 RR 2.68배' in new['text']
    assert '기준가격 RR 미산출 (기준가격이 활성 저항과 중첩)' in new['text']


def test_clarified_axes_preserve_economics_actions_and_complete_arguments(retained_run):
    documents, messages, saved, _ = retained_run
    new = _new_summary(retained_run)
    text = new['text']
    assert new['summary_binding']['regular_context']['market_view']['display_revision'] == DISPLAY_REVISION
    assert AXIS_LABELS['valuation'] + ' · 지지 2 · 중립 3 · 부담 3 · 미확정 0' in text
    assert AXIS_LABELS['new_buyer'] + ' · ATTRACTIVE 2 · WAIT 4 · AVOID 2' in text
    assert AXIS_LABELS['action'] + ' · 신규 검토 0 · 조건부 진입 0 · 진입 대기 6 · 신규 회피 2' in text
    for combination in ('현재 가격 경제성 지지 · 경제적 신규 매력 ATTRACTIVE',
                        '현재 가격 경제성 중립 · 경제적 신규 매력 AVOID',
                        '현재 가격 경제성 부담 · 경제적 신규 매력 WAIT'):
        assert combination in text
    decision = documents['investment_decision']['output']
    for ticker, row in decision['rows'].items():
        assert row['result']['output']['new_buyer_shadow']['economic_reason'] in text
        assert decision['derived_company_decisions'][ticker]['holder_reason'] in text
    lines = [line for m in messages[2:] for line in m['text'].splitlines() if line.startswith('fPER(FY1) ')]
    assert len(lines) == 7 and all(line in text for line in lines)
    assert new['summary_binding']['rows'] == saved['summary_binding']['rows']
    assert all(len(part.encode('utf-16-le')) // 2 <= 4096 for part in telegram_message_parts(new))


def test_stale_or_ambiguous_detail_cannot_supply_diagnostic_quotes(retained_run):
    _, messages, _, _ = retained_run
    context = _new_context(retained_run)
    copied = deepcopy(messages[2:])
    first = copied[0]
    first['text'] = first['text'].replace('0.50배–0.54배', '9.00배–9.99배')
    bound = bind_v7_detail_quotes(context, copied)
    assert not bound['stocks'][first['message_id']].get('barrier_sensitivity')
    assert not bound['stocks'][first['message_id']].get('price_basis_lines')
    # Even a content-bound display with duplicate labels is ambiguous; do not
    # pick one of two diagnostic passages silently.
    copied = deepcopy(messages[2:])
    first = copied[0]
    line = next(line for line in first['text'].splitlines()
                if line.startswith('중간 관찰 장벽 기준 RR 민감도 '))
    first['text'] += '\n' + line
    first['content_sha256'] = digest(first['text'])
    bound = bind_v7_detail_quotes(context, copied)
    assert not bound['stocks'][first['message_id']].get('barrier_sensitivity')


def test_unknown_quote_state_never_counts_as_comparable_or_denominator_missing():
    def row(status, quote):
        return dict(price_review=dict(current_denominator_diagnostics={
            'PBR': dict(status=status, quote_comparable=quote)}))
    rows = [row('QUALIFIED', True), row('QUALIFIED', False), row('QUALIFIED', None),
            row('BASIS_UNRESOLVED', None), row('NONPOSITIVE', None), row('MISSING', None)]
    before = deepcopy(rows)
    text = '\n'.join(_coverage_lines(rows, purpose_specific=True))
    assert 'BPS 적격 3/6 · 가격 비교 가능 1 · 가격 비교 제한 1 · 가격 비교 미확인 1' in text
    assert '분모 기준 미확정 1 · 분모 미확보 1 · 분모 비양수 1' in text
    assert rows == before


@pytest.mark.parametrize('header', ['기업 기준 보유 판단', '기업 기준 보유'])
def test_holder_quote_fallback_reads_retained_and_clarified_headers(header):
    text = f'종목\n{header}: HOLD\n현재 보유를 우선하되 현금 여력이 악화되면 재검토한다.\n판단 균형: BUY 6 : SELL 4\n'
    detail = dict(message_id='ABC', generation_id='g', plan_sha256='plan', text=text,
        content_sha256=digest(text), summary_row=dict(ticker='ABC', status='COMPLETE',
                                                    plan_sha256='plan', holder='HOLD'))
    context = dict(generation='g', projection_version=REGULAR_ACTION_SUMMARY_V7,
        market_view=dict(display_revision=DISPLAY_REVISION), stocks=dict(ABC={}))
    bound = bind_v7_detail_quotes(context, [detail])
    assert bound['stocks']['ABC']['holder_reason']['text'] == '현재 보유를 우선하되 현금 여력이 악화되면 재검토한다.'
