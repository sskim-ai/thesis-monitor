"""Run with the existing production dependencies on Mac. Synthetic inputs only."""
from copy import deepcopy
from types import SimpleNamespace
from decimal import Decimal
import pytest

from app.services import valuation_method_owner as owner
from app.services import new_buyer_request_owner as b2
from app.services import detailed_stock_message_v2 as msg
from app.services.economic_review_context import VERSION, B2_GUIDANCE
from app.services.unified_snapshot_contract import digest
from tests.test_production_economic_methods import request_and_auth, selected_wire


def test_existing_production_method_catalog_and_renderer_new_opt_in(tmp_path):
    req, _, _ = request_and_auth(tmp_path)
    sem = b2.semantic_input(req)
    catalog = sem['valuation_method_catalog']
    assert sem['valuation_method_owner']['inputs']['economic_review_context']['version'] == VERSION
    assert catalog['economic_review_diagnostics']['version'] == VERSION
    payload = b2.provider_payload(req, expected_request_sha256=req['request_sha256'])
    assert B2_GUIDANCE in payload['prompt']
    assert 'valuation_method_owner' not in payload['input']
    assert payload['input']['valuation_method_catalog']['economic_review_diagnostics'] == catalog['economic_review_diagnostics']
    output = selected_wire(req)['new_buyer_shadow']
    value = owner.projection(sem, output)
    assert value['prices'] == {'low':3.2,'base':4.0,'high':4.8}
    assert value['preferred_value'] == 3.2 and not value['action_authority']
    assert len(owner.numeric_registry(value))==3
    assert msg._method_scenario_row(sem, output).numeric_registry_keys == tuple(r['key'] for r in owner.numeric_registry(value))
    corrupted=deepcopy(sem)
    corrupted['valuation_method_catalog']['economic_review_diagnostics']['quote_diagnostics']=[]
    if corrupted['valuation_method_catalog'] != catalog:
        with pytest.raises(ValueError, match='valuation_method_visible_catalog_changed'):
            owner.verify_semantic(corrupted)


def test_exact_numeric_registry_for_intermediate_rr_display():
    # Small synthetic chart fact and exact registry, not a production owner.
    scenario=dict(reference_price=154000, invalidation=127816.673098, current_target=207978.75,
        possible_current_barrier=174562.125, current_rr=2.06157, chart_only=True, classification='attractive',
        possible_current_barrier_basis=dict(timeframe='daily',role_basis='ROLE_TRANSITION_UNCONFIRMED',
                                             zone_low=174562.125,zone_high=175737.875))
    ref='chart:structure:nearest_supports:4'; session='2026-12-04'; ticker='SYNTHETIC'
    fact=dict(fact_id=ref, fact_type='chart_support_zone', ticker=ticker,as_of_date=session,
              fields=dict(currency='KRW',entry_scenario=scenario))
    keys=('reference_price','invalidation','current_target','possible_current_barrier',
          'possible_current_barrier_basis.zone_low','possible_current_barrier_basis.zone_high','current_rr')
    registry=[]
    for key in keys:
        value=scenario
        for part in key.split('.'):value=value[part]
        registry.append(dict(fact_id=ref,field_path='fields.entry_scenario.'+key,registered=True,prose_allowed=True,
                             unit='x' if key=='current_rr' else 'KRW',value=value))
    source=dict(packet=dict(stocks=[dict(ticker=ticker,fact_catalog=[fact],numeric_registry=registry)]),
                source_graph={ref:dict(ticker=ticker,fact_sha256=digest(fact))})
    base=SimpleNamespace(source_stock=source)
    packet=SimpleNamespace(ticker=ticker,market='kr')
    assessment=SimpleNamespace(scenario=dict(scenario,as_of=session,evidence_ref='canonical:'+ref),quality='SUPPORTED')
    old=msg._entry_scenario_row(packet,base,assessment,session)
    new=msg._entry_scenario_row(packet,base,assessment,session,economic_review=True)
    assert '중간 관찰 장벽 기준 RR 민감도' not in old.text
    assert '0.79배–0.83배' in new.text and 'ENTRY 적격 저항·행동 재판정 아님' in new.text
    registry[0]['prose_allowed']=False
    limited=msg._entry_scenario_row(packet,base,assessment,session,economic_review=True)
    assert '중간 관찰 장벽 기준 RR 민감도' not in limited.text
