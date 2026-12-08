"""Independent valuation limits and complete B2 prose keep their own scope."""
from copy import deepcopy

import pytest

from app.services import new_buyer_base_contract as base
from app.services import new_buyer_request_owner as request_owner
from app.services import new_buyer_v2_contract as contract
from app.services.canonical_subject_preflight import synthetic_shape_probe
from app.services.monitoring_summary import summary_message, verify_summary_message
from app.services.regular_summary_presentation import (
    REGULAR_ACTION_SUMMARY, REGULAR_ACTION_SUMMARY_V2, REGULAR_ACTION_SUMMARY_V3,
    _value_line, project_regular_summary,
)
from scripts.m12cs_r1_provider_schema import (
    project_provider_wire_schema, scan_provider_structured_output_schema,
)
from tests.test_c61_economic_judgment import request
from tests.test_newbuyer_b2_v2 import inputs
from app.services.unified_snapshot_contract import digest


def fixture(version):
    """Small fictional summary shared by regular and engine candidates."""
    ticker, generation = 'ALPHA', 'economic-summary-offline'
    row = dict(ticker=ticker, status='COMPLETE', price='$10.00', overall='HOLD', holder='HOLD',
        economic='ATTRACTIVE', technical='혼재·개선', entry_quality='CAUTION', rr='1.00배',
        support='$9–$10', rr2='교집합 없음', economic_preferred='미산출',
        action='가격 조정 대기', action_class='WAIT', plan_sha256=ticker + '-plan',
        invalidation='선택 지지 무효화선 $8.00 · 일봉 완료봉 조건',
        rr_basis='ENTRY 적격 저항 기준 · 중간 장벽 역할 미확정')
    detail = dict(message_id=ticker, generation_id=generation,
                  plan_sha256=row['plan_sha256'], summary_row=row)
    market = dict(message_id='MARKET_US', generation_id=generation, plan_sha256='market')
    roster = dict(market='us', generation=generation, rows=[dict(ticker=ticker)])
    roster['sha256'] = digest(roster)
    core = dict(business_assessment=dict(facets=[dict(facet='PROFIT_ENGINE',
        reason='수주 증가는 출하와 대금 회수의 확인이 필요합니다.', evidence_refs=['orders'])],
        risk_materiality=[]))
    context = project_regular_summary(market='us', generation=generation, subjects=(ticker,),
        roster=roster, market_decision=dict(market='US', regime='MIXED'), cores={ticker: core},
        decisions={ticker: dict(holder='HOLDABLE')}, b2_rows={ticker: {}}, presentation_version=version)
    args = dict(market='us', generation=generation, subjects=(ticker,), omitted={},
        completed='2026-12-07', cutoff='2026-12-08T00:00:00+00:00', market_message=market,
        presentation_version=version, regular_context=context)
    return [detail], market, args


def unselected_method():
    return dict(candidate=None, selection=dict(state='METHOD_REJECTED',
        rationale='적격 연간 추정은 있으나 현금 전환을 반영할 배수 가정의 근거가 부족합니다.'),
        method_review_audit=[
            dict(method_id='FY1_EPS_MULTIPLE', state='INSUFFICIENT_EVIDENCE'),
            dict(method_id='BOOK_VALUE_MULTIPLE', state='SOURCE_UNAVAILABLE')])


def history_gap():
    return dict(candidate=None, arithmetic_count=0, archive_outcome='FILING_BASIS_UNAVAILABLE',
        inputs=dict(official=dict(PER=dict(history_status='MISSING'), PBR=dict(history_status='MISSING'))))


def test_v3_uses_accepted_independent_method_reason_instead_of_historical_denominator_gap():
    details, market, args = fixture(REGULAR_ACTION_SUMMARY_V3)
    details[0]['summary_row'].update(economic_method=unselected_method(), price_review=history_gap())
    before = deepcopy(details)
    result = summary_message(messages=details, **args)
    assert '가치 · 독립 가치 시나리오 미선택 · ' + unselected_method()['selection']['rationale'] in result['text']
    assert '경제 가격 미산출 (공시 분모 기준 미확보)' not in result['text']
    assert 'PBR·PER 적격 역사분포 부족 또는 미확보' in result['text']
    assert details == before
    verify_summary_message(messages=[market, result, *details], market='us', subjects=args['subjects'], omitted={})


@pytest.mark.parametrize('version', [REGULAR_ACTION_SUMMARY, REGULAR_ACTION_SUMMARY_V2])
def test_archived_summary_versions_keep_their_existing_value_line(version):
    details, _, args = fixture(version)
    details[0]['summary_row'].update(economic_method=unselected_method(), price_review=history_gap())
    result = summary_message(messages=details, **args)
    assert '경제 가격 미산출 (공시 분모 기준 미확보)' in result['text']
    assert '독립 가치 시나리오 미선택' not in result['text']


