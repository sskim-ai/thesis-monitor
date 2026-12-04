"""Source/display and partial-result regressions from the KR timeout review."""
from copy import deepcopy
from datetime import date, timedelta

import pytest

from app.services.business_quality_guidance import BUSINESS_QUALITY_GUIDANCE
from app.services.detailed_stock_message_v2 import (
    _cited_filing_rows, _cited_official_values, _official_value_line,
)
from app.services.filing_excerpt_display import ordinary_filing_quote, qualitative_filing_excerpt
from app.services.monitoring_summary import summary_message, telegram_message_parts, verify_summary_message
from app.services.new_buyer_v2_contract import (
    BUSINESS_METHOD_PROMPT_SUFFIX, QUALITY_CONTEXT_PROMPT_SUFFIX, prompt_for,
)
from app.services.regular_summary_presentation import (
    REGULAR_ACTION_SUMMARY, REGULAR_ACTION_SUMMARY_V2, project_regular_summary,
)
from app.services.unified_snapshot_contract import digest
from scripts import m12ds_r4_r4_schemas as schemas
from tests.test_regular_action_summary import _market, _roster, MARKET, GENERATION, SESSION, CUTOFF
from tests.test_step2_quality_summary import _detail


CAUSAL = ('DRAM은 AI향 서버 DRAM 제품 중심으로 판매를 확대하여 출하량은 10% 수준에서 증가하였으며, '
          'ASP는 HBM4 판매 비중 확대로 20% 후반 상승하였습니다. 다만 수요 지속성은 확인이 필요합니다.')


def test_source_approximation_product_and_counterclause_survive_without_point_numbers():
    args = dict(dart=True, classification='MANAGEMENT_EXPLANATION')
    assert qualitative_filing_excerpt(CAUSAL, **args) is None  # frozen prior rendering
    rendered = qualitative_filing_excerpt(CAUSAL, **args, preserve_approximation=True)
    assert '출하량은 공시상 근사 폭으로 증가' in rendered
    assert 'HBM4 판매 비중 확대로 공시상 범위의 폭으로 상승' in rendered
    assert rendered.endswith('다만 수요 지속성은 확인이 필요합니다.')
    assert '10%' not in rendered and '20%' not in rendered
    assert ordinary_filing_quote('HBM4 제품의 판매 비중이 높아졌다.', dart=True, product_labels=True)
    assert not ordinary_filing_quote('EPS12와 배수가 증가했다.', dart=True, product_labels=True)


@pytest.mark.parametrize('text', [
    '출하량은 -10% 수준에서 증가했다.', '출하량은 0% 수준에서 증가했다.',
    '출하량은 10%~20% 수준에서 증가했다.', '출하량은 10% 이상 수준에서 증가했다.',
    'HBM4 제품 출하량은 10% 수준에서 증가하고 인력은 45명이다.',
])
def test_unknown_amount_signed_range_or_residual_count_is_not_authorized(text):
    assert qualitative_filing_excerpt(text, dart=True, classification='MANAGEMENT_EXPLANATION',
                                      preserve_approximation=True) is None


def test_new_filing_display_is_versioned_and_exact_source_bound():
    observation = dict(classification='MANAGEMENT_EXPLANATION', source_document_id='filing',
        raw_artifact_sha256='a' * 64, excerpt=CAUSAL, document='분기보고서',
        filing_date='2026-11-16', section='사업의 내용', report_end='2026-09-30',
        statement_basis='consolidated')
    ref = digest(observation)
    item = dict(kind='DART_BUSINESS_EXCERPT_CONTEXT_ONLY', ref_id=ref, observation=observation)
    source = dict(packet=dict(stocks=[dict(reported_filing_context=[item])]))
    context = dict(economic_context=dict(observations=[deepcopy(item)]), prompt_version=BUSINESS_METHOD_PROMPT_SUFFIX)
    output = dict(valuation_context=dict(business_evidence_refs=[ref]))
    before, = _cited_filing_rows(context, output, source)
    assert '표시 보류' in before.text
    context['prompt_version'] += QUALITY_CONTEXT_PROMPT_SUFFIX
    after, = _cited_filing_rows(context, output, source)
    assert '회사 설명 요지' in after.text and '표시 보류' not in after.text
    assert after.source_fact_ids == (ref,) and after.source_hashes == (ref, 'a' * 64)
    assert not after.numeric_registry_keys
    source['packet']['stocks'][0]['reported_filing_context'][0]['observation']['excerpt'] += ' 임의 변경'
    assert _cited_filing_rows(context, output, source) == []


