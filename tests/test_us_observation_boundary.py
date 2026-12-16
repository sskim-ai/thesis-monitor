from datetime import datetime, timezone
import pytest
from app.services.alpha_vantage_service import annual_eps_observations
from app.services.economic_review_context import attach_reported_yield, quote_diagnostics

AT = datetime(2026,12,16,tzinfo=timezone.utc)
def row(day, eps=3):
    return {'date':day, 'eps_estimate_average':eps, 'horizon':'fiscal year'}

def observed(*rows, ticker='EXAMPLE', at=AT):
    return annual_eps_observations(dict(symbol='EXAMPLE',estimates=list(rows)),ticker,observed_at=at)

def test_exact_reported_annual_ends_and_raw_row_index():
    rows=observed(row('2028-01-31'),row('2027-01-31',0),row('2026-01-31'),
                  dict(row('2026-12-31'),horizon='fiscal quarter'),row('2029-01-31'))
    assert [(r['horizon'],r['source_index'],r['mean']) for r in rows]==[('FY1',1,0),('FY2',0,3)]
    assert all(r['provider_as_of'] is None and not r['price_comparison_eligible']
               and not r['denominator_eligible'] and r['use']=='OBSERVATION_ONLY' for r in rows)

def test_duplicate_or_missing_nearest_does_not_shift():
    a,b=row('2027-02-28'),row('2028-02-29',-2)
    for rows in ((a,a,b),(a,row('2027-02-28',7),b),(row('2027-02-28',None),b)):
        assert [o['horizon'] for o in observed(*rows)]==['FY2']

@pytest.mark.parametrize('bad',[{'eps_estimate_average':'nan'},{'eps_estimate_average':True},
    {'eps_estimate_high':2},{'eps_estimate_low':4},{'eps_estimate_analyst_count':'3.4'},
    {'date':'2026-12-16'},{'date':'2027-02-30'},{'horizon':'annualized'}])
def test_unusable_observations(bad):
    assert not observed(dict(row('2027-01-31'),**bad))

def test_subject_and_observation_clock():
    assert not observed(row('2027-01-31'),ticker='DIFFERENT')
    assert not observed(row('2027-01-31'),at=AT.replace(tzinfo=None))

@pytest.mark.parametrize('state',['qualified','period','quote','share','ticker','estimate','blocked'])
def test_yield_scoped_to_comparable_actual_ttm(state):
    subject=dict(assessment_date='2026-12-15',completed_session='2026-12-14',currency='USD')
    d=dict(kind='REPORTED_EPS',origin='PROVIDER_REPORTED_VALUE',subject=subject,ref_id='D',value=4,
           period='PROVIDER_TTM',observed_on='2026-12-15',
           source_context=dict(scenario_use='CONDITIONAL_REVIEW',comparison_eligible=True))
    q=dict(subject=subject,status='QUALIFIED_COMPLETED_CLOSE',value=80,observed_on='2026-12-14')
    if state=='period':d['period']='UNKNOWN'
    if state=='quote':q['status']='CONFLICT'
    if state=='share':d['source_context']['comparison_eligible']=False
    if state=='ticker':q['subject']=dict(subject,ticker='OTHER')
    if state=='estimate':d.update(kind='FY1_EPS',origin='REPORTED_ESTIMATE')
    if state=='blocked':d['source_context']['scenario_use']='BLOCKED'
    diagnostics=quote_diagnostics(subject,[d],{'D':q},{})
    attach_reported_yield(diagnostics,[d])
    assert diagnostics[0].get('reported_yield_pct')==(5 if state=='qualified' else None)
    assert diagnostics[0]['combined_price_authority'] is False
