"""Price expectations use already qualified economic owners; synthetic only."""
from copy import deepcopy

import pytest

from app.services import valuation_method_owner as owner
from app.services.economic_review_context import quote_diagnostics
from app.services.unified_snapshot_contract import digest
from app.services.valuation_method_scenarios import BOOK
from app.services.valuation_price_implications import (
    EXPECTATION_VERSION, VERSION, compact_expectation_line, implication_lines,
    implication_registry, price_expectations, price_implications,
)


def kr_operands():
    subject = dict(ticker='EX',security_id='EX-common',issuer_id='EX',share_class='common_stock',
        share_basis='CURRENT_TRADED_COMMON_SHARE',currency='KRW',assessment_date='2026-12-28',
        completed_session='2026-12-28',source_generation='fictional')
    d = dict(subject=subject,ref_id='fy1',kind='FY1_EPS',origin='REPORTED_ESTIMATE',
        value=5000.0,unit='CURRENCY_PER_CURRENT_TRADED_SHARE',period='2026.12E',
        observed_on='2026-11-20',owner_receipt_sha256='a'*64,evidence_refs=['owner-fy1'])
    quote = dict(subject=subject,observed_on='2026-12-28',status='QUALIFIED_COMPLETED_CLOSE',
        value=100000.0,owner_receipt_sha256='b'*64)
    q = quote_diagnostics(subject,[d],{'fy1':quote},
                          dict(value=99000,session='2026-12-28',currency='KRW'))
    nxt = dict(period='2027.12E',value='6250',estdate='2026-11-20',unit='KRW_PER_SHARE',
        source_kind='KIS_HOUSE_RESEARCH_NOT_CONSENSUS',fy1_receipt_sha256='a'*64,use='VALUATION_CONTEXT_ONLY')
    return subject, d, q, nxt


def test_linked_fy2_is_projection_not_new_denominator():
    subject,d,q,nxt=kr_operands()
    old=price_implications(subject,[d],['fy1'],q)
    block=price_expectations(subject,[d],['fy1'],q,following_eps=nxt)
    [row]=block['rows']
    assert {k:v for k,v in row.items() if k!='following_estimate'} == old[0]
    assert row['reference_multiple']==20
    assert row['lower_input_multiple']==pytest.approx(20/.9)
    assert row['following_estimate']['eps_growth_pct']==25
    assert row['following_estimate']['multiple_at_same_quote']==16
    assert row['following_estimate']['price_target_authority'] is False
    assert block['action_authority'] is False
    value=dict(owner_receipt_sha256='c'*64,candidate={'separate':'scenario'},
               economic_review_context={'price_implications':block})
    assert '20.00→16.00' in compact_expectation_line(value)
    assert len(implication_lines(value))==2 and len(implication_registry(value))==7
    assert all(r['value_kind']=='DERIVED' for r in implication_registry(value))
    assert len({r['key'] for r in implication_registry(value)})==7


@pytest.mark.parametrize('key,bad',[
    ('period','2028.12E'),('period','2027.03E'),('estdate','2026-12-20'),
    ('fy1_receipt_sha256','f'*64),('source_kind','CONSENSUS'),('unit','USD_PER_SHARE'),
    ('use','DENOMINATOR'),('value','0'),('value','-10'),('value','NaN')])
def test_bad_following_scope_omits_bridge_only(key,bad):
    s,d,q,nxt=kr_operands();nxt[key]=bad
    block=price_expectations(s,[d],['fy1'],q,following_eps=nxt)
    assert len(block['rows'])==1 and 'following_estimate' not in block['rows'][0]


@pytest.mark.parametrize('deny',['quote','eligible','identity','period','nonpositive','duplicate'])
def test_quote_authority_not_relaxed(deny):
    s,d,q,nxt=kr_operands(); eligible=['fy1']; ds=[d]
    if deny=='quote': q[0]['quote_state']='CONFLICT'
    elif deny=='eligible': eligible=[]
    elif deny=='identity': d['subject']=dict(s,ticker='OTHER')
    elif deny=='period':
        d.update(kind='REPORTED_EPS',origin='PROVIDER_REPORTED_VALUE',period='PROVIDER_PERIOD_UNSPECIFIED',
                 source_context={'comparison_eligible':False,'scenario_use':'SENSITIVITY_ONLY'})
    elif deny=='nonpositive': d['value']=0.
    else: ds.append(deepcopy(d))
    assert price_expectations(s,ds,eligible,q,following_eps=nxt) is None


