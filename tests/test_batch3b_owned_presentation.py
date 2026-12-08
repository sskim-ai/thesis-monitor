"""Offline selected-module tests, no collection or model calls."""
from copy import deepcopy
from decimal import Decimal
import pytest
from app.services import economic_entry_review as review
from app.services.unified_snapshot_contract import digest
from tests.test_economic_entry_review import fixture, set_scenario


def accepted(method='FY1_EPS_MULTIPLE', selection='CONDITIONAL_PREFERRED'):
    context, value = fixture()
    value['method_review_audit'] = [{'method_id':method, 'state':'PROPOSAL_COMPILED'}]
    value.update(owner_receipt_sha256='a'*64,catalog_sha256='b'*64)
    context['valuation_method_owner'].update(receipt_sha256='a'*64,method_review_version=2)
    context['valuation_method_owner']['inputs']['economic_review_context']={
        'version':'ECONOMIC_REVIEW_CONTEXT_V1',
        'post_selection_presentation_version':review.OWNED_PRESENTATION_VERSION}
    value['candidate']['method_id']=method
    value['state']=selection
    value['selection']['state']=selection
    if selection=='VALUE_RANGE_ONLY':
        value['selection']['boundary']=None;value['preferred_value']=None
    if method=='BOOK_VALUE_MULTIPLE':
        for a in value['candidate']['assumptions']['scenarios'].values():
            a.pop('payout_fraction');a['sustainable_roe']=.12;a['sustainable_growth']=.02
    return context,value


def project(context,value):
    before=deepcopy((context,value))
    extension=review.owned_presentation(context,value)
    assert (context,value)==before
    return dict(value,post_selection_review=extension) if extension is not None else value


@pytest.mark.parametrize('method,expected',[
    ('FY1_EPS_MULTIPLE',{'retention_pct':'40.00','implied_reinvestment_roe_pct':'10.00'}),
    ('BOOK_VALUE_MULTIPLE',{'implied_retention_pct':'16.67','implied_payout_pct':'83.33'}),
])
@pytest.mark.parametrize('selection',['VALUE_RANGE_ONLY','CONDITIONAL_PREFERRED'])
def test_registered_values_only_from_model_assumptions(method,expected,selection):
    x,p=accepted(method,selection);v=project(x,p)
    r=review.owned_numeric_registry(v)
    assert {q['field']:q['display_value'] for q in r}==expected
    assert all(q['action_authority'] is False and q['input_kind']=='EXPLICIT_MODEL_ASSUMPTION' for q in r)
    assert all(q['owner_receipt_sha256']==p['owner_receipt_sha256'] and q['catalog_sha256']==p['catalog_sha256'] for q in r)
    assert all(q['accepted_selection_sha256']==digest(p['selection']) for q in r)
    assert all(q['input_registry_keys'] for q in r)
    lines=' '.join(review.owned_presentation_lines(v))
    assert all(s+'%' in lines for s in expected.values()) and '실측 아님' in lines
    assert {k:z for k,z in v.items() if k!='post_selection_review'}==p
    ext=v['post_selection_review']
    assert ext['cross_basis_verified'] is False and not ext['action_authority']
    assert ext['overlap_state']==('ECONOMIC_CHART_PRICE_BASIS_UNVERIFIED' if selection=='CONDITIONAL_PREFERRED' else 'ECONOMIC_PREFERRED_NOT_SELECTED')
    assert 'low' not in ext and 'high' not in ext


