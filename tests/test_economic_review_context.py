from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace
import hashlib
from pathlib import Path

import pytest

from app.services.dart_filing_availability import _available
from app.services.economic_review_context import (
    VERSION, B_GUIDANCE, B2_GUIDANCE, quote_diagnostics, assumption_diagnostics, barrier_sensitivity, rr_display,
)
from app.services import valuation_method_owner as owner
from app.services import new_buyer_v2_contract as contract
from app.services import production_b2_execution as execution
from app.services import new_buyer_compact_output as compact
from app.services import b2_reviewed_archive_pins as pins
from app.services.unified_snapshot_contract import digest


SUBJECT = dict(ticker='TEST', security_id='test:common', issuer_id='test:issuer', share_class='common_stock',
               share_basis='CURRENT_TRADED_COMMON_SHARE', currency='KRW', assessment_date='2026-12-07',
               completed_session='2026-12-07', source_generation='synthetic-test')


def operands(kind='FY1_EPS', price=150.0, denominator=10.0):
    d = dict(subject=deepcopy(SUBJECT), kind=kind, origin='REPORTED_ESTIMATE' if kind=='FY1_EPS' else 'DERIVED_VERIFIED_VALUE',
             ref_id='den', value=denominator, unit='CURRENCY_PER_CURRENT_TRADED_SHARE', period='2026.12E',
             observed_on='2026-10-29', owner_receipt_sha256='a'*64, evidence_refs=['actual-den-ref'])
    q = dict(subject=deepcopy(SUBJECT), observed_on='2026-12-07', status='QUALIFIED_COMPLETED_CLOSE', value=price,
             owner_receipt_sha256='b'*64)
    c = dict(value=149, session='2026-12-07', currency='KRW')
    return d,q,c


def scenario():
    return dict(reference_price=154000, invalidation=127816.673098, current_target=207978.75,
                possible_current_barrier=174562.125,
                possible_current_barrier_basis=dict(timeframe='daily',role_basis='ROLE_TRANSITION_UNCONFIRMED',
                                                     zone_low=174562.125,zone_high=175737.875))


def test_quote_different_prices_not_alignment_or_new_authority():
    d,q,c=operands()
    before=deepcopy((d,q,c))
    [row]=quote_diagnostics(SUBJECT,[d],{'den':q},c)
    assert row['arithmetic_multiple']==15 and row['quote_value']==150
    assert row['chart_relationship']=='DIFFERENT_NUMERIC_PRICE_NOT_ALIGNED'
    assert not row['combined_price_authority'] and (d,q,c)==before


@pytest.mark.parametrize('value,state',[(150,'SAME_NUMBER_NOT_BASIS_PROOF'),(None,'UNAVAILABLE'),(149,'DIFFERENT_NUMERIC_PRICE_NOT_ALIGNED')])
def test_chart_relationship(value,state):
    d,q,c=operands();c['value']=value
    assert quote_diagnostics(SUBJECT,[d],{'den':q},c)[0]['chart_relationship']==state


@pytest.mark.parametrize('mutation',[
    {'status':'CONFLICT'},{'status':'UNAVAILABLE'},{'observed_on':'2026-12-04'},
    {'value':None},{'value':0},{'value':float('nan')},{'value':True},{'subject':{**SUBJECT,'currency':'USD'}},
])
def test_denied_quote_never_generates_ratio(mutation):
    d,q,c=operands();q.update(mutation)
    row=quote_diagnostics(SUBJECT,[d],{'den':q},c)[0]
    assert row['quote_state']==('CONFLICT' if mutation.get('status')=='CONFLICT' else 'UNAVAILABLE')
    assert 'arithmetic_multiple' not in row


@pytest.mark.parametrize('mutation',[{'value':0},{'value':-1},{'value':True},{'observed_on':'2026-12-08'},
                                     {'subject':{**SUBJECT,'security_id':'preferred'}},{'origin':'REPORTED_VALUE'}])
def test_invalid_denominator_excluded(mutation):
    d,q,c=operands();d.update(mutation)
    assert quote_diagnostics(SUBJECT,[d],{'den':q},c)==[]


def test_extreme_ratio_does_not_fail_source():
    d,q,c=operands(price=1e308,denominator=1e-308)
    [row]=quote_diagnostics(SUBJECT,[d],{'den':q},c)
    assert row['arithmetic_multiple'] is None and row['combined_price_authority'] is False


def test_fixed_stop_observed_barrier_sensitivity_and_no_mutation():
    s=scenario(); before=deepcopy(s); a=barrier_sensitivity(s)
    assert rr_display(a['rr_low'])=='0.79배' and rr_display(a['rr_high'])=='0.83배'
    assert s==before


@pytest.mark.parametrize('mutation', [dict(reference_price=0),dict(reference_price=180000),dict(invalidation=154000),
    dict(possible_current_barrier=170000),dict(current_target=175000),dict(possible_current_barrier_basis=None),
    dict(possible_current_barrier_basis=dict(timeframe='weekly',role_basis='ORIGINAL_RESISTANCE',zone_low=174562.125,zone_high=175737.875))])
def test_invalid_or_overlapping_obstacle_does_not_create_rr(mutation):
    assert barrier_sensitivity(scenario()|mutation) is None


def test_inward_rr_rounding_preserves_subthreshold():
    assert rr_display(Decimal('1.999'))=='2배 미만(반올림 경계)'
    assert rr_display(Decimal('2'))=='2.00배'


def candidate(d,**base):
    return dict(candidate_id='candidate:test',denominator=d,method_id='FY1_EPS_MULTIPLE' if d['kind']=='FY1_EPS' else 'BOOK_VALUE_MULTIPLE',
                assumptions=dict(basis='ECONOMIC_MECHANISM',scenarios=dict(base=dict(unit='DECIMAL_FRACTION',
                    required_return=0.12,sustainable_growth=0.02,**base))))


