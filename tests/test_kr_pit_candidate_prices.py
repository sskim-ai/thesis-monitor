"""Official filing and chart prices meet only at the proven share-unit boundary."""
from copy import deepcopy

import pytest

from app.services.current_fresh_valuation import CurrentValuationView
from app.services.filing_per_share import KIS_FILING_CLOSE_BASIS
from app.services.historical_valuation_service import append_official_history_candidates
from app.services.new_buyer_input_owner import official_price_diagnostics
from app.services.new_buyer_request_owner import economic_price_diagnostics
from app.services.security_valuation_basis import unresolved_basis
from app.services.unified_snapshot_contract import digest
from tests.test_phase2_kr_multiple_history import view, with_sufficient_official_history


def qualified_view(*, observed_weeks=209, full_price_basis=True, metric='PER'):
    original = with_sufficient_official_history(view('2026-11-30', multiple=2))
    data = original.model_dump(mode='json')
    roles = ['adjusted_daily', 'adjusted_weekly', 'unadjusted_weekly_valuation', 'kis_regular_daily']
    if not full_price_basis:
        roles.remove('kis_regular_daily')
    source = dict(method=KIS_FILING_CLOSE_BASIS, numerator=100, price_basis='regular_close',
        quote_session=data['price_session'], source_sha256=[digest(k+'source') for k in roles],
        role_receipts={k:digest(k+'receipt') for k in roles})
    proof = dict(data['official_per_share']['PER'], value=50, price_basis_evidence=source)
    history = data['retained_multiple_history']['methods']['PER']
    history['statistics'].update(metric='price_to_book' if metric=='PBR' else 'trailing_pe',
        percentile_25=2, percentile_50=2, percentile_75=2, percentile_90=2,
        deduplicated_observation_count=observed_weeks, history_coverage_ratio=0.95)
    history.update(source_kind='RECONSTRUCTED_DART_PIT', archive_sha256=digest('dataset'),
        coverage=dict(target_weeks=261,valid_weeks=observed_weeks,observed_weeks=observed_weeks+10,
            valid_ratio=observed_weeks/261, nonpositive_weeks=10, max_weeks_per_version=17,
            first_valid_session='2021-12-03',last_valid_session='2026-11-27',
            reasons={'INAPPLICABLE_NONPOSITIVE_DENOMINATOR':10}))
    data['retained_multiple_history']['methods'] = {metric:history}
    data.update(price=103,price_basis='adjusted_close',official_per_share={metric:proof})
    chart = dict(value=103,currency='KRW',as_of='2026-11-30',basis='adjusted_close')
    security = dict(canonical_security_id=original.security_id,security_type='common_stock')
    price = dict(currency='KRW',price_basis=chart['basis'],as_of_date=chart['as_of'])
    data['price_context_sha256'] = digest(price)
    data['security_basis_receipt'] = unresolved_basis(ticker=original.ticker,run_id=original.run_id,
        security=security,price=price,inventory=data['denominator_candidate_inventory'],
        methods=data['official_per_share'])
    ctx = dict(ticker=original.ticker,current_price=chart,
        r2_valuation=dict(historical_context_only=True,compensating_discount=False,
            option=dict(archetype='MATURE_VALUE_DEFENSIVE',valuation_regime_tier='BASE')))
    return CurrentValuationView.model_validate(data), ctx


@pytest.mark.parametrize('metric', ['PER','PBR'])
def test_official_100_and_chart_103_have_distinct_positions_without_changing_technical_price(metric):
    value, ctx = qualified_view(metric=metric)
    frozen = deepcopy(ctx)
    result = append_official_history_candidates(None,value,ctx)
    assert len(result['candidates'])==3
    assert ctx==frozen and result['current_price']==ctx['current_price']==dict(
        value=103,currency='KRW',as_of='2026-11-30',basis='adjusted_close')
    if metric=='PER':
        assert value.official_per_share['PER']['simple_multiple']==100/50
    for row in result['candidates']:
        assert row['origin']=='OFFICIAL_PIT_WEEKLY'
        assert row['low']==row['high']==100
        assert row['relation_to_price']==row['official_price_context']['relation_to_band']=='INSIDE'
        assert row['official_price_context']['value']==100
        assert row['chart_price_context']['value']==103 and row['chart_price_context']['relation_to_band']=='ABOVE'
        assert row['quote_basis_comparable']
        assert row['formula_inputs']['denominator_value']==50
        assert row['history_sample']['valid_weeks']==209 and row['history_sample']['target_weeks']==261
        assert row['history_sample']['valid_ratio']==209/261
        assert row['history_sample']['span_coverage_ratio']==0.95
        assert row['history_sample']['max_weeks_per_version']==17
        assert row['history_sample']['archive_sha256'] in row['evidence_refs']
        assert row['current_denominator_period']['period_end']=='2021-01-02'


@pytest.mark.parametrize('kwargs', [dict(observed_weeks=208),dict(full_price_basis=False)])
def test_archived_coverage_and_exact_kiwoom_kis_receipt_roles_are_both_required(kwargs):
    value, ctx=qualified_view(**kwargs)
    assert append_official_history_candidates(None,value,ctx) is None


def test_missing_distribution_still_carries_counts_in_compact_b2_diagnostics():
    current, ctx=qualified_view(observed_weeks=208)
    current.retained_multiple_history['methods']['PER']['status']='INSUFFICIENT'
    subject=official_price_diagnostics(dict(valuation_view=current.model_dump(mode='json')),ctx)
    diagnostics=economic_price_diagnostics(subject,dict(active_risk_refs=[],confidence_veto_refs=[],
        business_gate=dict(v2_business_gate_pass=True),valuation_evaluability=dict(evaluability_state='EVALUABLE')))
    assert diagnostics['arithmetic_count']==0
    assert diagnostics['archive_history']['PER']['valid_weeks']==208
    assert diagnostics['archive_history']['PER']['target_weeks']==261
    assert diagnostics['archive_history']['PER']['nonpositive_weeks']==10
    assert diagnostics['official']['PER']['reported_per_share']['official_price_context']['value']==100
