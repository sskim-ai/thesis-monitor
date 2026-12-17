"""Offline boundary checks. No provider, chart or valuation authority is created."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.services import valuation_method_owner as owner
from app.services.economic_review_context import attach_reported_yield
from app.services.integrated_investment_decision import prepare_business_valuation
from app.services.security_identity_service import has_depositary_type
from tests.test_multi_source_valuation_owner import (
    admitted_view, build_inputs, context_for, integrated_session, reviewed_semantic, selection_for,
)


@pytest.mark.parametrize('kind', ['Depositary Receipt','adr','ADS','American Depositary Share',
                                  'American-Depositary-Receipt','depositary_security'])
def test_depositary_label_is_not_an_authorized_conversion(kind):
    view,security,_=admitted_view()
    subject=owner._subject(context_for(view),view,dict(security,security_type=kind),'2026-12-16')
    assert subject.share_basis=='CURRENT_TRADED_DEPOSITARY_SHARE'
    review=owner._source_review(view,subject)
    assert review['depositary']
    assert 'ratio' not in review


@pytest.mark.parametrize('kind', ['common_stock','Common Stock','ordinary_shares'])
def test_direct_share_keeps_its_original_identity(kind):
    assert not has_depositary_type(dict(security_type=kind,issuer_type='foreign_private_issuer'))


def test_actual_quote_qualification_hidden_from_business_core():
    view,security,_=admitted_view()
    session=integrated_session(view,security)
    session.multi_source_valuation=True
    prepared=prepare_business_valuation(session,view.ticker)
    review=prepared['model_context']['denominator_review']
    assert set(review)=={'earnings','book','filing_limits','depositary','direct_fy1'}
    assert review['earnings']==['PROVIDER_TTM']
    assert not review['direct_fy1']
    assert not review['depositary']
    assert not review['filing_limits']
    assert 'forward_multiple_without_estimate' not in review
    assert 'own_ohlc_rejected' not in review


def test_b2_source_restriction_removes_the_corresponding_review_path():
    view,security,_=admitted_view()
    inputs,_,bundle,sem=reviewed_semantic(view,security)
    den=next(d for d in inputs['denominators'] if d['kind']=='REPORTED_EPS')
    sem['typed_current_blockers']=[dict(affected_metric_refs=[den['ref_id']])]
    owner.attach_semantic(sem,bundle)
    owner.verify_semantic(sem)
    review=sem['valuation_method_catalog']['economic_review_diagnostics']['denominator_review']
    assert not review['earnings'] and review['book']
    review['direct_fy1']=True
    with pytest.raises(ValueError,match='valuation_method_visible_catalog_changed'):
        owner.verify_semantic(sem)


def test_period_unknown_cannot_be_presented_as_an_earning_power_assessment():
    view,security,_=admitted_view('kiwoom')
    inputs=build_inputs(view,security)
    review=owner.denominator_review(inputs,inputs['denominators'],business_only=False)
    assert review['earnings']==review['book']==['PROVIDER_SENSITIVITY_ONLY']
    assert '민감도' in ' '.join(owner._denominator_lines(review))


@pytest.mark.parametrize('eps',[0,-5])
def test_nonpositive_provider_value_does_not_erase_the_book_path(eps):
    view,security,_=admitted_view(values={'epsTTM':eps})
    inputs=build_inputs(view,security)
    review=owner.denominator_review(inputs,inputs['denominators'],business_only=False)
    assert review['nonpositive_provider_metrics']==['PER']
    assert not review['earnings'] and review['book']
    assert '양수' in ' '.join(owner._denominator_lines(review))


def test_denied_completed_price_and_missing_filing_are_independent():
    reasons=['ANNUAL_OR_FOUR_CONTIGUOUS_SAME_SHARE_BASIS_QUARTERS_MISSING','CURRENT_PRICE_UNAVAILABLE']
    view=SimpleNamespace(independent_filing_denominators={'methods':{'PER':dict(qualified=False,reasons=reasons)}},
        price=None,price_state=SimpleNamespace(reason_code='completed_close_own_ohlc_integrity_failed'),
        metrics=[SimpleNamespace(metric='FORWARD_PE',status='QUALIFIED',display_eligible=True,native_snapshot={})])
    diag=owner._source_review(view,SimpleNamespace(share_basis='CURRENT_TRADED_COMMON_SHARE'))
    inputs=dict(denominator_review=diag,methods=[])
    core=owner.denominator_review(inputs,[],business_only=True)
    assert core['filing_limits']=={'PER':[reasons[0]]}
    assert not core['direct_fy1'] and 'own_ohlc_rejected' not in core
    final=owner.denominator_review(inputs,[],business_only=False)
    assert final['forward_multiple_without_estimate'] and final['own_ohlc_rejected']
    lines=' '.join(owner._denominator_lines(final))
    assert all(x in lines for x in ['연속 분기','종가 비교','역산하지'])
    value=dict(candidate=None,method_review_audit=[{}],selection=dict(rationale='실적 검토 필요'),
               economic_review_context=dict(denominator_review=final))
    assert '종가 비교 보류' in owner.presentation_lines(value,compact=True)[0]


@pytest.mark.parametrize('change',['valid','annual','end','reproof','quote','legacy','issuer'])
def test_reported_yield_requires_actual_trailing_qualification(change):
    ctx=dict(provider='official_filing',official_reproof=True,period_basis='TTM',period_end='2026-09-30',
             scenario_use='CONDITIONAL_REVIEW',comparison_eligible=True)
    d=dict(ref_id='a',kind='REPORTED_EPS',origin='DERIVED_VERIFIED_VALUE',value=4,
           period='2026-09-30',source_context=ctx)
    q=dict(denominator_ref='a',kind=d['kind'],quote_state='QUALIFIED_COMPLETED_CLOSE',
           quote_value=80,combined_price_authority=False)
    if change=='annual':ctx.update(period_basis='ANNUAL')
    if change=='end':ctx.update(period_end='2026-06-30')
    if change=='reproof':ctx.update(official_reproof=False)
    if change=='quote':ctx.update(comparison_eligible=False)
    if change=='issuer':d.update(origin='PROVIDER_REPORTED_VALUE')
    attach_reported_yield([q],[d],include_filing_ttm=change!='legacy')
    assert q.get('reported_yield_pct')==(5.0 if change=='valid' else None)


def test_denial_only_missing_price_retains_reasons_not_a_selected_denominator(tmp_path):
    from tests.test_completed_price_state import project
    from tests.test_official_current_multiple_binding import _sec_documents
    from app.services.completed_price_state import project_state
    from app.services.unavailable_price_valuation import derive,parse_view
    args,_=project('missing')
    state=project_state(**args)
    security=dict(args['security'],cik='42',issuer_type='adr',security_type='ads')
    plan=dict(ticker=security['ticker'],issuer='42',provider='sec_edgar',market='us',
              cutoff=state.target_session.isoformat()+'T23:00:00+00:00',
              security=security,run_id=state.source_generation)
    acq,receipts=_sec_documents(tmp_path,plan,'PBR')
    quote=dict(contract='current-price-context-v2',current_price=None,currency='USD',
               price_basis='UNAVAILABLE_COMPLETED_CLOSE',price_state=state.model_dump(mode='json'))
    args=dict(ticker=state.ticker,run_id=state.source_generation,security=security,price=quote,
              projection=dict(fields=[],snapshots=[],quality_bundles=[]),price_state=state,native_input=None)
    assert derive(**args).independent_filing_denominators is None
    view=derive(**args,denominator_source_inputs=dict(plan=plan,acquisition=acq,directory=tmp_path,receipts=receipts))
    receipt=view.independent_filing_denominators
    assert receipt and not receipt['current_multiple_authority']
    assert not any(item['selected'] for item in receipt['inventory'])
    assert all(not r['qualified'] and r['value'] is None and not r['quote_basis_comparable']
               and r['reasons']==['DEPOSITARY_OR_ISSUER_BRIDGE_HAS_NO_TRADED_SHARE_CONVERSION']
               for r in receipt['methods'].values())
    assert parse_view(view.model_dump(mode='json'))==view
    changed=deepcopy(view.model_dump(mode='json'))
    changed['independent_filing_denominators']['methods']['PER']['qualified']=True
    with pytest.raises(ValueError,match='independent_filing_denominator_source_binding'):
        parse_view(changed)


def test_diagnostics_reach_selected_report_but_do_not_create_authority():
    view,security,_=admitted_view()
    _,_,_,sem=reviewed_semantic(view,security)
    result=owner.accept_selection(selection_for(sem),sem)
    lines=owner.presentation_lines(result)
    assert '공급자 TTM EPS' in ' '.join(lines)
    assert result['economic_review_context']['denominator_review']['earnings']==['PROVIDER_TTM']
    assert result['action_authority'] is False
