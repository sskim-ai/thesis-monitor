from copy import deepcopy
from datetime import date

import pytest

from app.services.monitoring_summary import summary_message, telegram_message_parts, verify_summary_message
from app.services.preopen_base import read_preopen_base
from app.services.preopen_briefing import effective_view
from app.services.regular_summary_presentation import REGULAR_ACTION_SUMMARY, project_regular_summary
from app.services.unified_run_artifacts import durable_json
from app.services.unified_snapshot_contract import digest
from tests.test_phase1_finalization import both, regular
from tests.test_preopen_base import _terminal
from tests.test_step2_quality_summary import _detail

MARKET = dict(market='KR', regime='MIXED', breadth_state='관측 종목의 상승과 하락이 엇갈렸다.',
              supporting_refs=['prior-completed-observation'])
GENERATION = 'test-regular'
SESSION = '2026-12-03'
CUTOFF = '2026-12-03T07:04:05+00:00'


def _roster(subjects, generation=GENERATION):
    payload = dict(market='kr', generation=generation, rows=[dict(ticker=t, preopen=dict(
        security=dict(ticker=t, company_name=f'긴 회사명 {t} 📉 ' + '기업명' * 12,
                      canonical_company_id=f'issuer:{t}', canonical_security_id=f'sec:{t}'))) for t in subjects])
    return dict(**payload, sha256=digest(payload))


def _market(generation=GENERATION):
    return dict(message_id='MARKET_KR', generation_id=generation, plan_sha256='market-owner',
        text='수락된 시장 상세 문안', preopen_market=[dict(series='KR_GOVT_3Y', value=3.739,
            unit='pct', observed_date='2026-12-02', source_ref='rate:2026-12-02')])


def _accepted_context(subjects, roster, active):
    cores = {t: dict(business_assessment=dict(facets=[dict(facet='PROFIT_ENGINE',
        reason='제품 구성이 개선됐다. 수익 변화의 지속성은 확인되지 않았다.', evidence_refs=['public-filing'])],
        risk_materiality=[dict(assessment='CURRENT_MATERIAL',
            reason='현재 수익력이 약해졌다. 기존 계약은 완충 근거다.', evidence_refs=['risk-filing'])])) for t in active}
    decisions = {t: dict(holder='REVIEW') for t in active}
    return project_regular_summary(market='kr', generation=GENERATION, subjects=subjects, roster=roster,
        market_decision=MARKET, cores=cores, decisions=decisions, b2_rows={t: {} for t in active})


def _build(subjects, details, omitted, roster, active):
    market = _market()
    context = _accepted_context(subjects, roster, active)
    summary = summary_message(market='kr', generation=GENERATION, subjects=subjects, messages=details,
        omitted=omitted, completed=SESSION, cutoff=CUTOFF, market_message=market,
        presentation_version=REGULAR_ACTION_SUMMARY, regular_context=context)
    return [market, summary, *details]


