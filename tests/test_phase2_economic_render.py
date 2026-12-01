"""Accepted synthetic B2 decision through the production detail, frozen Summary and preopen."""
from datetime import date, datetime
import json

import pytest

from app.services import production_message_renderer as renderer
from app.services.monitoring_summary import summary_message, verify_summary_message
from app.services.new_buyer_input_owner import historical_price_context
from app.services.preopen_base import PreopenBase
from app.services.preopen_briefing import preopen_window, render_briefing
from app.services.vnext_execution_profile import SOL_HIGH_V1
from tests.test_c44_renderer_replay import synthetic_renderer_case
from tests.test_c61_economic_judgment import outputs
from tests.test_c63_historical_price_context import context as historical_fixture


@pytest.mark.parametrize('selection,side,expected', [
    ('NO_CANDIDATES', 'NONE', '역사배수 미확보'),
    ('DECLINE', 'NONE', '검토 후 가치 시나리오 미선택'),
    ('SELECT', 'NONE', '경제적 선호 경계 미선택'),
    ('SELECT', 'LOW', '경제적 선호 경계(하단) $120.00'),
    ('SELECT', 'HIGH', '경제적 선호 경계(상단) $160.00'),
])
def test_frozen_decision_through_summary_and_next_open(monkeypatch, selection, side, expected):
    business_ref = 'source:business-observation'
    business_reason = '제품 구성이 바뀌며 보고 이익의 변동성이 커졌습니다.'
    method_reason = '현금 전환과 이익의 지속성을 함께 확인해야 합니다.'

    def configure(data, subject):
        subject['economic_context'] = dict(observations=[dict(ref_id=business_ref,
            kind='REPORTED_COMPARISON', as_of='2026-09-30',
            observation=dict(metric='revenue', current_value=120, prior_comparable_value=100, currency='USD'))],
            relationships=[], business_assessment=dict(facets=[dict(facet='EARNINGS_QUALITY',
                reason=business_reason, evidence_refs=[business_ref])], risk_materiality=[]))
        subject['official_price_diagnostics'] = {method: dict(denominator_status='QUALIFIED',
            history_status='MISSING' if selection=='NO_CANDIDATES' else 'QUALIFIED', reasons=[])
            for method in ('PER', 'PBR')}
        if selection == 'NO_CANDIDATES':
            subject['official_price_diagnostics']['PER']['filing_observations'] = [dict(
                metric='diluted_eps', value=-0.48, unit='USD/shares', period_start='2026-07-01',
                period_end='2026-09-30', publication_date='2026-10-28', occurrence_id='occ:quarter',
                primary_sha256='a'*64)]
            subject['official_price_diagnostics']['PBR']['reported_per_share'] = dict(
                method='SAME_INSTANT_COMMON_EQUITY_OVER_OUTSTANDING', value=2.5, currency='USD',
                period_end='2026-09-30', publication_date='2026-10-28', occurrence_ids=['occ:equity','occ:shares'],
                evidence_refs=['a'*64], quote_basis_comparable=True, simple_multiple=4)
        else:
            source = historical_fixture(subject['current_price'], subject['ticker'], both=False)
            historical = historical_price_context(source)
            for candidate in historical['candidates']:
                candidate.update(origin='CANONICAL_HISTORICAL', quote_basis_comparable=True)
            subject['historical_price_context'] = historical

    def choose(req):
        response = next(r for r in outputs(req) if r['new_buyer']=='ATTRACTIVE')
        response['economic_reason'] = '제품 수익성과 현재 평가 부담을 함께 고려했습니다.'
        context = req['provider_request']['input']
        positive = context['business_gate']['eligible_positive_core_refs_after_quality'][0]
        response['valuation_context']['business_evidence_refs'] = [positive, business_ref]
        if selection == 'NO_CANDIDATES':
            response['official_valuation_refs'] = {'PER':['occ:quarter'], 'PBR':['occ:equity','occ:shares']}
        else:
            row = context['historical_price_context']['candidates'][0]
            response['economic_price_review'] = dict(
                candidate_id=row['candidate_id'] if selection=='SELECT' else 'UNRESOLVED',
                preferred_boundary=side, method_reviews={'PER':dict(
                    suitability='PRIMARY' if selection=='SELECT' else 'UNSUITABLE',
                    reason=method_reason, evidence_refs=[business_ref, row['evidence_refs'][0]])})
        return response

    from tests.test_step2_filing_quality import source as filing_fixture
    session,ticker,accepted,result,request = synthetic_renderer_case('us', filing_view=filing_fixture(),
        configure_b2=configure, choose_response=choose)
    monkeypatch.setattr(renderer, 'stock_plan', lambda *_: accepted)
    detail=renderer.stock_message(session,ticker,result,execution_profile=SOL_HIGH_V1,include_summary=True)
    row = detail['summary_row']
    review = row['price_review']
    assert row['economic']=='ATTRACTIVE' and row['action'] in detail['text']
    assert review['business']['evidence_refs'] == [business_ref]
    assert expected in detail['text'] and business_reason in detail['text']
    if selection == 'NO_CANDIDATES':
        assert len(review['official_values']) == 2
        assert '공시 희석 EPS -$0.48 (2026-07-01~2026-09-30' in detail['text']
        assert '기말 보통주 BPS $2.50' in detail['text'] and '기준 종가로 계산한 PBR 4.00배' in detail['text']
    else:
        assert method_reason in detail['text']
        assert review['methods']['PER']['evidence_refs'][0]==business_ref
    if selection=='SELECT':
        candidate = request['provider_request']['input']['historical_price_context']['candidates'][0]
        assert {k: candidate[k] for k in review['candidate']} == review['candidate']
        assert row['preopen']['economics']['candidate_id'] == candidate['candidate_id']
        assert row['preopen']['economics']['price'] == (None if side=='NONE' else candidate[side.lower()])
        assert '기존 적격 역사배수 PER 참고' in detail['text']
        assert '조건부 경제적 가치 시나리오(기존 적격 역사배수 PER) $120.00–$160.00' in detail['text']

    # Storage sorts JSON keys. Replay through the actual Summary verifier and pre-open view.
    omitted = {'OTHER': {'status':'B2_UNISSUED_TIMEOUT'}}
    subjects = (ticker, 'OTHER')
    day = date(2026,11,23)
    args=dict(market='us', subjects=subjects, omitted=omitted, generation=detail['generation_id'],
              completed=day.isoformat(), cutoff='2026-11-23T17:10:00-05:00')
    summary = summary_message(messages=[detail],**args)
    market = dict(message_id='MARKET_US', text='시장 원문')
    messages = json.loads(json.dumps([market, summary, detail], sort_keys=True))
    verify_summary_message(messages=messages, market='us', subjects=subjects, omitted=omitted)
    assert expected in summary['text'] and business_reason in summary['text']
    if selection == 'NO_CANDIDATES':
        assert '기준 종가로 계산한 PBR 4.00배' in summary['text'] and '공시 희석 EPS -$0.48' in summary['text']
    assert f"가격 검토 완료 1종목 · 가치 시나리오 채택 {int(selection=='SELECT')} · 선호 경계 선택 {int(side!='NONE')}" in summary['text']
    base = PreopenBase(day,'PARTIAL',session=day,messages=messages,subjects=subjects,
                       rows=summary['summary_binding']['rows'])
    at = datetime.fromisoformat('2026-11-24T08:50:00-05:00')
    opened=render_briefing('us',preopen_window('us',at),base,dict(market=[],events={},coverage=[]),at)
    assert summary['text'] in opened[1]['text'] and detail['text'] in opened[2]['text']
    assert row['action'] in summary['text'] and 'OTHER — B2 타임아웃' in opened[1]['text']


