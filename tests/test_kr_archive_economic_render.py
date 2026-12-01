"""Replay accepted archive price decisions through the existing delivery path."""

from datetime import date, datetime
import json
from types import SimpleNamespace

import pytest

from app.services.detailed_stock_message_v2 import _economic_price_lines, _economic_price_projection, _historical_price_row
from app.services.monitoring_summary import _preopen_stock, summary_message, verify_summary_message
from app.services.preopen_base import PreopenBase
from app.services.preopen_briefing import preopen_window, render_briefing
from app.services.unified_snapshot_contract import digest


@pytest.mark.parametrize(('outcome', 'expected'), [
    ('FILING_BASIS_UNAVAILABLE', '공시 분모 또는 가격·주식 기준 미확보'),
    ('HISTORICAL_DISTRIBUTION_INSUFFICIENT', '적격 역사분포 부족으로 산출 보류'),
    ('METHOD_NOT_SELECTED', 'PER 부적합 · 경기 고점 이익이 반복될 근거가 부족합니다.'),
    ('VALUE_RANGE_SELECTED', '경제적 선호 경계 미선택'),
    ('PREFERRED_BOUNDARY_SELECTED', '경제적 선호 경계(하단) 101원'),
])
def test_archive_decision_is_carried_with_its_exact_candidate_and_sample(outcome, expected):
    candidates_exist = outcome in {'METHOD_NOT_SELECTED', 'VALUE_RANGE_SELECTED', 'PREFERRED_BOUNDARY_SELECTED'}
    selected = outcome in {'VALUE_RANGE_SELECTED', 'PREFERRED_BOUNDARY_SELECTED'}
    side = 'LOW' if outcome == 'PREFERRED_BOUNDARY_SELECTED' else 'NONE'
    day = date(2026, 11, 30)
    sample = dict(source_kind='DART_ARCHIVE_PIT', method='DART_TRAILING_WEIGHTED_ORDINARY_BASIC_EPS',
        archive_sha256=digest('archive-identity'), target_weeks=261, valid_weeks=209 if candidates_exist else 208,
        first_valid_session='2021-12-03', last_valid_session='2026-11-27', nonpositive_weeks=12)
    quote = dict(value=100, currency='KRW', as_of=day.isoformat(), basis='regular_close',
                 source_kind='KIS_UNADJUSTED_REGULAR_CLOSE', relation_to_band='BELOW', ref_id='quote:official')
    chart = dict(value=103, currency='KRW', as_of=day.isoformat(), basis='adjusted_close', relation_to_band='INSIDE')
    filing_period = dict(method=sample['method'], period_start='2025-10-01',
                         period_end='2026-09-30', publication_date='2026-11-16')
    candidate = dict(candidate_id='accepted-range', candidate_sha256=digest('candidate'),
        quantile_band='P50_P75', currency='KRW', method_family='HISTORICAL_TRAILING_PE_QUANTILE',
        low=101, high=186, evidence_refs=['source:official', 'source:history', 'quote:official'],
        origin='OFFICIAL_PIT_WEEKLY', a_selected_tier=True, quote_basis_comparable=True, relation_to_price='BELOW',
        official_price_context=quote, chart_price_context=chart, history_sample=sample,
        current_denominator_period=filing_period)
    history = dict(currency='KRW', candidates=[candidate] if candidates_exist else [], method_conflict=False,
                   current_price={k: v for k, v in chart.items() if k != 'relation_to_band'})
    gaps = dict(denominator_status='MISSING' if outcome == 'FILING_BASIS_UNAVAILABLE' else 'QUALIFIED',
                history_status='QUALIFIED' if candidates_exist else 'INSUFFICIENT')
    diagnostics = dict(official={'PER': gaps}, provider={}, selection_limits=[],
                       arithmetic_count=int(candidates_exist), selectable_count=int(candidates_exist),
                       archive_history={'PER': sample})
    contexts = dict(active_risk_refs=[], confidence_veto_refs=[], economic_price_diagnostics=diagnostics,
                    historical_price_context=history)
    output = dict(new_buyer='ATTRACTIVE', economic_price_review=dict(
        candidate_id=candidate['candidate_id'] if selected else 'UNRESOLVED',
        preferred_boundary=side, method_reviews={'PER': dict(suitability='PRIMARY' if selected else 'UNSUITABLE',
            reason='경기 고점 이익이 반복될 근거가 부족합니다.', evidence_refs=['source:history'])}
        if candidates_exist else {}))
    assessment = SimpleNamespace(scenario=None, quality='INSUFFICIENT_EVIDENCE', reason_code='ENTRY_RANGE_UNAVAILABLE')
    projection = _economic_price_projection(contexts, output)
    assert projection['archive_outcome'] == outcome
    assert projection['archive_history']['PER'] == sample
    detail = _historical_price_row(contexts, output, assessment)
    assert expected in detail.text and sample['archive_sha256'] in detail.source_hashes
    assert f"{sample['valid_weeks']}/261주 · 2021-12-03~2026-11-27" in detail.text
    if selected:
        assert projection['candidate']['candidate_id'] == candidate['candidate_id']
        assert projection['candidate']['official_price_context'] == quote
        assert projection['candidate']['chart_price_context'] == chart
        assert projection['candidate']['current_denominator_period'] == filing_period
        assert projection['candidate']['evidence_refs'] == candidate['evidence_refs']
        assert all(k in detail.text for k in ('KIS 비조정 정규장 종가 100원', '차트 기준 2026-11-30 조정 종가 103원'))
        assert '공시 EPS 기간 2025-10-01~2026-09-30 · 공개 2026-11-16' in detail.text
    packet = SimpleNamespace(market='kr')
    base = SimpleNamespace(valuation=SimpleNamespace(currency='KRW', price=103, price_basis='adjusted_close',
        price_session=day), source_stock={})
    plan = SimpleNamespace(authorization=SimpleNamespace(security_id='kr:TEST'), rows=[detail])
    preopen = _preopen_stock(packet, plan, base, contexts, output, assessment, day.isoformat(),
        candidate if selected else None, None, None, lambda _: None, projection)
    assert preopen['economics']['selection_outcome'] == outcome
    if selected:
        assert preopen['economics']['candidate_sha256'] == candidate['candidate_sha256']
    assert preopen['economics']['price'] == (101 if side == 'LOW' else None)
    row = dict(ticker='TEST', status='COMPLETE', price='103원', economic='ATTRACTIVE', overall='HOLD',
        holder='HOLD', technical='미산출', rr='미산출', support='미산출', rr2='미산출',
        action='기술 확인 대기', action_class='WAIT', price_review=projection, preopen=preopen,
        plan_sha256=detail.acceptance_sha256, entry_quality='INSUFFICIENT_EVIDENCE')
    message = dict(message_id='TEST', text=detail.text, generation_id='RUN',
                   plan_sha256=detail.acceptance_sha256, summary_row=row)
    args = dict(market='kr', generation='RUN', subjects=['TEST'], omitted={},
                completed=day.isoformat(), cutoff='2026-11-30T16:00:00+09:00')
    summary = summary_message(messages=[message], **args)
    assert expected in summary['text']
    messages = json.loads(json.dumps([dict(message_id='MARKET_KR',text='시장 원문'),summary,message], sort_keys=True))
    verify_summary_message(messages=messages, market='kr', subjects=['TEST'], omitted={})
    prior = PreopenBase(day, 'COMPLETE', session=day, messages=messages, subjects=['TEST'],
                        rows=summary['summary_binding']['rows'])
    at = datetime.fromisoformat('2026-12-01T07:40:00+09:00')
    briefing = render_briefing('kr', preopen_window('kr', at), prior, dict(market=[],events={},coverage=[]), at)
    assert briefing[1]['base_content_sha256'] == digest(summary['text'])
    assert briefing[2]['base_content_sha256'] == digest(detail.text)
    assert summary['text'] == messages[1]['text'] and summary['text'] not in briefing[1]['text']
    assert '오늘 확인 · 장전 실제 가격 미확보' in briefing[1]['text']
    assert '기술 확인 대기' in summary['text'] and briefing[2]['text'].endswith(detail.text)


