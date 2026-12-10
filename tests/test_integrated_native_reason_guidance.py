"""New-generation language guidance preserves Native and old acceptance rules."""
from copy import deepcopy

import pytest

from app.services import integrated_decision_guidance as guidance
from app.services import integrated_investment_decision as integrated
from app.services import new_buyer_request_owner as buyer
from app.services import new_buyer_v2_contract as contract
from app.services.provider_native_technical import INDICATORS
from tests.test_c58_native_model_delivery import (
    BAR_DATES, b2_with_native, bound_b_input, native_case,
)
from tests.test_integrated_investment_decision import decision_fixture


@pytest.mark.parametrize('alias', ['BB50', 'BB50_MID', 'BB_50_MID', 'BB_50_2.5_MID'])
def test_short_or_wrong_setting_names_remain_rejected(alias):
    # The preserved rejection is not repaired or reaccepted.  This synthetic
    # fragment reproduces its exact unsupported-name boundary without a ticker.
    reason = f'일봉은 MA33 위의 회복을 유지하지만 {alias} 중심선 아래로 밀렸다.'
    with pytest.raises(ValueError, match='native_technical_unbound_number_reason'):
        contract.technical_reason(reason, [])


@pytest.mark.parametrize('line', ['MID', 'UPPER', 'LOWER'])
def test_full_bb_identity_is_allowed_but_no_value_can_be_appended(line):
    name = 'BB_50_2.25_' + line
    reason = f'{name}과 일봉의 가격 위치를 함께 검토한다.'
    assert contract.technical_reason(reason, []) == reason
    with pytest.raises(ValueError, match='native_technical_unbound_number_reason'):
        contract.technical_reason(reason + ' 지표값은 123이다.', [])


def test_numberless_family_names_and_all_exact_native_names_remain_qualitative():
    numberless = '볼린저밴드 중심선과 상단·하단의 위치를 함께 검토한다.'
    assert contract.technical_reason(numberless, []) == numberless
    for name in INDICATORS:
        reason = name + '의 방향을 원본 관측과 함께 해석한다.'
        assert contract.technical_reason(reason, []) == reason
    prompt = guidance.prompt_guidance()
    assert all(name in prompt for name in INDICATORS)
    assert 'not select only MID' in prompt
    assert len(INDICATORS) == 38


def test_new_guidance_keeps_every_bb_line_and_existing_buyer_request_frozen():
    context, _, _ = bound_b_input(native_case('kr'))
    request = b2_with_native(context)
    frozen = deepcopy(request)
    payload = buyer.provider_payload(request, expected_request_sha256=request['request_sha256'])
    # Fresh combined-schema annotation must not mutate a saved B2 request.
    schema = {'properties': {
        'decision': {'properties': {}},
        'new_buyer_shadow': deepcopy(request['output_schema']),
    }}
    annotated = guidance.with_reason_descriptions(schema)
    assert schema['properties']['new_buyer_shadow'] == frozen['output_schema']
    assert request == frozen
    assert buyer.provider_payload(request, expected_request_sha256=request['request_sha256']) == payload
    for period in BAR_DATES:
        original = context['native_technical_context']['periods'][period]
        copied = payload['input']['native_technical_context']['periods'][period]
        for line in ('MID', 'UPPER', 'LOWER'):
            key = 'BB_50_2.25_' + line
            assert copied['indicators'][key] == original['indicators'][key]
            assert copied['evidence_refs'][key] == original['evidence_refs'][key]
    technical = annotated['properties']['new_buyer_shadow']['anyOf'][0]['properties']['technical_assessment']
    branches = technical.get('anyOf', [technical])
    assert all(guidance.NATIVE_REASON in b['properties']['reason']['description'] for b in branches)
    # Descriptions carry generation guidance, no added properties or constraints.
    def without_descriptions(value):
        if isinstance(value, dict):
            return {k: without_descriptions(v) for k, v in value.items() if k != 'description'}
        if isinstance(value, list):
            return [without_descriptions(v) for v in value]
        return value
    assert without_descriptions(annotated) == without_descriptions(schema)


def test_combined_request_binds_guidance_without_new_action_or_readback_contract(monkeypatch):
    session, ticker = decision_fixture(monkeypatch)
    request = integrated.build(session, ticker)
    assert guidance.prompt_guidance() in request['prompt']
    company = request['schema']['properties']['decision']['properties']
    holder = company['holder_axis']
    for branch in holder.get('anyOf', [holder]):
        assert guidance.HOLDER_REASON in branch['properties']['holder_reason']['description']
    for branch in company['overall']['anyOf']:
        assert guidance.OVERALL_REASON in branch['properties']['overall_reason']['description']
    for branch in request['schema']['properties']['new_buyer_shadow']['anyOf']:
        assert guidance.ECONOMIC_REASON in branch['properties']['economic_reason']['description']
    raw = integrated._schema_sample(request['schema'])
    result = integrated.accept(session, ticker, raw, request)
    assert integrated.verify_derivation(raw, request, result)['status'] == 'PASS'
    assert result['receipt']['separate_b2_model_call'] is False
