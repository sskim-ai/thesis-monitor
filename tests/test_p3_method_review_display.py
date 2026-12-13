"""Only presentation changes; owner qualification and selection stay in force."""
from copy import deepcopy

import pytest

from app.services import valuation_method_owner as methods
from app.services.detailed_stock_message_v2 import _method_scenario_row
from app.services.investor_display import FINAL_DISPLAY_REVISION, METHOD_REVIEW_DISPLAY_REVISION
from app.services.investor_report import verify_report_bundle, write_report_bundle
from app.services.new_buyer_request_owner import semantic_input
from app.services.valuation_method_scenarios import BOOK, FY1
from tests.test_economic_method_review_v2 import fixture


def _rejected():
    return dict(method_scenario_review=dict(state='METHOD_REJECTED', candidate_id=None,
        boundary=None, rationale='현재 근거로 독립 가치 범위를 채택하지 않습니다.', counterevidence_refs=[]))


@pytest.mark.parametrize('propose,reason', [
    (False, '모델 미제안 (방법 부적합)'),
    (True, '계산을 통과한 후보가 있으나'),
])
def test_unselected_outcomes_from_verified_owner(tmp_path, propose, reason):
    request, _, _ = fixture(tmp_path, propose=propose)
    context = semantic_input(request)
    output = _rejected()
    baseline = _method_scenario_row(context, output, display_revision=FINAL_DISPLAY_REVISION)
    new = _method_scenario_row(context, output, display_revision=METHOD_REVIEW_DISPLAY_REVISION)
    assert reason in new.text and reason not in baseline.text
    assert '분모 원천 자료 미확보' in new.text
    assert baseline.source_hashes == new.source_hashes
    assert baseline.numeric_registry_keys == new.numeric_registry_keys == ()
    assert methods.projection(context, output)['preferred_value'] is None
    assert _method_scenario_row(context, output) == baseline


@pytest.mark.parametrize('status,reason,expected', [
    ('INSUFFICIENT_EVIDENCE', None, '대표성 또는 가정 근거 부족'),
    ('PROPOSAL_EXCLUDED', 'valuation_economic_assumptions_incompatible', '산식 조건을 충족하지 않음'),
    ('REVIEW_SOURCE_RESTRICTED', 'SOURCE_USE_RESTRICTED', '기존 근거 사용 범위 제한'),
])
def test_audit_display_does_not_reclassify_a_reason(status, reason, expected):
    row = dict(method_id=BOOK, state=status, rationale='공시상 이익 대표성이 확인되지 않습니다.',
               reasons=[reason] if reason else [])
    value = dict(candidate=None, selection=_rejected()['method_scenario_review'], method_review_audit=[row])
    before = deepcopy(value)
    assert expected in '\n'.join(methods.presentation_lines(value, explain_outcome=True))
    assert methods.numeric_registry(value) == [] and value == before


@pytest.mark.parametrize('status', ['VALUE_RANGE_ONLY', 'CONDITIONAL_PREFERRED'])
def test_other_unavailable_family_does_not_override_owned_book_scenario(tmp_path, status):
    request, _, _ = fixture(tmp_path, propose=True)
    context = semantic_input(request)
    candidate, = context['valuation_method_catalog']['candidates']
    output = dict(method_scenario_review=dict(state=status, candidate_id=candidate['candidate_id'],
        boundary='low' if status == 'CONDITIONAL_PREFERRED' else None,
        rationale='사업 리스크를 고려해 조건부 범위를 검토합니다.', counterevidence_refs=['business:n']))
    value = methods.projection(context, output)
    new = _method_scenario_row(context, output, display_revision=METHOD_REVIEW_DISPLAY_REVISION)
    old = _method_scenario_row(context, output)
    assert set(new.numeric_registry_keys) == set(old.numeric_registry_keys)
    assert 'FY1 이익법: 적격 주당 분모 미확보' in new.text
    assert '분모 출처:' in new.text and '주당 기준값:' in new.text
    assert value['prices'] == {'low': 3.2, 'base': 4.0, 'high': 4.8}
    assert value['preferred_value'] == (3.2 if status == 'CONDITIONAL_PREFERRED' else None)
    assert not value['action_authority']
    assert value['method_review_audit'][0]['method_id'] == FY1


def test_new_detail_passes_to_html_bundle_and_cold_readback(tmp_path):
    request, _, _ = fixture(tmp_path, propose=True)
    row = _method_scenario_row(semantic_input(request), _rejected(),
                               display_revision=METHOD_REVIEW_DISPLAY_REVISION)
    messages = [dict(message_id='AAPL', text=row.text,
        report_row=dict(status='COMPLETE', valuation_history_policy='CURRENT_MULTIPLES_ONLY_V1'),
        report_detail=dict(sections=[row.model_dump(mode='json')]))]
    output = tmp_path / 'report'
    receipt = write_report_bundle(output, messages, report_context=dict(
        market='us', kind='research', generation='method-review-display', completed='2026-12-11'))
    assert verify_report_bundle(output, receipt, messages) == receipt
    html = (output / receipt['files']['html']['path']).read_text()
    assert '계산을 통과한 후보가 있으나' in html