def test_restricted_price_cites_gate_separately_from_method_suitability():
    from types import SimpleNamespace
    from app.services.detailed_stock_message_v2 import _economic_price_projection, _historical_price_row
    from app.services.new_buyer_request_owner import economic_price_diagnostics
    from tests.test_c63_historical_price_context import request

    req = request(risk=True)
    context = req['provider_request']['input']
    official = {method: dict(denominator_status='QUALIFIED', history_status='QUALIFIED', reasons=[])
                for method in ('PER', 'PBR')}
    context['economic_price_diagnostics'] = economic_price_diagnostics(official, context)
    out = next(row for row in outputs(req) if row['new_buyer']=='AVOID')
    out['economic_price_review']['method_reviews'] = {'PER': dict(suitability='SUPPORTING',
        reason='이익 변동 폭을 고려해 보조 근거로 살핍니다.', evidence_refs=['source:comparison'])}
    review = _economic_price_projection(context, out)
    assert review['arithmetic_count'] == 2 and review['selectable_count'] == 0
    detail = _historical_price_row(context, out, SimpleNamespace(scenario=None))
    assert '가격 후보 선택 제한 · 현재 중대 위험' in detail.text
    assert out['economic_price_review']['method_reviews']['PER']['reason'] in detail.text
    assert '검토 후 가치 시나리오 미선택' not in detail.text