def _book_data():
    return dict(denominator_status='QUALIFIED', reported_per_share=dict(
        value=12345.5, currency='KRW', method='DART_COMMON_PARENT_EQUITY_OVER_END_OUTSTANDING',
        period_start='2026-09-30', period_end='2026-09-30', publication_date='2026-11-16',
        occurrence_ids=['valuation-occurrence:book'], evidence_refs=['raw-file-hash'],
        quote_basis_comparable=False))


def test_qualified_source_bps_is_visible_without_model_citation_or_current_pbr():
    source = _book_data()
    diagnostics = dict(official=dict(PBR=source))
    assert _cited_official_values(diagnostics, {}) == []
    row, = _cited_official_values(diagnostics, {}, qualified_source_display=True)
    text = _official_value_line(row)
    assert '기말 보통주 BPS 12,346' in text and '(2026-09-30, 공시일' in text
    assert '검증된 공시 분모 참고' in text and '현재 배수 미산출' in text
    assert '배' not in text.replace('현재 배수 미산출', '')
    assert row['source_display_only'] and row['occurrence_ids'] == source['reported_per_share']['occurrence_ids']
    assert source == _book_data()  # no mutation of frozen input or model refs


@pytest.mark.parametrize('change', [
    {'denominator_status': 'BASIS_UNRESOLVED'}, {'reported_per_share': {}},
    {'reported_per_share': dict(_book_data()['reported_per_share'], occurrence_ids=[])},
    {'reported_per_share': dict(_book_data()['reported_per_share'], value=0)},
])
def test_unqualified_or_unbound_denominator_stays_hidden(change):
    data = dict(_book_data(), **change)
    assert _cited_official_values(dict(official=dict(PBR=data)), {}, qualified_source_display=True) == []


def test_source_only_book_display_survives_accepted_detail_and_summary_validation(monkeypatch):
    from app.services import production_message_renderer as renderer
    from app.services.vnext_execution_profile import SOL_HIGH_V1
    from tests.test_c44_renderer_replay import synthetic_renderer_case
    from tests.test_c61_economic_judgment import outputs
    from tests.test_step2_filing_quality import source as filing_fixture

    def configure(data, subject):
        subject['economic_context'] = dict(observations=[], relationships=[])
        book = _book_data()
        book['reported_per_share'].update(currency='USD', value=2.5,
            method='SAME_INSTANT_COMMON_EQUITY_OVER_OUTSTANDING')
        subject['official_price_diagnostics'] = {
            'PER': dict(denominator_status='MISSING', history_status='MISSING', reasons=[]),
            'PBR': dict(book, history_status='MISSING', reasons=['PRICE_BASIS_CONFLICT']),
        }

    def choose(request):
        response = next(row for row in outputs(request) if row['new_buyer'] == 'ATTRACTIVE')
        response['official_valuation_refs'] = {key: [] for key in response['official_valuation_refs']}
        return response

    session, ticker, accepted, result, request = synthetic_renderer_case('us', filing_view=filing_fixture(),
        configure_b2=configure, choose_response=choose)
    monkeypatch.setattr(renderer, 'stock_plan', lambda *_: accepted)
    detail = renderer.stock_message(session, ticker, result, execution_profile=SOL_HIGH_V1, include_summary=True)
    assert QUALITY_CONTEXT_PROMPT_SUFFIX in request['provider_request']['input']['prompt_version']
    assert '검증된 공시 분모 참고' in detail['text'] and '현재 배수 미산출' in detail['text']
    refs = detail['summary_row']['price_review']['official_values'][0]
    assert refs['source_display_only'] and refs['occurrence_ids'] == ['valuation-occurrence:book']
    summary = summary_message(market='us', generation=detail['generation_id'], subjects=[ticker],
        messages=[detail], omitted={}, completed=SESSION, cutoff=CUTOFF)
    verify_summary_message(messages=[dict(message_id='MARKET_US'), summary, detail],
                           market='us', subjects=[ticker], omitted={})


def test_300_second_b2_authorization_reaches_full_detail_owner_without_downcast(monkeypatch):
    from app.services import production_message_renderer as renderer
    from app.services.production_b2_execution import authorize_b2
    from app.services.vnext_execution_profile import SOL_HIGH_V2
    from tests.test_c44_renderer_replay import synthetic_renderer_case

    session, ticker, accepted, row, request = synthetic_renderer_case('us')
    prior = row['authorization']
    auth = authorize_b2(request, execution_profile=SOL_HIGH_V2, **{
        key: prior[key] for key in ('generation_id', 'source_generation_id', 'source_envelope_sha256',
            'owner_sha256', 'core_sha256', 'pass_a_sha256', 'pass_b_sha256')})
    row['authorization'] = auth.model_dump(mode='json')
    row['result']['authorization_sha256'] = digest(row['authorization'])
    monkeypatch.setattr(renderer, 'stock_plan', lambda *_: accepted)
    detail = renderer.stock_message(session, ticker, row, execution_profile=SOL_HIGH_V2, include_summary=True)
    assert detail['summary_row']['status'] == 'COMPLETE'
    assert row['authorization']['timeout_seconds'] == 300