def provider_operands():
    from tests.rev28_native_fixtures import native_input, security
    from app.services.provider_native_valuation_snapshot import derive_forward_snapshot
    from app.services.numeric_semantic_registry import build_numeric_registry
    sec=security()
    snap=derive_forward_snapshot(native_input(sec),security=sec,run_id='fictional-snapshot')
    ref='current-valuation:'+snap.canonical_security_id+':FORWARD_PE'
    fact=dict(fact_id=ref,fact_type='valuation',ticker=snap.requested_security_id,overall_direction_use=False,
        as_of_date=None,fields={'forward_pe':snap.value},source_method='provider_native_latest_snapshot',
        provider_snapshot=snap.model_dump(mode='json'))
    registry=build_numeric_registry([fact])[0]
    meta=dict(metric='FORWARD_PE',provider='finnhub',provider_field='forwardPE',overall_direction_use=False,
        fact_ref=ref,state=snap.state,snapshot_sha256=snap.snapshot_sha256,canonical_horizon=snap.canonical_horizon,
        horizon_authority=snap.horizon_authority,value=snap.value)
    row=dict(metric='FORWARD_PE',ticker=snap.requested_security_id,security_id=snap.canonical_security_id,
        metadata=meta,source_fact=fact,registry=registry,current_scope='FROZEN_INPUT_ONLY',
        source_kind='ATOMIC_PROVIDER_SNAPSHOT')
    s=dict(currency='USD',ticker=snap.requested_security_id,security_id=snap.canonical_security_id,
           source_generation=snap.run_id)
    return s,{ref:row}


def test_us_finnhub_snapshot_relative_only():
    s,facts=provider_operands()
    block=price_expectations(s,[],[],[],provider_facts=facts,forward_multiple_only=True)
    assert not block['rows']
    [row]=block['provider_rows']
    assert row['reference_multiple']==7
    assert row['lower_input_multiple']==pytest.approx(7/.9)
    assert row['denominator_reconstructed'] is False and row['same_session_recomputation'] is False
    assert row['metric_asof'] is None
    assert row['horizon_authority']=='USER_AUTHORIZED_PRODUCT_POLICY'
    assert not any(key in row for key in ('denominator_ref','value','price','eps','price_value'))
    value=dict(owner_receipt_sha256='c'*64,candidate=None,economic_review_context={'price_implications':block})
    assert '차트 가격과 별도' in compact_expectation_line(value)
    assert '절대 EPS' in implication_lines(value)[0] and len(implication_registry(value))==5


@pytest.mark.parametrize('deny',['blocked','native_changed','horizon','registry','subject','duplicate','direct'])
def test_us_provider_never_grants_new_authority(deny):
    s,facts=provider_operands();row=next(iter(facts.values()));only=True
    if deny=='blocked': row['metadata']['judgment_eligible']=False
    elif deny=='native_changed': row['source_fact']['provider_snapshot']['value']=99
    elif deny=='horizon': row['metadata']['canonical_horizon']=None
    elif deny=='registry': row['registry']['value']=99
    elif deny=='subject': s['source_generation']='other'
    elif deny=='duplicate': facts['other']=deepcopy(row)
    else: only=False
    assert price_expectations(s,[],[],[],provider_facts=facts,forward_multiple_only=only) is None


def test_v1_rows_and_v1_compact_remain_unchanged():
    s,d,q,_=kr_operands()
    block=dict(version=VERSION,price_target_authority=False,rows=price_implications(s,[d],['fy1'],q))
    value=dict(owner_receipt_sha256='c'*64,candidate=None,economic_review_context={'price_implications':block})
    assert len(implication_lines(value))==1 and len(implication_registry(value))==5
    assert compact_expectation_line(value) is None
    value['candidate']={'candidate':'separate'}
    assert not implication_lines(value) and not implication_registry(value)