@pytest.mark.parametrize('count', [0, 1, 8, 14, 100])
def test_regular_action_summary_preserves_symbol_order_and_full_utf16_text(count):
    subjects = [f'{i:06d}' for i in reversed(range(count))]
    omitted = {subjects[0]: {'status': 'NOT_ATTEMPTED_DEADLINE'}} if count >= 8 else {}
    active = [t for t in subjects if t not in omitted]
    details = [_detail(t, GENERATION) for t in active]
    for detail in details:
        detail['summary_row'].update(action='가격 조정 확인 대기 👩‍💻')
    originals = deepcopy(details)
    messages = _build(subjects, details, omitted, _roster(subjects), active)
    assert messages[2:] == originals
    verify_summary_message(messages=messages, market='kr', subjects=subjects, omitted=omitted,
        expected_presentation=REGULAR_ACTION_SUMMARY)
    summary = messages[1]
    text = summary['text']
    assert [row['ticker'] for row in summary['summary_binding']['rows']] == subjects
    order = [text.index(f'({ticker})') for ticker in active]
    assert order == sorted(order)
    assert all(f'({ticker})' in text for ticker in omitted)
    assert ('CORE 단독 복구 미시도 (마감)' in text) == bool(omitted)
    parts = telegram_message_parts(summary)
    assert all(len(part.encode('utf-16-le')) // 2 <= 4096 for part in parts)
    if count == 100:
        assert len(parts) > 1 and ''.join(part.split('\n', 1)[1] for part in parts) == text
    else:
        assert len(parts) == 1


def test_accepted_company_risk_and_value_are_independent_and_dated():
    subjects = ['000001', '000002', '000003', '000004']
    omitted = {subjects[-2]: {'status': 'B2_SEMANTIC_REJECTED'}, subjects[-1]: {'status': 'CORE_UNISSUED_TIMEOUT'}}
    detail, limited = (_detail(t, GENERATION) for t in subjects[:2])
    detail['summary_row'].update(overall='BUY', holder='REVIEW', support='$9–$10', rr2='$9–$9.5',
        price_review=dict(candidate=dict(method_family='HISTORICAL_TRAILING_PE_QUANTILE', currency='USD',
            low=11, high=12, quote_basis_comparable=False), preferred_boundary='NONE'))
    limited['summary_row'].update(status='UNKNOWN_LIMIT')
    messages = _build(subjects, [detail, limited], omitted, _roster(subjects), [subjects[0]])
    summary = messages[1]
    text = summary['text']
    assert '기업 평가 BUY · 신규 가격 조정 대기' in text
    assert '제품 구성이 개선됐다. 수익 변화의 지속성은 확인되지 않았다.' in text
    assert '보유 REVIEW · 현재 수익력이 약해졌다. 기존 계약은 완충 근거다.' in text
    assert text.index('시장 ·') < text.index('신규 투자자') < text.index('보유 위험') < text.index('미완료·제한\n')
    assert '국고채 3년 3.739% (2026-12-02 관측)' in text
    assert '현재 RR 1.00배 · 지지 진입 가정 RR2 $9–$9.5' in text
    assert '가치 범위 $11.00–$12.00 · 선호가 미선택 · 현재가 비교 기준 미확정' in text
    assert 'B2 응답 의미 검증 거절' in text and 'CORE 타임아웃' in text and '보유 미확인' in text
    trace = summary['summary_binding']['regular_context']['stocks'][subjects[0]]
    assert trace['holder_risk']['refs'] == ['risk-filing']
    assert trace['business']['path'].endswith('/facets/0/reason')
    summary['summary_binding']['regular_context']['stocks'][subjects[0]]['business']['text'] = '임의 근거'
    with pytest.raises(ValueError, match='summary_message_content_drift'):
        verify_summary_message(messages=messages, market='kr', subjects=subjects, omitted=omitted)


def test_regular_action_summary_is_prepared_once_and_rendered_from_same_bundle(regular, tmp_path):
    regular.session.markets = {'us': dict(MARKET, market='US')}
    regular.session.cores = {'AAA': {}}
    regular.session.brows = {'AAA': {}}
    snapshot = regular.req['snapshot']
    snapshot['collection']['monitoring_input']['source_generation_id'] = 'source'
    source_pin = digest(snapshot['collection']['monitoring_input'])
    regular.owned['source_generation_id'] = 'source'
    regular.session.source['source_generation_id'] = 'source'
    for binding in (regular.bridge.child_binding, snapshot['child_binding']):
        binding.update(summary_presentation_version=REGULAR_ACTION_SUMMARY, consumed_source_sha256=source_pin)
    pin = digest(snapshot)
    regular.req.update(snapshot_sha256=pin, configuration_sha256=digest(regular.bridge.child_binding))
    for stage in regular.req['inputs'].values():
        stage['snapshot_sha256'] = pin
    validated, rendered = both(regular, tmp_path)
    messages = rendered.output['messages']
    assert messages == validated.output['prepared_bundle']['messages']
    assert messages[1]['summary_binding']['presentation_version'] == REGULAR_ACTION_SUMMARY
    assert messages[-1]['text'] == '준비한 원문 📈\n'
    assert regular.counts['stocks'] == 1


def test_preserved_regular_version_survives_preopen_supplement_without_rewriting_base(tmp_path):
    emitted = dict(_detail('EXISTING', 'ignored'), text='기존 상세')
    cycle, terminal = _terminal(tmp_path, market='us', session=SESSION, details=[emitted],
                               omitted={'RETRY': dict(status='B2_UNISSUED_TIMEOUT')})
    binding = terminal['child_binding']
    generation = binding['run_id']
    subjects = ('EXISTING', 'RETRY')
    roster = {k: v for k, v in _roster(subjects, generation).items() if k != 'sha256'}
    roster['market'] = 'us'
    context = project_regular_summary(market='us', generation=generation, subjects=subjects,
        roster=dict(**roster, sha256=digest(roster)), market_decision=dict(MARKET, market='US'),
        cores={}, decisions={}, b2_rows={'EXISTING': {}})
    market = terminal['messages'][0]
    base_summary = summary_message(market='us', generation=generation, subjects=subjects,
        messages=terminal['messages'][2:], omitted=terminal['unissued'], completed=SESSION,
        cutoff=binding['cutoff'], market_message=market, presentation_version=REGULAR_ACTION_SUMMARY,
        regular_context=context)
    base_summary.update(NO_SEND=True, telegram_parts=telegram_message_parts(base_summary))
    messages = [market, base_summary, terminal['messages'][2]]
    for message in messages:
        message['snapshot_sha256'] = 'c' * 64
    binding['summary_presentation_version'] = REGULAR_ACTION_SUMMARY
    terminal.update(messages=messages, messages_sha256=digest(messages))
    path = cycle / 'terminal.json'
    durable_json(path, terminal)
    before = path.read_bytes()
    base = read_preopen_base(tmp_path, 'us', date.fromisoformat(SESSION))
    assert base.is_current and base.status == 'PARTIAL'
    detail = _detail('RETRY', generation)
    detail.update(NO_SEND=True, status='PASS', text='후속 수락 상세', snapshot_sha256='c' * 64,
                  content_sha256=digest('후속 수락 상세'))
    view = effective_view('us', base, {'RETRY': dict(status='RENDERED_COMPLETED', message=detail,
                          completed_at='2026-12-04T08:50:00-05:00')})
    assert view.metadata['effective_completed'] == 2 and view.metadata['base_completed'] == 1
    assert view.messages[1]['summary_binding']['regular_context'] == context
    assert path.read_bytes() == before