def test_reverse_payout_not_forecast():
    d,q,c=operands();[row]=quote_diagnostics(SUBJECT,[d],{'den':q},c)
    a=assumption_diagnostics(candidate(d,payout_fraction=1.0),row)
    assert a['implied_parameter']=='PAYOUT_FRACTION' and a['implied_value']==1.5 and a['exceeds_one']
    assert a['growth_funding_question']=='FULL_PAYOUT_POSITIVE_GROWTH_REQUIRES_SEPARATE_SUPPORT'
    assert not a['price_target_authority']


def test_reverse_roe_not_reported_roe():
    d,q,c=operands('BPS',price=150,denominator=100); [row]=quote_diagnostics(SUBJECT,[d],{'den':q},c)
    a=assumption_diagnostics(candidate(d,sustainable_roe=.15),row)
    assert a['implied_parameter']=='ROE' and a['implied_value']==.17
    assert a['assumption_basis']=='BASE_MODEL_ASSUMPTION_ONLY'


def test_no_reverse_using_conflicted_quote_or_other_denominator():
    d,q,c=operands(); a=candidate(d,payout_fraction=.5)
    for row in ({},{'quote_state':'CONFLICT','quote_value':150,'denominator_ref':'den'},
                {'quote_state':'QUALIFIED_COMPLETED_CLOSE','quote_value':150,'denominator_ref':'other'}):
        assert 'implied_value' not in assumption_diagnostics(a,row)
    a['assumptions']['basis']='ARBITRARY_SENSITIVITY'
    assert assumption_diagnostics(a,{}) is None


def test_projection_respects_b2_denominator_blocking():
    d,q,c=operands(); rows=quote_diagnostics(SUBJECT,[d],{'den':q},c)
    bundle={'inputs':{'subject':SUBJECT,'current_prices':{'den':q},
                      'economic_review_context':{'version':VERSION,'chart_reference':c}}}
    cat={'candidates':[candidate(d,payout_fraction=.5)]}
    # The actual upstream B2 catalog has already filtered blocked candidates.
    result=owner._visible_economic_review(bundle,{'denominators':[owner.Denominator.model_validate(d)]},cat)
    assert result['assumption_diagnostics'][0]['implied_value']==1.5
    blocked=owner._visible_economic_review(bundle,{'denominators':[]},{'candidates':[]})
    assert blocked['quote_diagnostics']==blocked['assumption_diagnostics']==[]
    assert owner._visible_economic_review({'inputs':{}},{'denominators':[]},cat) is None


def test_new_prompt_only_opt_in():
    legacy={'valuation_method_owner':{'inputs':{}},'valuation_method_catalog':{}}
    current=deepcopy(legacy);current['valuation_method_owner']['inputs']['economic_review_context']={'version':VERSION}
    old=contract.prompt_for(legacy);new=contract.prompt_for(current)
    assert B2_GUIDANCE not in old and new==old+'\n'+B2_GUIDANCE


def test_archived_pins_never_selected_for_new_marker():
    legacy=dict(source_quality_context={'contract':'source-quality-presentation-v2'},valuation_method_owner={'inputs':{}})
    req=dict(contract=compact.CONTRACT,semantic_input=legacy)
    old=execution._archive_validator_pins(req)
    names=['new_buyer_request_owner','new_buyer_v2_contract','new_buyer_base_contract','new_buyer_compact_output',
           'model_input_projection','valuation_method_owner','valuation_method_scenarios','valuation_history_windows']
    pre=dict(pins.REVIEWED_MODULE_SHA256,new_buyer_request_owner='03196e64e6bdfb4e6048f394165723ae9057a15e37e6d29cbd897ccc725f30bf',
             new_buyer_v2_contract='a52c99f1b75161b6bf736ea05bea344b5348cbe45dbb859d8f8cb3be7ff353b2')
    # Both subsequently reviewed Batch 3 compositions accept this old shape.
    # Context V1 alone is now archival. Only Batch 3A reviewed it without the
    # presentation marker. Keep exact set equality for each generation.
    from app.services.b2_batch3_archive_pins import _BATCH3A, _BATCH3B
    assert old == {digest([pin[n] for n in names]) for pin in (pre, _BATCH3A, _BATCH3B)}
    legacy['valuation_method_owner']['inputs']['economic_review_context']={'version':VERSION}
    assert execution._archive_validator_pins(req) == {
        digest([_BATCH3A[n] for n in names + ['economic_review_context']])}
    from app.services.decision_comparison_guidance import MARKER, VERSION as decision_version
    legacy[MARKER] = decision_version
    assert execution._archive_validator_pins(req) == set()


@pytest.mark.parametrize('row,cutoff,expected',[
    ({'publication_date':'2026-12-06'},'2026-12-07T16:00:00+09:00',True),
    ({'publication_date':'2026-12-08'},'2026-12-07T16:00:00+09:00',False),
    ({'publication_date':'2026-12-07'},'2026-12-07T16:00:00+09:00',False),
    ({'publication_date':'2026-12-07','retrieved_at':'2026-12-07T15:59:00+09:00'},'2026-12-07T16:00:00+09:00',True),
    ({'publication_date':'2026-12-07','retrieved_at':'2026-12-07T16:01:00+09:00'},'2026-12-07T16:00:00+09:00',False),
    ({'publication_date':'2026-12-07','retrieved_at':'2026-12-07T15:59:00'},'2026-12-07T16:00:00+09:00',False),
])
def test_filing_availability_unchanged(row,cutoff,expected):
    assert _available(row,cutoff) is expected