def _quality_context(subjects, *, version):
    facets = [
        dict(facet='PROFIT_ENGINE', reason='제품 구성 개선과 판매 확대가 수익 증가를 이끌었다.', evidence_refs=['driver']),
        dict(facet='CASH_AND_CAPITAL', reason='영업현금 유입이 줄고 설비투자 부담이 이어졌다.', evidence_refs=['cash']),
    ]
    cores = {t: dict(business_assessment=dict(facets=deepcopy(facets), risk_materiality=[])) for t in subjects[:2]}
    decisions = {t: dict(holder='HOLDABLE', overall_reason='사업 논지를 유지한다.',
        business_reason_refs=dict(overall=['cash']), supporting_refs=['driver']) for t in subjects[:2]}
    return project_regular_summary(market='kr', generation=GENERATION, subjects=subjects,
        roster=_roster(subjects), market_decision=MARKET, cores=cores, decisions=decisions,
        b2_rows={subjects[0]: {}}, presentation_version=version)


def test_summary_driver_priority_cash_counterpoint_and_partial_stage_have_separate_authority():
    subjects = ['000001', '000002', '000003']
    old = _quality_context(subjects, version=REGULAR_ACTION_SUMMARY)
    context = _quality_context(subjects, version=REGULAR_ACTION_SUMMARY_V2)
    assert old['stocks']['000001']['business']['refs'] == ['cash']
    assert context['stocks']['000001']['business']['refs'] == ['driver']
    assert context['stocks']['000001']['economic_check']['refs'] == ['cash']
    assert 'partials' not in old and context['partials']['000002']['accepted_stage'] == 'B'
    detail = _detail('000001', GENERATION)
    market = _market()
    omitted = {'000002': dict(status='B2_UNISSUED_TIMEOUT', attempts=1, retry_not_attempted='NOT_ATTEMPTED_DEADLINE'),
               '000003': dict(status='CORE_NOT_ATTEMPTED_BUDGET', attempts=0)}
    summary = summary_message(market='kr', generation=GENERATION, subjects=subjects, messages=[detail],
        omitted=omitted, completed=SESSION, cutoff=CUTOFF, market_message=market,
        presentation_version=REGULAR_ACTION_SUMMARY_V2, regular_context=context)
    text = summary['text']
    assert text.index('사업 · 제품 구성') < text.index('점검 · 영업현금')
    assert 'B 단계 수락자료 보존 · 최종 종목 판단 미완료' in text
    assert '남은 재시도 미실행 · 보호 일정·실행 마감' in text
    assert 'CORE 미시도 (실행 계획 호출 한도)' in text
    assert text.count('기업 평가') == 1 and '분석 완료 1/3' in text
    assert all(len(p.encode('utf-16-le')) // 2 <= 4096 for p in telegram_message_parts(summary))
    verify_summary_message(messages=[market, summary, detail], market='kr', subjects=subjects, omitted=omitted)
    corrupt = deepcopy(context)
    corrupt['partials']['000002']['final_judgment'] = True
    with pytest.raises(ValueError, match='partial_stage'):
        summary_message(market='kr', generation=GENERATION, subjects=subjects, messages=[detail],
            omitted=omitted, completed=SESSION, cutoff=CUTOFF, market_message=market,
            presentation_version=REGULAR_ACTION_SUMMARY_V2, regular_context=corrupt)


def test_shared_guidance_is_in_all_model_stages_without_new_evidence_authority():
    for prompt in (schemas.CORE_PROMPT, schemas.A_BUSINESS_GUIDANCE, schemas.B_PROMPT):
        assert BUSINESS_QUALITY_GUIDANCE in prompt
    assert BUSINESS_QUALITY_GUIDANCE not in prompt_for({})
    assert BUSINESS_QUALITY_GUIDANCE in prompt_for(dict(prompt_version=QUALITY_CONTEXT_PROMPT_SUFFIX))
    assert 'not an insurer' in BUSINESS_QUALITY_GUIDANCE
    assert 'Do not infer backlog' in BUSINESS_QUALITY_GUIDANCE
    assert 'without creating a new directional claim' in BUSINESS_QUALITY_GUIDANCE


def test_preopen_completion_removes_only_effective_partial_marker_and_preserves_base(tmp_path):
    from app.services.preopen_base import read_preopen_base
    from app.services.preopen_briefing import effective_view
    from app.services.unified_run_artifacts import durable_json
    from tests.test_preopen_base import _terminal

    first = dict(_detail('EXISTING', 'ignored'), text='기존 상세')
    cycle, terminal = _terminal(tmp_path, market='kr', session=SESSION, details=[first],
                               omitted={'RETRY': dict(status='B2_UNISSUED_TIMEOUT')})
    binding = terminal['child_binding']
    generation = binding['run_id']
    subjects = ('EXISTING', 'RETRY')
    partial_core = dict(business_assessment=dict(facets=[dict(facet='PROFIT_ENGINE',
        reason='제품 구성이 개선됐다.', evidence_refs=['filing'])], risk_materiality=[]))
    context = project_regular_summary(market='kr', generation=generation, subjects=subjects,
        roster=_roster(subjects, generation), market_decision=MARKET,
        cores={'RETRY': partial_core}, decisions={'RETRY': dict(holder='HOLDABLE')},
        b2_rows={'EXISTING': {}}, presentation_version=REGULAR_ACTION_SUMMARY_V2)
    market = terminal['messages'][0]
    base_summary = summary_message(market='kr', generation=generation, subjects=subjects,
        messages=terminal['messages'][2:], omitted=terminal['unissued'], completed=SESSION,
        cutoff=binding['cutoff'], market_message=market, presentation_version=REGULAR_ACTION_SUMMARY_V2,
        regular_context=context)
    base_summary.update(NO_SEND=True, telegram_parts=telegram_message_parts(base_summary))
    messages = [market, base_summary, terminal['messages'][2]]
    for message in messages:
        message['snapshot_sha256'] = 'c' * 64
    binding['summary_presentation_version'] = REGULAR_ACTION_SUMMARY_V2
    terminal.update(messages=messages, messages_sha256=digest(messages))
    durable_json(cycle / 'terminal.json', terminal)
    before = (cycle / 'terminal.json').read_bytes()
    base = read_preopen_base(tmp_path, 'kr', date.fromisoformat(SESSION))
    assert base.is_current
    detail = _detail('RETRY', generation)
    detail.update(NO_SEND=True, status='PASS', text='후속 수락 상세', snapshot_sha256='c' * 64,
                  content_sha256=digest('후속 수락 상세'))
    view = effective_view('kr', base, {'RETRY': dict(status='RENDERED_COMPLETED', message=detail,
                           completed_at=(base.cutoff + timedelta(minutes=15)).isoformat())})
    projected = view.messages[1]['summary_binding']['regular_context']
    assert projected['partials'] == {} and context['partials']['RETRY']['accepted_stage'] == 'B'
    assert projected['stocks']['RETRY']['business']['text'] == '제품 구성이 개선됐다.'
    assert view.metadata['effective_completed'] == 2
    assert '중간 결과 ·' not in view.messages[1]['text']
    assert (cycle / 'terminal.json').read_bytes() == before


def test_preopen_upstream_failure_is_disclosed_without_fabricated_completion(tmp_path):
    from zoneinfo import ZoneInfo
    from app.services.preopen_base import read_preopen_base
    from app.services.preopen_briefing import effective_view, _supplement_line
    from app.services.preopen_summary import _omission
    from tests.test_preopen_base import _terminal

    _terminal(tmp_path, market='kr', session=SESSION, details=[dict(_detail('DONE', 'ignored'), text='기존')],
              omitted={'CORE_MISSING': dict(status='CORE_UNISSUED_TIMEOUT')})
    base = read_preopen_base(tmp_path, 'kr', date.fromisoformat(SESSION))
    original = deepcopy(base.messages)
    view = effective_view('kr', base, {'CORE_MISSING': dict(status='EARLIER_STAGE_CONTINUATION_UNAVAILABLE',
        recovery=dict(earliest_missing_stage='CORE', remaining_stages=['CORE', 'A', 'B', 'B2'],
                      private_path='/private/operating/path'))})
    info = view.supplements['CORE_MISSING']
    assert info == dict(status='EARLIER_STAGE_CONTINUATION_UNAVAILABLE', earliest_missing_stage='CORE')
    assert '첫 미완료 CORE' in _supplement_line(info, base, ZoneInfo('Asia/Seoul'), 'KST')
    assert view.messages == original and view.metadata['rendered_completed'] == 0
    assert '미시도' in _omission('B_NOT_ATTEMPTED_DEADLINE')
    assert '시간 초과' not in _omission('B_NOT_ATTEMPTED_DEADLINE')