@pytest.mark.parametrize('choose_candidate',[True,False])
def test_owner_verifies_and_persists_regardless_of_selection(tmp_path,choose_candidate):
    # Construct an actual qualified synthetic Source view and exercise the
    # owner boundary directly; no unavailable Mac prompt transport dependency.
    from tests.test_official_current_multiple_binding import source_view
    security=dict(ticker='EXAMPLE',canonical_company_id='EX',canonical_security_id='S',
                  company_name='Example Inc.',exchange='NASDAQ',security_type='common_stock',
                  issuer_type='domestic_us',cik='42',corp_code=None,country='US')
    view=source_view(tmp_path/'source',metric='PBR',security=security)
    claims=[dict(claim_ref='business:p',text='지속적인 수익 창출의 근거',
                 polarity='BULLISH',parent_source_refs=['source:positive']),
            dict(claim_ref='business:n',text='수익성 악화의 반대 근거',
                 polarity='BEARISH',parent_source_refs=['source:negative'])]
    context=dict(ticker=view.ticker,valuation_context=dict(security_id=view.security_id,run_id=view.run_id),
                 source_evidence_binding={'source_generation_id':view.run_id},
                 r2_policy_capability={'positive':['business:p'],'negative':['business:n'],'holder_risk':['business:n']},
                 accepted_fundamental_claims=claims)
    inputs=owner.build_inputs(context=context,valuation_view=view,security=security,
                              assessment_date='2026-02-09')
    inputs['price_implication_review']=EXPECTATION_VERSION
    inputs['receipt_sha256']=digest({k:v for k,v in inputs.items() if k!='receipt_sha256'})
    denominator,=inputs['denominators']
    proposal=dict(method_id=BOOK,denominator_ref=denominator['ref_id'],period=denominator['period'],
        basis='ECONOMIC_MECHANISM',scenarios={k:dict(unit='DECIMAL_FRACTION',
        required_return=.12,sustainable_growth=.02,sustainable_roe=v)
        for k,v in zip(('low','base','high'),(.10,.12,.14))},basis_refs=[],
        driver_refs=['business:p'],counterevidence_refs=['business:n'],
        rationale='수익 지속성과 자본 효율의 가정을 함께 검토합니다.',
        invalidators=['수익성의 지속 근거가 약해질 때 재검토합니다.'])
    bundle=owner.compile_bundle(inputs,[proposal] if choose_candidate else [],
                                accepted_b='accepted_b',context=context)
    sem=dict(ticker=view.ticker,security_id=view.security_id,source_generation=view.run_id,
             authority_digests={'accepted_b':digest('accepted_b'),'context':digest(context)},
             business_context=claims,active_risk_context=[claims[1]],
             prompt_version='synthetic',schema_version='synthetic')
    owner.attach_semantic(sem,bundle)
    owner.verify_semantic(sem)
    catalog=sem['valuation_method_catalog']
    diagnostic=catalog['economic_review_diagnostics']['price_implications']
    assert diagnostic['rows'] and diagnostic['price_target_authority'] is False
    candidate=catalog['candidates'][0] if choose_candidate else None
    selection=dict(state='CONDITIONAL_PREFERRED' if choose_candidate else 'METHOD_REJECTED',
        candidate_id=candidate['candidate_id'] if candidate else None,
        boundary='low' if candidate else None,
        rationale='기준 조건과 반대 근거를 고려하여 평가합니다.',
        counterevidence_refs=candidate['counterevidence_refs'] if candidate else [])
    result=owner.accept_selection(selection,sem)
    assert result['economic_review_context']['price_implications']==diagnostic
    assert (result['candidate'] is not None)==choose_candidate
    assert result['action_authority'] is False
    assert any(r['key'].startswith('fixed-quote-implication:') for r in owner.numeric_registry(result))
    tampered=deepcopy(sem)
    tampered['valuation_method_catalog']['economic_review_diagnostics']['price_implications']['rows'][0]['reference_multiple']+=1
    with pytest.raises(ValueError,match='valuation_method_visible_catalog_changed'):
        owner.verify_semantic(tampered)