def test_cited_method_preserves_filing_subject_amount_and_registered_units():
    from app.services.detailed_stock_message_v2 import _cited_filing_rows
    from tests.test_step2_filing_quality import economy, source

    filing = source()
    economic = economy(filing)
    ref = next(row['ref_id'] for row in economic['observations'] if row['kind']=='REPORTED_SEGMENT_CONTEXT_ONLY')
    out = dict(valuation_context=dict(business_evidence_refs=[]),
               economic_price_review=dict(method_reviews={'PER':dict(evidence_refs=[ref])}))
    row, = _cited_filing_rows({'economic_context': economic}, out, filing)
    assert 'Cloud' in row.text and '12,500,000 USD' in row.text and row.source_fact_ids == (ref,)
    assert row.numeric_registry_keys == (ref+':fields.segment_revenue',)


def test_shared_filing_or_one_constituent_does_not_select_combined_bps():
    from app.services.detailed_stock_message_v2 import _cited_official_values

    diagnostics = dict(official={'PBR': {'reported_per_share': dict(method='SAME_INSTANT_COMMON_EQUITY_OVER_OUTSTANDING',
        value=8.9, currency='USD', period_end='2026-09-30', publication_date='2026-11-01',
        occurrence_ids=['equity', 'shares'], evidence_refs=['same-filing'])}})
    for partial in ([], ['same-filing'], ['equity']):
        assert _cited_official_values(diagnostics, {'official_valuation_refs':{'PBR':partial}}) == []


def test_distinct_canonical_and_official_weekly_origins_keep_their_own_bands():
    from copy import deepcopy
    from types import SimpleNamespace
    from app.services.detailed_stock_message_v2 import _historical_price_row
    from app.services.new_buyer_request_owner import economic_price_diagnostics
    from app.services.unified_snapshot_contract import digest
    from tests.test_c63_historical_price_context import request

    req = request()
    context = req['provider_request']['input']
    history = context['historical_price_context']
    canonical = next(r for r in history['candidates'] if 'TRAILING_PE' in r['method_family'])
    canonical.update(origin='CANONICAL_HISTORICAL', quote_basis_comparable=True)
    weekly = deepcopy(canonical)
    weekly.update(origin='OFFICIAL_PIT_WEEKLY', candidate_id='weekly', candidate_sha256=digest('weekly'),
                  low=60, high=90, relation_to_price='ABOVE')
    history['candidates'] = [canonical, weekly]
    source = {m: dict(denominator_status='QUALIFIED', history_status='QUALIFIED', reasons=[]) for m in ('PER','PBR')}
    context['economic_price_diagnostics'] = economic_price_diagnostics(source, context)
    output = next(r for r in outputs(req) if r['new_buyer']=='ATTRACTIVE')
    output['economic_price_review'].update(candidate_id='weekly', preferred_boundary='NONE', method_reviews={})
    row = _historical_price_row(context, output, SimpleNamespace(scenario=None))
    assert '기존 적격 역사배수 PER 참고(P50–P75): $120.00–$160.00' in row.text
    assert '공시·완료장 종가 주간 이력 PER 참고(P50–P75): $60.00–$90.00' in row.text
    assert '시나리오(공시·완료장 종가 주간 이력 PER) $60.00–$90.00' in row.text
