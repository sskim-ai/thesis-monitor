from copy import deepcopy
from decimal import Decimal
import pytest
from app.services.economic_entry_review import (reinvestment_assumption_review as reinvest,conditional_price_overlap as overlap,presentation_lines)

def fixture(currency='KRW'):
    s=dict(ticker='TEST',security_id='SEC',source_generation='GEN',currency=currency,completed_session='2026-12-07')
    prices=dict(low=95,base=106,high=130)
    cand=dict(subject=s,denominator={'ref_id':'DENOM'},status='MODEL_METHOD_REVIEW_REQUIRED',candidate_id='economic',method_id='FY1_EPS_MULTIPLE',calculation=dict(prices=prices),assumptions=dict(kind='MODEL_ASSUMPTION',basis='ECONOMIC_MECHANISM',scenarios={k:dict(unit='DECIMAL_FRACTION',required_return=.1,sustainable_growth=.04,payout_fraction=.6) for k in prices}))
    p=dict(state='CONDITIONAL_PREFERRED',candidate_id='economic',candidate=cand,production_authorized=True,action_authority=False,prices=prices,preferred_value=106,comparison=dict(state='CURRENT_PRICE_COMPARISON_QUALIFIED'),selection=dict(state='CONDITIONAL_PREFERRED',candidate_id='economic',boundary='base'))
    scenario=dict(candidate_id='technical',chart_only=True,currency=currency,as_of='2026-12-07',low=100,high=110,invalidation=90,band_target=150,rr2_low=100,rr2_high=110,rr2_intersection='DISPLAYABLE',active_obstacle=False,band_overlap=False,reference_price=115,band_target_assumption='HYPOTHETICAL_REAPPROACH')
    x={k:s[k] for k in ('ticker','security_id','source_generation')}
    x.update(selected_entry_scenario=scenario,entry_execution_context=dict(scenario=deepcopy(scenario),selected='technical',price=dict(currency=currency,as_of='2026-12-07',value=115,basis='adjusted_close')))
    x['valuation_method_owner']={'inputs':{'current_prices':{'DENOM':dict(subject=deepcopy(s),observed_on=s['completed_session'],value=115,status='QUALIFIED_COMPLETED_CLOSE')}}}
    return x,p

def set_scenario(x,**kwargs):
    x['selected_entry_scenario'].update(kwargs);x['entry_execution_context']['scenario'].update(kwargs)

def set_preferred(p,v):
    p['preferred_value']=v;p['prices']['base']=v;p['candidate']['calculation']['prices']['base']=v

def test_implied_reinvestment_roe_not_a_fact():
    _,p=fixture();before=deepcopy(p);r=reinvest(p);assert Decimal(r['scenarios']['base']['implied_reinvestment_roe'])==Decimal('.1')
    assert p==before and r['action_authority'] is False

def test_positive_growth_without_retention():
    _,p=fixture();p['candidate']['assumptions']['scenarios']['base']['payout_fraction']=1
    r=reinvest(p);assert r['scenarios']['base']['state']=='POSITIVE_GROWTH_WITHOUT_RETENTION'
    assert r['scenarios']['base']['implied_reinvestment_roe'] is None

def test_book_assumed_roe_and_growth_retention():
    _,p=fixture();c=p['candidate'];c['method_id']='BOOK_VALUE_MULTIPLE'
    for row in c['assumptions']['scenarios'].values():row.update(sustainable_roe=.08)
    assert Decimal(reinvest(p)['scenarios']['base']['implied_payout_fraction'])==Decimal('.5')

def test_negative_growth_distinguished():
    _,p=fixture();p['candidate']['assumptions']['scenarios']['base']['sustainable_growth']=-.02
    assert reinvest(p)['scenarios']['base']['state']=='NEGATIVE_GROWTH_DISTINCT_ASSUMPTION'

def test_full_payout_zero_growth():
    _,p=fixture();p['candidate']['assumptions']['scenarios']['base'].update(sustainable_growth=0,payout_fraction=1)
    assert reinvest(p)['scenarios']['base']['state']=='NO_RETENTION_ZERO_GROWTH'

@pytest.mark.parametrize('patch',[{'required_return':.03},{'payout_fraction':0},{'sustainable_growth':float('nan')},{'unit':'PERCENT'}])
def test_invalid_assumptions_not_given_numbers(patch):
    _,p=fixture();p['candidate']['assumptions']['scenarios']['base'].update(patch);assert reinvest(p) is None

@pytest.mark.parametrize('state',['METHOD_REJECTED','SENSITIVITY_ONLY','VALUE_RANGE_ONLY'])
def test_no_preferred_selection(state):
    x,p=fixture();p['state']=state;assert overlap(x,p)['state']=='ECONOMIC_PREFERRED_NOT_SELECTED'