def test_selected_historical_range_is_not_hidden_by_independent_method_decline():
    row = dict(economic_method=unselected_method(), economic_preferred='선호가 미선택')
    review = dict(candidate=dict(method_family='HISTORICAL_TRAILING_PE_QUANTILE', currency='USD',
        low=11, high=12, quote_basis_comparable=False), preferred_boundary='NONE')
    before = deepcopy((row, review))
    assert _value_line(row, review, include_method_limits=True) == _value_line(row, review)
    assert '가치 범위 $11.00–$12.00' in _value_line(row, review, include_method_limits=True)
    assert (row, review) == before


def test_selected_independent_range_and_no_owner_fallback_stay_unchanged():
    method = dict(candidate=dict(method_id='FY1_EPS_MULTIPLE', subject=dict(currency='USD')),
        state='VALUE_RANGE_ONLY', prices=dict(low=9, base=10, high=11),
        comparison=dict(state='CURRENT_PRICE_COMPARISON_QUALIFIED'))
    row = dict(economic_method=method)
    assert _value_line(row, history_gap(), include_method_limits=True) == _value_line(row, history_gap())
    assert _value_line({}, history_gap(), include_method_limits=True) == _value_line({}, history_gap())


def test_b2_prose_budget_is_wire_visible_guidance_without_a_new_acceptance_gate():
    data = deepcopy(request()['provider_request']['input'])
    data.update(step2_quality_version=1,
        prompt_version=contract.BUSINESS_METHOD_PROMPT_SUFFIX + contract.ECONOMIC_REASON_SUFFIX,
        schema_version=data['schema_version'] + contract.ECONOMIC_REASON_SUFFIX)
    prompt = contract.prompt_for(data)
    assert contract.ECONOMIC_REASON_FORMAT in prompt
    assert 'Start economic_reason with a concrete operating driver' not in prompt
    schema = contract.output_schema(data)
    before = deepcopy(schema)
    for branch in schema['anyOf']:
        field = branch['properties']['economic_reason']
        assert field['maxLength'] == 600 and field['minLength'] == 1
        assert field['description'] == contract.ECONOMIC_REASON_FORMAT
        output = synthetic_shape_probe(branch)
        output['economic_reason'] = '공' * 600
        assert not base.validate_json_schema(output, branch)
        output['economic_reason'] += '시'
        assert base.validate_json_schema(output, branch)
    wire, _ = project_provider_wire_schema(base.obj(dict(new_buyer_shadow=schema)))
    scan = scan_provider_structured_output_schema(wire)
    assert scan['status'] == 'PASS'
    assert all(branch['properties']['economic_reason']['description'] == contract.ECONOMIC_REASON_FORMAT
               for branch in wire['properties']['new_buyer_shadow']['anyOf'])
    assert schema == before


def test_legacy_short_economic_schema_does_not_gain_the_new_prose_guidance():
    data = request()['provider_request']['input']
    assert contract.ECONOMIC_REASON_FORMAT not in contract.prompt_for(data)
    for branch in contract.output_schema(data)['anyOf']:
        assert branch['properties']['economic_reason'] == dict(type='string', minLength=1, maxLength=360)


def test_frozen_step2_without_new_suffix_keeps_original_prompt_and_schema():
    data = deepcopy(request()['provider_request']['input'])
    data.update(step2_quality_version=1, prompt_version=contract.BUSINESS_METHOD_PROMPT_SUFFIX)
    prompt = contract.prompt_for(data)
    assert contract.ECONOMIC_REASON_FORMAT not in prompt
    assert 'Finish complete, concise Korean sentences well below the character limit.' in prompt
    assert 'Start economic_reason with a concrete operating driver and any evidenced counterpoint.' in prompt
    for branch in contract.output_schema(data)['anyOf']:
        assert branch['properties']['economic_reason'] == dict(type='string', minLength=1, maxLength=600)


def test_new_step2_owner_opts_into_versioned_economic_reason_and_reads_it_back():
    args = inputs()
    first = args['v1_request']
    first['subject']['economic_context'] = dict(observations=[], relationships=[])
    first['output_schema'] = base.output_schema(first['subject'])
    first['request_sha256'] = digest({k: v for k, v in first.items() if k != 'request_sha256'})
    new = request_owner.build_request(**args, step2_quality=True)
    data = request_owner.semantic_input(new)
    assert all(contract.ECONOMIC_REASON_SUFFIX in data[key] for key in ('prompt_version', 'schema_version'))
    assert contract.ECONOMIC_REASON_FORMAT in new['provider_request']['prompt']
    assert all(branch['properties']['economic_reason']['description'] == contract.ECONOMIC_REASON_FORMAT
               for branch in new['output_schema']['anyOf'])
    assert request_owner.provider_payload(new, expected_request_sha256=new['request_sha256']) == new['provider_request']
