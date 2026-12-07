import copy
import pytest
from app.services.pit_original_priority import prioritize_missing_originals as run,MISSING

def audit():
    r=dict(filing_receipt_no='20261116000001',filing_period_end='2026-09-30',effective_session='2026-11-17',session='2026-11-20',week_end_session='2026-11-20',price=100,price_confirmed=True,price_ref='a',denominator_confirmed=False,status='MISSING',reasons=[MISSING])
    return dict(contract='kr-pit-weekly-v1',identity=dict(corp_code='12345678',ticker='123456',security_id='SEC',currency='KRW',share_class='ORDINARY'),archive_sha256='a'*64,assessment_session='2026-12-07',weeks={'PER':{'m':[r]},'PBR':{'m':[copy.deepcopy(r)]}})

def test_dedupe_accession_and_two_metric_cells():
    x=audit();before=copy.deepcopy(x);v=run([x]);r=v['candidates'][0]
    assert v['distinct_candidate_documents']==1 and r['original_only_recorded_blocker_metric_weeks']==2
    assert r['original_only_recorded_blocker_security_weeks']==1 and x==before

def test_already_covered_alternative_method_not_increment():
    x=audit();x['weeks']['PBR']['alternative']=[dict(x['weeks']['PBR']['m'][0],status='VALID',reasons=[],denominator_confirmed=True)]
    r=run([x])['candidates'][0]
    assert r['original_only_recorded_blocker_metric_weeks']==1
    assert r['denominator_already_confirmed_elsewhere'] is True

def test_other_blocker_is_not_missing_original_only():
    x=audit();x['weeks']['PER']['m'][0]['reasons'].append('MISSING_PRICE')
    r=run([x])['candidates'][0]
    assert r['price_confirmed_metric_weeks']==2 and r['original_only_recorded_blocker_metric_weeks']==1

@pytest.mark.parametrize('patch',[{'price_confirmed':False},{'price':0},{'price':'NaN'},{'price_ref':None}])
def test_unconfirmed_price_not_ranked_clean(patch):
    x=audit();x['weeks']['PER']['m'][0].update(patch)
    assert run([x])['candidates'][0]['original_only_recorded_blocker_metric_weeks']==1

def test_effective_session_future_excluded():
    x=audit();x['weeks']['PER']['m'][0]['effective_session']='2026-11-23'
    assert run([x])['candidates'][0]['original_only_recorded_blocker_metric_weeks']==1

def test_duplicate_security_rejected():
    with pytest.raises(ValueError):run([audit(),audit()])

def test_duplicate_same_method_week_rejected():
    x=audit();x['weeks']['PER']['m'].append(copy.deepcopy(x['weeks']['PER']['m'][0]))
    with pytest.raises(ValueError):run([x])

def test_cross_issuer_receipt_conflict():
    x=audit();y=audit();y['identity'].update(corp_code='87654321',security_id='SECOND',ticker='654321')
    with pytest.raises(ValueError):run([x,y])

def test_different_assessment_dates_rejected():
    x=audit();y=audit();y['identity'].update(security_id='SECOND');y['assessment_session']='2026-12-08'
    with pytest.raises(ValueError):run([x,y])

def test_no_missing_original_means_no_plan():
    x=audit()
    for methods in x['weeks'].values():methods['m'][0]['reasons']=['DART_FY_CROSS_FILING_BASIS_UNRESOLVED']
    assert run([x])['candidates']==[]

def test_observed_valid_prior_session_in_same_week_preserved():
    x=audit();x['weeks']['PBR']['m'][0].update(session='2026-11-19',status='VALID',reasons=[],denominator_confirmed=True)
    v=run([x]);assert v['valid_metric_weeks']==1 and v['original_only_recorded_blocker_metric_weeks']==1

def test_session_from_other_week_rejected():
    x=audit();x['weeks']['PBR']['m'][0]['session']='2026-11-13'
    with pytest.raises(ValueError):run([x])