def test_archive_diagnostics_distinguish_earnings_from_book_value_and_market_price():
    def sample(exclusions, nonpositive=0):
        return dict(target_weeks=261, valid_weeks=8, nonpositive_weeks=nonpositive, exclusion_counts=exclusions)

    context = dict(economic_price_diagnostics=dict(arithmetic_count=0, selectable_count=0, selection_limits=[],
        provider={}, official={
            'PER': dict(denominator_status='NONPOSITIVE', history_status='INSUFFICIENT'),
            'PBR': dict(denominator_status='QUALIFIED', history_status='INSUFFICIENT',
                        reported_per_share={'quote_basis_comparable': False})},
        archive_history={
            'PER': sample({'UNRESOLVED_INCOMPLETE_DISCOVERY': 4, 'MISSING_DEPENDENT_FILING_ORIGINAL': 10}, 2),
            'PBR': sample({'CONFLICT_FILING_VERSION': 3, 'UNRESOLVED_DENOMINATOR_PRICE_SHARE_BASIS': 19})}))
    projection = _economic_price_projection(context, {})
    lines = _economic_price_lines(projection, compact=True)
    per = next(line for line in lines if line.startswith('PER 공시'))
    pbr = next(line for line in lines if line.startswith('PBR 공시'))
    assert all(piece in per for piece in ('현재 EPS 비양수', '비양수 분모 2주', '과거 공시 목록 미확인', '해당 버전 원문 미확보'))
    assert all(piece in pbr for piece in ('현재 공식 가격·주식 기준 미확정', '정정·원표 상충', '유효 역사 표본 부족'))
    assert '비양수' not in pbr and '원문 미확보' not in pbr
