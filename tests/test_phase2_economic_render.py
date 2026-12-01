"""Accepted synthetic B2 decision through the production detail, frozen Summary and preopen."""
from datetime import date, datetime
import json

import pytest

from app.services import production_message_renderer as renderer
from app.services.monitoring_summary import summary_message, verify_summary_message
from app.services.new_buyer_input_owner import historical_price_context
from app.services.new_buyer_v2_contract import BUSINESS_METHOD_PROMPT_SUFFIX, prompt_for
from app.services.preopen_base import PreopenBase
from app.services.preopen_briefing import preopen_window, render_briefing
from app.services.unified_snapshot_contract import digest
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
    model_input = request['provider_request']['input']
    assert BUSINESS_METHOD_PROMPT_SUFFIX in model_input['prompt_version']
    old_input = dict(model_input, prompt_version=model_input['prompt_version'].replace(BUSINESS_METHOD_PROMPT_SUFFIX, ''))
    assert 'concrete operating driver' in prompt_for(model_input)
    assert 'concrete operating driver' not in prompt_for(old_input)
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
        assert review['business_method_links']['PER']['evidence_refs'] == [business_ref]
        assert detail['text'].index(business_reason) < detail['text'].index(method_reason)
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
    assert summary['text'].index(business_reason) < summary['text'].index(expected)
    if selection == 'NO_CANDIDATES':
        assert '기준 종가로 계산한 PBR 4.00배' in summary['text'] and '공시 희석 EPS -$0.48' in summary['text']
    assert f"가격 검토 완료 1종목 · 가치 시나리오 채택 {int(selection=='SELECT')} · 선호 경계 선택 {int(side!='NONE')}" in summary['text']
    base = PreopenBase(day,'PARTIAL',session=day,messages=messages,subjects=subjects,
                       rows=summary['summary_binding']['rows'])
    at = datetime.fromisoformat('2026-11-24T08:50:00-05:00')
    opened=render_briefing('us',preopen_window('us',at),base,dict(market=[],events={},coverage=[]),at)
    assert opened[1]['base_content_sha256'] == digest(summary['text'])
    assert opened[2]['base_content_sha256'] == digest(detail['text'])
    assert summary['text'] == messages[1]['text'] and detail['text'] == messages[2]['text']
    assert detail['text'] in opened[2]['text'] and business_reason in opened[2]['text']
    assert row['action'] in summary['text'] and 'OTHER · 본 분석 시간 초과' in opened[1]['text']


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


def test_cited_annual_reference_keeps_annual_period_and_later_filing_date():
    from app.services.detailed_stock_message_v2 import _cited_official_values, _official_value_line

    observation = dict(metric='basic_eps', occurrence_id='earlier-year', value=1025, currency='KRW',
        period_start='2025-01-01', period_end='2025-12-31', publication_date='2026-11-16',
        xml_sha256='quarterly-filing', current_vintage_annual_reference=True)
    diagnostics = {'official': {'PER': {'filing_observations': [observation]}}}
    assert _cited_official_values(diagnostics, {'official_valuation_refs': {'PER': []}}) == []
    row, = _cited_official_values(diagnostics, {'official_valuation_refs': {'PER': ['earlier-year']}})
    text = _official_value_line(row)
    assert row['denominator'] is False
    assert '이번 공시에 기재된 FY2025 연간 참고 기본 EPS 1,025원' in text
    assert '2025-01-01~2025-12-31, 공시일 2026-11-16' in text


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


