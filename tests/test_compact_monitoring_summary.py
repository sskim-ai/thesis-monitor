from copy import deepcopy
from datetime import date

import pytest

from app.services.monitoring_summary import (
    COMPACT_SUMMARY, summary_message, summary_presentation, telegram_message_parts, verify_summary_message,
)
from app.services.preopen_base import read_preopen_base
from app.services.preopen_briefing import effective_view
from app.services.unified_run_artifacts import durable_json
from app.services.unified_snapshot_contract import digest
from tests.test_preopen_base import _terminal
from tests.test_phase1_finalization import both, regular
from tests.test_step2_quality_summary import _detail

CUTOFF = '2026-11-23T23:10:00+00:00'
SESSION = '2026-11-23'


def build_summary(subjects, details, omitted, *, version=COMPACT_SUMMARY, generation='test'):
    market = dict(message_id='MARKET_US')
    summary = summary_message(market='us', generation=generation,
        subjects=subjects, messages=details, omitted=omitted, completed=SESSION,
        cutoff=CUTOFF, presentation_version=version, market_message=market)
    return [market, summary, *details]


@pytest.mark.parametrize('count', [1, 2, 3, 4, 8, 9, 14, 15, 210])
def test_versioned_summary_has_all_subjects_and_whole_utf16_parts(count):
    subjects = [f'STOCK-{i:04d}' for i in reversed(range(count))]
    details = [_detail(ticker, 'test') for ticker in subjects]
    for item in details:
        item['summary_row']['action'] = '가격·구조 확인 🔎 조건 대기'
    originals = deepcopy(details)
    messages = build_summary(subjects, details, {})
    verify_summary_message(messages=messages, market='us', subjects=subjects, omitted={},
                           expected_presentation=COMPACT_SUMMARY)
    summary = messages[1]
    assert details == originals
    assert [row['ticker'] for row in summary['summary_binding']['rows']] == subjects
    assert [line.split(' ', 1)[0] for line in summary['text'].splitlines()
            if line.startswith('STOCK-')] == subjects
    parts = telegram_message_parts(summary)
    assert all(len(part.encode('utf-16-le')) // 2 <= 4096 for part in parts)
    if count < 16:
        assert len(parts) == 1
    else:
        assert len(parts) > 1
        bodies = [part.split('\n', 1)[1] for part in parts]
        assert all(body.endswith('\n') for body in bodies[:-1])
        assert ''.join(bodies) == summary['text']


def test_compact_preserves_a_risk_candidate_and_explicit_price_roles_and_missing_reasons():
    detail = _detail('RISK', 'test')
    row = detail['summary_row']
    row.update(economic='AVOID', holder='REVIEW', action='신규매수 회피 · 현금 부담 확인',
               support='$9–$10', rr2='$9–$9.5',
               price_review=dict(arithmetic_count=1, selectable_count=0, selection_limits=['ACTIVE_RISK'],
                   methods={'PER': dict(suitability='UNSUITABLE', reason='적자 전환으로 이익 분모가 약해졌다.')},
                   candidate=None,
                   business=dict(assessment='CURRENT_MATERIAL', reason='다음 분기 계약 해지가 현금 흐름을 압박한다.')))
    valuation = _detail('VALUE', 'test')
    valuation['summary_row'].update(economic_preferred='$11.00 이하 선호', price_review=dict(
        arithmetic_count=1, selectable_count=1, selection_limits=[], methods={},
        candidate=dict(method_family='HISTORICAL_TRAILING_PE_QUANTILE', currency='USD',
                       low=10, high=11, quote_basis_comparable=False)))
    subjects = ['FORM', 'RISK', 'TIMEOUT', 'VALUE', 'WIRE', 'LIMIT']
    limited = dict(_detail('LIMIT', 'test'))
    limited['summary_row'].update(status='UNKNOWN_LIMIT', economic=None)
    omitted = {
        'FORM': dict(status='B2_RESPONSE_FORM_FAILURE'),
        'WIRE': dict(status='B2_PROVIDER_SCHEMA_FAILURE'),
        'TIMEOUT': dict(status='CORE_UNISSUED_TIMEOUT'),
    }
    messages = build_summary(subjects, [detail, valuation, limited], omitted)
    text = messages[1]['text']
    for label in (
        '신규매수 회피 · 현금 부담 확인', '보유 REVIEW', '현재 RR 1.00배',
        '지지 진입 가정 RR2 $9–$9.5', '현재가 비교 기준 미확정',
        '현재 중대 위험 · 다음 분기 계약 해지가 현금 흐름을 압박한다.',
        'PER 부적합 · 적자 전환으로 이익 분모가 약해졌다.',
        'FORM — B2 응답 JSON 형식 오류', 'WIRE — B2 응답 전송 스키마 불일치',
        'TIMEOUT — CORE 타임아웃', 'LIMIT — 판단 자료 부족(OBSERVE) · 보유 미확인',
    ):
        assert label in text


def test_finalized_regular_bundle_binds_the_same_summary_version_in_both_stages(regular, tmp_path):
    binding = regular.bridge.child_binding
    binding['summary_presentation_version'] = COMPACT_SUMMARY
    snapshot = regular.req['snapshot']
    snapshot['child_binding']['summary_presentation_version'] = COMPACT_SUMMARY
    pin = digest(snapshot)
    regular.req.update(snapshot_sha256=pin, configuration_sha256=digest(binding))
    for stage in regular.req['inputs'].values():
        stage['snapshot_sha256'] = pin
    validated, rendered = both(regular, tmp_path)
    bundle = validated.output['prepared_bundle']
    assert bundle['render_options']['summary_presentation_version'] == COMPACT_SUMMARY
    summary = rendered.output['messages'][1]
    assert summary_presentation(summary) == COMPACT_SUMMARY
    assert summary['telegram_parts'] == telegram_message_parts(summary)
    assert bundle['messages'] == rendered.output['messages']


@pytest.mark.parametrize('version', [None, COMPACT_SUMMARY])
def test_effective_opening_pins_base_version_and_its_separate_summary_hash(tmp_path, version):
    emitted = _detail('EXISTING', 'ignored')
    emitted['text'] = '보존된 상세 문안'
    cycle, terminal = _terminal(tmp_path, market='us', session=SESSION, details=[emitted],
                               omitted={'RETRY': dict(status='B2_UNISSUED_TIMEOUT')})
    binding = terminal['child_binding']
    generation = binding['run_id']
    details = terminal['messages'][2:]
    messages = build_summary(['EXISTING', 'RETRY'], details, terminal['unissued'], version=version,
                             generation=generation)
    if version:
        binding['summary_presentation_version'] = version
    messages[0].update(text=terminal['messages'][0]['text'], plan_sha256='market', generation_id=generation, NO_SEND=True)
    messages[1].update(NO_SEND=True, telegram_parts=telegram_message_parts(messages[1]))
    for message in messages:
        message['snapshot_sha256'] = 'c' * 64
    terminal.update(messages=messages, messages_sha256=digest(messages))
    path = cycle / 'terminal.json'
    durable_json(path, terminal)
    original = path.read_bytes()
    base = read_preopen_base(tmp_path, 'us', date.fromisoformat(SESSION))
    assert base.is_current and base.status == 'PARTIAL'
    supplemented = _detail('RETRY', generation)
    supplemented.update(text='보충 문안', content_sha256=digest('보충 문안'), NO_SEND=True, status='PASS',
                        snapshot_sha256='c' * 64)
    view = effective_view('us', base, {'RETRY': dict(status='RENDERED_COMPLETED', message=supplemented,
                         completed_at='2026-11-24T08:50:00-05:00')})
    assert view.metadata['rendered_completed'] == 1
    assert summary_presentation(view.messages[1]) == version
    assert view.metadata.get('base_summary_presentation_version') == version
    assert view.metadata.get('effective_summary_presentation_version') == version
    assert view.metadata['base_summary_sha256'] != view.metadata['effective_summary_sha256']
    assert path.read_bytes() == original
    bad = deepcopy(terminal)
    bad['messages'][1]['summary_binding']['presentation_version'] = 'future-unknown'
    bad['messages_sha256'] = digest(bad['messages'])
    durable_json(path, bad)
    assert read_preopen_base(tmp_path, 'us', date.fromisoformat(SESSION)).status == 'CORRUPT'
