"""Private holder decisions must be present in, and bound to, accepted model wire."""
from copy import deepcopy

import pytest

from app.services.exact_research_holder_review import build_context, schema, validate_output
from app.services.unified_snapshot_contract import digest
from tests.test_exact_research_runtime import transport


def context_fixture():
    frame = transport(with_holder=True)
    return build_context(frame['holder_context'],frame['stock_reference'],ticker='XACT',
        completed_session='2026-11-16',analysis_as_of=frame['request_scope']['analysis_as_of'])


def reviewed_output(context, action='HOLD'):
    payload = context['projection']['context']
    return dict(review=dict(context_sha256=context['context_sha256'],state=action,
        statement='제시한 보유 목적과 사업 위험을 함께 검토한 조건부 판단입니다.',
        conditions=['실제 노출과 허용 손실, 같은 기준의 최신 가격을 확인합니다.'],
        uses=[dict(item=key,state=('CONDITIONAL' if payload[key] else 'NOT_USED'),
            reason='공시 및 현재 기술 근거와 비교하고 제공 자료의 한계를 유지합니다.')
            for key in ('user_inputs','independent_analysis','current_choices','future_scenarios')]),
        rationale='평단 자체를 기업가치나 새로운 기술적 지지로 사용하지 않습니다.',
        counterevidence=['장기 논지가 남아 있어도 최근 구조 약화와 노출 위험을 확인해야 합니다.'],
        stock_evidence_reviews=[dict(evidence_id=row['evidence_id'],disposition='CONDITIONAL',
            reason='과거 관측에 대한 해석으로 사용하며 완료 여부와 현재 가격 비교는 별도입니다.')
            for row in context['stock_reference']['evidence']],
        future_scenario_reviews=[dict(scenario_index=i,statement='이후 조건이 충족될 경우에만 가정합니다.',
            assumed_fill='HYPOTHETICAL_ONLY',unfilled='NO_TRADE',failed_before_fill='NO_TRADE')
            for i in range(len(payload['future_scenarios']))])


@pytest.mark.parametrize('action',['HOLD','ADD','REDUCE','REVIEW'])
def test_context_reaches_output_without_fixed_action_mapping(action):
    context = context_fixture()
    response = reviewed_output(context,action)
    assert validate_output(response,context) == response
    assert 'synthetic independent analysis' in str(context)
    assert context['stock_reference']['evidence'][0]['text']
    assert context['stock_reference']['current_price_authority'] is False
    assert context['stock_reference']['corporate_value_authority'] is False
    assert set(schema(context)['properties']['review']['properties']['state']['enum']) == {'HOLD','ADD','REDUCE','REVIEW'}


def test_interpretation_can_be_adopted_without_giving_price_authority():
    context = context_fixture()
    response = reviewed_output(context)
    response['stock_evidence_reviews'][0]['disposition']='ADOPT'
    response['review']['uses'][1]['state']='USED'
    validate_output(response,context)
    assert not context['stock_reference']['completion_verified']
    assert not context['stock_reference']['current_price_authority']
    response['review']['conditions']=[]
    with pytest.raises(ValueError,match='dated_reference_requires_conditions'):
        validate_output(response,context)


def test_missing_or_changed_context_and_duplicate_refs_are_rejected():
    context=context_fixture()
    response=reviewed_output(context)
    response['review']['context_sha256']='f'*64
    with pytest.raises(ValueError,match='closed_schema'):
        validate_output(response,context)
    response=reviewed_output(context)
    response['review']['uses'][1]=deepcopy(response['review']['uses'][0])
    with pytest.raises(ValueError,match='use_coverage'):
        validate_output(response,context)
    response=reviewed_output(context)
    response['stock_evidence_reviews'][0]['evidence_id']='unprovided-reference'
    with pytest.raises(ValueError,match='closed_schema'):
        validate_output(response,context)
    context['projection']['context']['independent_analysis']['summary']='changed after freeze'
    with pytest.raises(ValueError,match='custody_changed'):
        validate_output(reviewed_output(context),context)


def test_original_stock_evidence_cannot_be_replaced_by_date_match():
    frame=transport(with_holder=True)
    frame['stock_reference']['handoff']['evidence'][0]['text']='changed raw'
    with pytest.raises(ValueError,match='input_binding_changed'):
        build_context(frame['holder_context'],frame['stock_reference'],ticker='XACT',
            completed_session='2026-11-13',analysis_as_of=frame['request_scope']['analysis_as_of'])


def test_future_scenarios_are_complete_and_never_current_positions():
    frame=transport(with_holder=True)
    payload=frame['holder_context']['context']
    payload['future_scenarios']=[dict(action='ADD',condition='새 지지가 확인되면',unfilled='현재 보유만 유지',
        failed_before_fill='체결 전 사업 위험 우선 검토')]
    frame['holder_context']['sha256']=digest(payload)
    context=build_context(frame['holder_context'],frame['stock_reference'],ticker='XACT',
        completed_session='2026-11-16',analysis_as_of=frame['request_scope']['analysis_as_of'])
    response=reviewed_output(context,'ADD')
    validate_output(response,context)
    response['future_scenario_reviews'][0]['unfilled']='ASSUMED_FILL'
    with pytest.raises(ValueError,match='closed_schema'):
        validate_output(response,context)