@pytest.mark.parametrize('case',['legacy','unknown_marker','no_review','old_bundle','rejected','sensitivity_only','owner_mismatch','action_authority'])
def test_unmarked_or_unaccepted_does_not_add_new_presentation(case):
    x,p=accepted();b=x['valuation_method_owner']
    if case=='legacy':b['inputs']['economic_review_context'].pop('post_selection_presentation_version')
    elif case=='unknown_marker':b['inputs']['economic_review_context']['post_selection_presentation_version']='OTHER'
    elif case=='no_review':p.pop('method_review_audit')
    elif case=='old_bundle':b.pop('method_review_version')
    elif case=='rejected':p['state']='METHOD_REJECTED'
    elif case=='sensitivity_only':p['state']='SENSITIVITY_ONLY'
    elif case=='owner_mismatch':p['owner_receipt_sha256']='c'*64
    elif case=='action_authority':p['action_authority']=True
    assert project(x,p)==p
    assert review.owned_numeric_registry(p)==[] and review.owned_presentation_lines(p)==[]


def test_never_uses_model_or_caller_basis_flag():
    x,p=accepted()
    x['existing_owner_basis_verified']=True
    x['entry_execution_context']['existing_owner_basis_verified']=True
    v=project(x,p)
    assert v['post_selection_review']['overlap_state']=='ECONOMIC_CHART_PRICE_BASIS_UNVERIFIED'
    assert '결합 보류' in ' '.join(review.owned_presentation_lines(v))


@pytest.mark.parametrize('field,value',[('cross_basis_verified',True),('action_authority',True),('overlap_state','CONDITIONAL_INTERSECTION_DISPLAYABLE'),('owner_receipt_sha256','c'*64)])
def test_resealed_wrong_authority_still_rejected(field,value):
    x,p=accepted();v=project(x,p);r=v['post_selection_review'];r[field]=value
    r['review_sha256']=digest({k:z for k,z in r.items() if k!='review_sha256'})
    with pytest.raises(ValueError,match='binding_changed'):review.owned_numeric_registry(v)


def test_resealed_wrong_display_value_still_rejected():
    x,p=accepted();v=project(x,p);r=v['post_selection_review'];r['base']['registry'][0]['display_value']='99.00'
    r['review_sha256']=digest({k:z for k,z in r.items() if k!='review_sha256'})
    with pytest.raises(ValueError,match='binding_changed'):review.owned_presentation_lines(v)


def test_full_payout_not_divide_by_zero_or_repeat_3a_warning():
    x,p=accepted();p['candidate']['assumptions']['scenarios']['base']['payout_fraction']=1
    v=project(x,p);rows=review.owned_numeric_registry(v)
    assert len(rows)==1 and rows[0]['display_value']=='0.00'
    assert '재투자 ROE' not in ' '.join(review.owned_presentation_lines(v))


def test_negative_growth_is_not_ordinary_reinvestment():
    x,p=accepted('BOOK_VALUE_MULTIPLE');p['candidate']['assumptions']['scenarios']['base']['sustainable_growth']=-.02
    v=project(x,p);rows=review.owned_numeric_registry(v)
    assert [r['display_value'] for r in rows]==['-16.67','116.67']
    assert '사업 축소 가정' in ' '.join(review.owned_presentation_lines(v))


def test_extreme_arithmetic_is_display_only_limitation():
    x,p=accepted('BOOK_VALUE_MULTIPLE');a=p['candidate']['assumptions']['scenarios']['base'];a.update(sustainable_roe=1e-200,sustainable_growth=-.02)
    v=project(x,p);assert v['post_selection_review']['base'] is None
    assert review.owned_numeric_registry(v)==[]
    assert v['preferred_value']==p['preferred_value']


def test_exact_rounding_uses_original_operands():
    x,p=accepted('BOOK_VALUE_MULTIPLE');a=p['candidate']['assumptions']['scenarios']['base'];a.update(sustainable_roe=.1,sustainable_growth=.012345)
    v=project(x,p);r=review.owned_numeric_registry(v)[0]
    assert r['exact_fraction']==[2469,20000] and r['display_value']=='12.35'


def test_resealed_extra_unowned_price_rejected():
    x,p=accepted();v=project(x,p);r=v['post_selection_review'];r['low']='100'
    r['review_sha256']=digest({k:z for k,z in r.items() if k!='review_sha256'})
    with pytest.raises(ValueError,match='binding_changed'):review.owned_presentation_lines(v)