def test_cross_basis_confirmation_required_even_when_same_numeric_quote():
    x,p=fixture();assert overlap(x,p)['state']=='ECONOMIC_CHART_PRICE_BASIS_UNVERIFIED'

def test_existing_owner_authorized_projection_needed():
    x,p=fixture();p['production_authorized']=False
    assert overlap(x,p,existing_owner_basis_verified=True)['state']=='ACCEPTED_OWNER_SELECTION_REQUIRED'

def test_krw_inward_display_and_no_action_authority():
    x,p=fixture();set_preferred(p,106.99);before=deepcopy((x,p));r=overlap(x,p,existing_owner_basis_verified=True)
    assert (r['state'],r['low'],r['high'])==('CONDITIONAL_INTERSECTION_DISPLAYABLE','100','106') and not r['action_authority']
    assert (x,p)==before

def test_usd_inward_display():
    x,p=fixture('USD');set_preferred(p,106.129)
    assert overlap(x,p,existing_owner_basis_verified=True)['high']=='106.12'

def test_economic_cap_below_technical_band():
    x,p=fixture();set_preferred(p,99);assert overlap(x,p,existing_owner_basis_verified=True)['state']=='ECONOMIC_TECHNICAL_INTERSECTION_EMPTY'

@pytest.mark.parametrize('state',['EMPTY','UNAVAILABLE','BELOW_DISPLAY_PRECISION'])
def test_existing_non_displayable_band_not_recomputed(state):
    x,p=fixture();set_scenario(x,rr2_intersection=state,current_target=999)
    assert overlap(x,p,existing_owner_basis_verified=True)['state']=='TECHNICAL_RR2_'+state

def test_exact_rr_cap_not_overridden_by_distant_current_target():
    x,p=fixture();set_scenario(x,band_target=140,current_target=999)
    assert overlap(x,p,existing_owner_basis_verified=True)['state']=='TECHNICAL_RR2_BINDING_MISMATCH'

def test_stale_quote_and_cross_subject_rejected():
    x,p=fixture();x['entry_execution_context']['price']['as_of']='2026-12-04'
    assert overlap(x,p,existing_owner_basis_verified=True)['state']=='SUBJECT_SESSION_OR_CURRENCY_MISMATCH'
    x,p=fixture();p['candidate']['subject']['security_id']='OTHER'
    assert overlap(x,p,existing_owner_basis_verified=True)['state']=='SUBJECT_SESSION_OR_CURRENCY_MISMATCH'

def test_source_selected_scenario_mismatch():
    x,p=fixture();x['selected_entry_scenario']['low']=101
    assert overlap(x,p,existing_owner_basis_verified=True)['state']=='SELECTED_TECHNICAL_SCENARIO_UNAVAILABLE'

def test_preferred_binding_mismatch():
    x,p=fixture();p['preferred_value']=1000
    assert overlap(x,p,existing_owner_basis_verified=True)['state']=='PREFERRED_VALUE_BINDING_MISMATCH'

def test_structure_obstacle_not_waived():
    x,p=fixture();set_scenario(x,active_obstacle=True)
    assert overlap(x,p,existing_owner_basis_verified=True)['state']=='TECHNICAL_STRUCTURE_REVIEW_REQUIRED'

def test_price_comparison_unqualified():
    x,p=fixture();p['comparison']['state']='CURRENT_PRICE_COMPARISON_UNAVAILABLE'
    assert overlap(x,p,existing_owner_basis_verified=True)['state']=='ECONOMIC_PRICE_COMPARISON_UNAVAILABLE'

def test_presentation_only_for_selected_scenario():
    x,p=fixture();r=overlap(x,p,existing_owner_basis_verified=True)
    lines=presentation_lines(reinvest(p),r);assert len(lines)==4 and '실측 아님' in lines[0] and '행동 조건 별도 유지' in lines[-1]

def test_unaccepted_method_not_used_for_retention():
    _,p=fixture();p['production_authorized']=False;assert reinvest(p) is None

@pytest.mark.parametrize('patch',[{'value':116},{'status':'CONFLICT'},{'observed_on':'2026-12-04'},{'subject':{}},{'value':None}])
def test_actual_method_quote_must_match_even_after_owner_basis_check(patch):
    x,p=fixture();x['valuation_method_owner']['inputs']['current_prices']['DENOM'].update(patch)
    assert overlap(x,p,existing_owner_basis_verified=True)['state']=='ECONOMIC_CHART_PRICE_IDENTITY_MISMATCH'
