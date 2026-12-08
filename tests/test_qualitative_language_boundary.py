"""Qualitative labels, per-unit grammar and line breaks preserve numeric guards."""
from copy import deepcopy

import pytest

from app.services.core_business_risk_explanations import validate_business_assessment
from app.services.new_buyer_v2_contract import technical_reason
from scripts.m12cq_two_pass_contract import _eligible_pass_a_evidence, pass_a_leakage_scan


def assessment(reason):
    return dict(facets=[dict(facet='PROFIT_ENGINE', reason=reason,
                            evidence_refs=['reported:business'])], risk_materiality=[])


def accept_core(reason):
    value = assessment(reason)
    original = deepcopy(value)
    result = validate_business_assessment(value, observed={}, allowed={'reported:business'},
                                         classes={}, adverse={})
    assert result == original == value
    return result


@pytest.mark.parametrize('reason', [
    'B2B 사업의 매출 구성이 개선됐다.',
    'B2C 소비자 사업과 D2C 판매망의 투자 부담을 구분한다.',
    'C2C 거래 플랫폼의 수수료 사업을 검토했다.',
    '3D 장비의 경쟁력은 확인되나 수익 기여는 미확인이다.',
    'FY1 추정 이익은 실제 보고 이익과 구분한다.',
    'b2b 사업과 fy1 추정의 의미를 구분한다.',
])
def test_core_business_labels_are_not_numeric_claims(reason):
    accept_core(reason)


@pytest.mark.parametrize('reason', [
    'B2B 매출이 20% 증가했다.', 'FY1 EPS는 10달러다.', '3D 매출은 500억원이다.',
    'FY2027 실적을 확정했다.', '매출이 ３배 늘었다.', 'B2B2 사업이 성장했다.',
    '13D 보고서의 수치를 새로 계산했다.', 'B2B_20 매출이다.',
])
def test_core_labels_never_hide_values_or_unrecognized_numeric_tokens(reason):
    with pytest.raises(ValueError, match='core_business_reason_needs_qualitative_text'):
        accept_core(reason)


@pytest.mark.parametrize('text', [
    'Revenue per employee increased.', 'Orders per active customer improved.',
    'Cost per subscriber decreased.', 'Sales per paying user increased.',
    'REVENUE PER CUSTOMER increased.', 'Reported production per megawatt improved.',
    'Reported output per vehicle was stable.', 'Revenue per Digital Services Active Customer increased.',
    'The reported per-share comparison is distinct from valuation.',
])
def test_per_unit_evidence_survives_price_blind_input_filter(text):
    evidence = dict(ref_id='reported:business', category='earnings', excerpt=text)
    assert _eligible_pass_a_evidence(evidence)
    assert pass_a_leakage_scan([evidence])['status'] == 'PASS'


@pytest.mark.parametrize('text', [
    'PER is low.', 'per is 17 per share.', 'PBR improved.', 'P/E declined.', 'P/B is high.',
    'Revenue per employee rose and the price target increased.',
    'Cost per customer fell while current price increased.',
    'PER and cost per unit both declined.',
    'Revenue per customer rose; valuation multiple declined.',
])
def test_valuation_tokens_and_price_leaks_remain_prohibited(text):
    evidence = dict(ref_id='reported:business', category='earnings', excerpt=text)
    assert not _eligible_pass_a_evidence(evidence)
    assert pass_a_leakage_scan([evidence])['status'] == 'FAIL'


def test_numeric_price_keys_and_foreign_refs_are_not_licensed_by_business_grammar():
    value = dict(ref_id='reported:business', category='earnings',
                 excerpt='Revenue per employee increased.', current_price=100)
    assert not _eligible_pass_a_evidence(value)
    value.pop('current_price')
    value['ref_id'] = 'canonical:price:company'
    assert not _eligible_pass_a_evidence(value)


@pytest.mark.parametrize('text', [
    'RSI14 모멘텀은 회복 중이다.\nMA144 방향의 확인이 더 필요하다.',
    'MACD 개선은 관측됐다.\r\nBB_50_2.25_UPPER 부담은 남아 있다.',
    '일봉은 회복했다.\n\n주봉의 추세는 혼재한다.',
])
def test_technical_line_breaks_preserve_original_prose(text):
    assert technical_reason(text, []) == text


@pytest.mark.parametrize('text', [
    'RSI14가\n70으로 상승했다.', '목표가는\n100달러다.', '손익비는\n2배다.',
    '지표는 개선됐고 매수\n주문이 필요하다.',
    'MA144가 30% 상승했다.\n추가 개선이 기대된다.',
])
def test_line_breaks_never_hide_numeric_claims_or_order_language(text):
    with pytest.raises(ValueError):
        technical_reason(text, [])


def test_b2_closed_schema_and_semantic_path_preserve_qualitative_line_breaks():
    from test_c58_native_model_delivery import bound_b_input, native_case, b2_with_native, outputs
    from app.services import new_buyer_request_owner as b2

    context, _, _ = bound_b_input(native_case('us'))
    request = b2_with_native(context)
    output = outputs(request)[0]
    original = 'RSI14 모멘텀은 회복 중이다.\nMA144 방향의 확인이 더 필요하다.'
    output['technical_assessment']['reason'] = original
    receipt = b2.validate_result(dict(new_buyer_shadow=output), request,
                                expected_request_sha256=request['request_sha256'])
    assert receipt['status'] == 'PASS', receipt
    assert output['technical_assessment']['reason'] == original