@pytest.mark.parametrize('market,metric,native,weekly', [
    ('kr', 'PER', 'denied', True),
    ('us', 'PBR', 'denied', False),
    ('us', 'PER', 'positive', False),
])
def test_registered_current_filing_through_price_selection_and_next_open(tmp_path, market, metric, native, weekly):
    """Generate the candidates and validate a synthetic reply using offline filing and history fixtures."""
    from datetime import timedelta
    from types import SimpleNamespace
    from app.services import new_buyer_request_owner as builder
    from app.services.cross_market_decision_engine_service import DecisionEvidencePacket
    from app.services.detailed_stock_message_v2 import _historical_price_row
    from app.services.monitoring_summary import accepted_stock_summary
    from app.services.unified_snapshot_contract import digest
    from tests.test_official_current_evaluability import coverage_fixture, economic_request
    from tests.test_phase2_kr_multiple_history import with_sufficient_official_history

    data = coverage_fixture(tmp_path, market=market, metric=metric, native=native,
                            history=with_sufficient_official_history if weekly else None)
    owner, _, view, _, _ = data
    request, _ = economic_request(*data)
    context = builder.provider_payload(request, expected_request_sha256=request['request_sha256'])['input']
    facts = context['qualified_usable_valuation_facts']
    assert context['valuation_evaluability']['evaluability_state'] == 'EVALUABLE'
    official_ref, = [ref for ref, fact in facts.items() if fact['source_kind']=='OFFICIAL_CURRENT_MULTIPLE']
    assert facts[official_ref]['metric'] == metric
    out = next(response for response in outputs(request) if response['new_buyer']=='ATTRACTIVE')
    selected_refs = [official_ref]
    if native=='positive':
        native_ref, = [ref for ref, fact in facts.items() if fact['source_kind']=='ATOMIC_PROVIDER_SNAPSHOT'
                       and fact['metric']==metric]
        selected_refs.append(native_ref)
    else:
        assert not any(fact['source_kind']=='ATOMIC_PROVIDER_SNAPSHOT' for fact in facts.values())
    out['valuation_context'].update(valuation_evidence_refs=selected_refs, business_evidence_refs=['business:p'])
    # The current registered fact is independent of the optional filing occurrence and historical choices.
    out['official_valuation_refs'] = {method: [] for method in out['official_valuation_refs']}
    if weekly:
        candidates = context['historical_price_context']['candidates']
        assert len(candidates)==3 and context['economic_price_diagnostics']['selectable_count']==3
        assert {r['origin'] for r in candidates} == {'OFFICIAL_PIT_WEEKLY'}
        band = next(r for r in candidates if r['quantile_band']=='P50_P75')
        out['economic_price_review'].update(candidate_id=band['candidate_id'], preferred_boundary='HIGH',
            method_reviews={metric:dict(suitability='PRIMARY', reason='현금 전환과 이익의 지속성을 반영한 조건부 범위입니다.',
                evidence_refs=[official_ref,band['evidence_refs'][0]])})
    else:
        assert context['economic_price_diagnostics']['arithmetic_count']==0

    assert builder.validate_result({'new_buyer_shadow':out}, request,
        expected_request_sha256=request['request_sha256'])['status']=='PASS'
    detail = _historical_price_row(context, out, SimpleNamespace(scenario=None, quality='INSUFFICIENT_EVIDENCE'))
    binding = facts[official_ref]
    current = binding['source_fact']['official_current_multiple']
    assert official_ref in detail.source_fact_ids
    assert (official_ref + ':' + binding['registry']['field_path']) in detail.numeric_registry_keys
    assert set(current['occurrence_ids']) <= set(detail.source_fact_ids)
    assert ('OpenDART 공시' if market=='kr' else 'SEC 공시') in detail.text
    if metric == 'PBR':
        assert '보통주 귀속 자본과 기말 주식수로 계산한 BPS' in detail.text

    # Supply the ordinary accepted Summary projection only its required B/ENTRY fixtures.
    # Price, registered source, economic decision and candidate all come from the request above.
    packet = DecisionEvidencePacket.model_validate(owner.stock['evidence_packet'])
    base_plan = SimpleNamespace(valuation=view, source_generation_id=owner.generation, source_stock=owner.stock,
        accepted_calibration=SimpleNamespace(decision=dict(overall_direction='HOLD',holder='HOLDABLE'),entries={}))
    plan = SimpleNamespace(base=base_plan, b2_request=request, b2_result={'output':{'new_buyer_shadow':out}},
        authorization=SimpleNamespace(security_id=view.security_id), rows=[detail], acceptance_sha256=detail.acceptance_sha256)
    row = accepted_stock_summary(packet, plan, None)
    review = row['price_review']
    typed, = [v for v in review['official_values'] if v.get('source_ref')==official_ref]
    assert (typed['simple_multiple'],typed['value'],typed['quote']) == (current['value'],current['denominator'],current['numerator'])
    if native == 'positive':
        assert typed['cited_snapshot']['ref'] == native_ref and 'Finnhub 보고' in detail.text
        assert typed['cited_snapshot']['value'] != typed['simple_multiple']
    if weekly:
        assert band['candidate_id']==review['candidate']['candidate_id']==row['preopen']['economics']['candidate_id']
        assert row['preopen']['economics']['price'] == band['high']
        assert '공시·완료장 종가 주간 이력' in detail.text

    ticker, day = view.ticker, view.price_session
    message = dict(message_id=ticker, text=detail.text, generation_id=view.run_id,
                   plan_sha256=detail.acceptance_sha256,summary_row=row)
    summary = summary_message(market=market, generation=view.run_id, subjects=[ticker], messages=[message],
                              omitted={}, completed=str(day), cutoff=current['source_cutoff'])
    market_msg = dict(message_id='MARKET_'+market.upper(),text='시장 원문')
    stored = json.loads(json.dumps([market_msg, summary, message], sort_keys=True))
    verify_summary_message(messages=stored,market=market,subjects=[ticker],omitted={})
    expected = next(line for line in detail.text.splitlines() if line.startswith(('SEC 공시','OpenDART 공시')))
    assert expected in summary['text']
    base = PreopenBase(day,'COMPLETE',session=day,messages=stored,subjects=[ticker], rows=summary['summary_binding']['rows'])
    for offset in range(1,9):
        at = datetime.fromisoformat(str(day+timedelta(days=offset))
            + ('T07:40:00+09:00' if market=='kr' else 'T08:50:00-04:00'))
        window = preopen_window(market,at)
        if window:
            break
    assert window.base_session==day
    opened=render_briefing(market,window,base,dict(market=[],events={},coverage=[]),at)
    assert opened[1]['base_content_sha256'] == digest(summary['text'])
    assert opened[2]['base_content_sha256'] == digest(detail.text)
    assert expected in opened[2]['text']
