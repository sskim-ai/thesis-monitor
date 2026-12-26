"""Check the projection boundary without a model or provider call."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.model_input_projection import project_context
from app.services.production_monitoring_session import (
    ProductionMonitoringSession, verify_model_input_files,
)
from app.services.unified_snapshot_contract import digest
from scripts.m12ds_r4_r4_schemas import obj, string


def test_core_projection_keeps_full_authority_and_binds_actual_prompt(tmp_path):
    subject = 'ABC'
    record = {'ref_id': 'REF_BUSINESS', 'allowed_uses': ['CONTEXT', 'OVERALL_DIRECTION'],
              'source_metadata_sha256': '2' * 64, 'denial_reasons': ['RECURRENCE_UNPROVEN']}
    source = {subject: {'metadata': [{'ref_id': 'REF_BUSINESS', 'category': 'earnings'}],
              'authority': {'authority_records': [record, {'ref_id': 'REF_ENTRY',
                            'allowed_uses': ['CONTEXT', 'ENTRY', 'PRICE_ENTRY_CONTEXT']}]},
              'economic_context': {'observations': [{'ref_id': 'REF_CASH', 'observation': {
                  'metric': 'operating_cash_flow', 'value': -3, 'period_start': '2026-01-01',
                  'period_end': '2026-09-30', 'statement_basis': 'consolidated', 'unit': 'KRW'}}]},
              'observed_propositions': {'OP': {'source_ref': 'REF_BUSINESS', 'text': 'Deteriorating',
                                               'effect': 'DIRECTIONAL_NEGATIVE'}}}}
    frozen = deepcopy(source)
    spec = {'market': 'us', 'batch': 1, 'subjects': [subject]}
    session = SimpleNamespace(market='us', gen='test', source_gen='test-source', requests=tmp_path,
        batch_topology=lambda: [spec], decision_batch_topology=lambda: [spec], compact_model_input=True,
        _active_local_read=lambda: None, _manual_source_owner=None, _verify_native_source=lambda: None,
        _core_recovery_specs={})
    schema = obj({'status': string()})
    request = ProductionMonitoringSession.capture(session, 'core', spec, source, schema, 'Judge')
    session.captured = {'CORE': [deepcopy(request)]}
    ProductionMonitoringSession.verify_model_build(session, 'CORE', request)
    result = request['payload']['input'][subject]
    assert source == frozen and result['economic_context'] == source[subject]['economic_context']
    assert result['observed_propositions'] == source[subject]['observed_propositions']
    assert result['authority']['authority_records'] == [
        {'ref_id': 'REF_BUSINESS', 'allowed_uses': ['CONTEXT', 'OVERALL_DIRECTION'],
         'denial_reasons': ['RECURRENCE_UNPROVEN']}]
    folder = Path(request['directory'])
    from app.services.decision_comparison_guidance import MARKER, VERSION
    captured = deepcopy(source)
    captured[subject][MARKER] = VERSION
    assert verify_model_input_files(folder, request, schema) == captured
    receipt = json.loads((folder/'wire-projection.json').read_text())
    assert digest(receipt) == request['wire_projection_sha256']
    assert receipt['omitted_refs'] == ['REF_ENTRY']
    assert set(receipt['retained_refs']) >= {'REF_BUSINESS', 'REF_CASH'}
    # A backend-only edit still invalidates the sealed request, although the wire view did not change.
    captured[subject]['authority']['authority_records'][0]['source_metadata_sha256'] = '9' * 64
    (folder/'subject-context.json').write_text(json.dumps(captured))
    with pytest.raises(ValueError, match='wire_projection_drift'):
        ProductionMonitoringSession.verify_model_build(session, 'CORE', request)


def test_b_keeps_permission_polarity_prices_and_distinct_timeframes():
    common = dict(category='technical_feature', label='daily:provider-native:RSI14',
        as_of='2026-12-02', unit=None, value='2.0', numeric_prose_eligible=True,
        statement=('Provider native RSI14; ohlcv-analyst-native-38-v1; '
                   'completed-bar technical context for entry assessment; provider formula and value preserved.'))
    evidence = [
        dict(common, ref_id='native:ref-1'),
        dict(common, ref_id='native:ref-2', as_of='2026-11-25', statement='Old negative observation'),
        {'ref_id': 'far-1', 'category': 'price_structure', 'value': 120},
        {'ref_id': 'near-1', 'category': 'price_structure', 'value': 105},
    ]
    permission = {'allowed_uses': ['ENTRY'], 'denial_reasons': ['NOT_VALUATION']}
    native = {'indicator_schema': 'ohlcv-analyst-native-38-v1', 'periods': {
        'daily': {'indicators': {'RSI14': 2.0}, 'evidence_refs': {'RSI14': 'native:ref-1'}, 'as_of': '2026-12-02',
                  'recent_comparison': {'close': [100, 98]}, 'recent_path': {'close': [100, 98]}}}}
    quote = {'price': 100, 'basis': 'actual_close', 'currency': 'USD'}
    candidates = [{'entry': 96, 'close': 100, 'near_barrier': 105, 'invalidation': 92, 'rr': 2.25}]
    input_row = dict(decision_evidence=evidence, native_technical_context=native, current_price=quote,
        tactical_candidates=candidates,
        r2_eligible_range_catalog=dict(current_price=dict(quote, basis='scenario_entry'),
                                       tactical_candidates=candidates),
        source_use_projection={'source_permissions': [dict(permission, ref_id=e['ref_id']) for e in evidence]},
        r2_policy_capability={'holder_risk': ['adverse-business:1']})
    wire, detail = project_context('B', {'XYZ': input_row})
    row = wire['XYZ']
    assert row['current_price'] == quote and row['tactical_candidates'] == candidates
    assert row['r2_eligible_range_catalog']['current_price']['basis'] == 'scenario_entry'
    assert row['r2_policy_capability']['holder_risk'] == ['adverse-business:1']
    assert row['decision_evidence'][0]['same_native_field'] == ['daily', 'RSI14']
    assert row['decision_evidence'][1:] == evidence[1:]
    assert row['source_use_projection']['source_permission_groups'] == [
        dict(permission, ref_ids=[e['ref_id'] for e in evidence])]
    assert row['native_technical_context']['periods']['daily']['recent_comparison'] == {'close': [100, 98]}
    assert detail['omitted_refs'] == [] and evidence[0]['value'] == '2.0'


def test_market_and_b2_keep_conflicts_periods_and_permissions():
    market = {'packet_eligible_refs': ['R'], 'request_eligible_refs': ['R'],
              'parity_matrix': [{'ref': 'R', 'reason': 'CONFLICT', 'source_sha256': 'a' * 64}],
              'completed_kr_night_context': {'observations': [{'fact_ref': 'R',
                  'reference_session': 'NIGHT', 'reference_date': '2026-12-01',
                  'period_references': {'D': 'COMPLETE', 'W': 'IN_PROGRESS'}}]}}
    wire, receipt = project_context('MARKET', market)
    assert wire['completed_kr_night_context'] == market['completed_kr_night_context']
    assert wire['parity_matrix'] == [{'ref': 'R', 'reason': 'CONFLICT'}]
    assert wire['request_eligible_refs'] == ['R'] and receipt['retained_refs'] == ['R']
    valuation = {'metric_resolution_refs': ['r1'], 'metric_blocker_refs': ['r2']}
    b2 = {'authority_digests': {'core': 'c' * 64}, 'valuation_evaluability': valuation,
          'valuation_metric_resolution_refs': ['r1'], 'valuation_metric_blocker_refs': ['different'],
          'timing_context': {'state': 'READY', 'evidence_refs': ['p1']}, 'timing_refs': ['p1'],
          'economic_context': {'observations': [{'ref_id': 'n1', 'value': -14, 'period_type': 'standalone'}]}}
    wire, _ = project_context('B2', b2)
    assert 'valuation_metric_resolution_refs' not in wire and wire['valuation_metric_blocker_refs'] == ['different']
    assert wire['economic_context'] == b2['economic_context']
    assert wire['timing_context'] == b2['timing_context']


def test_pass_a_retains_only_its_input_business_evidence():
    from scripts.m12cq_two_pass_contract import pass_a_leakage_scan

    row = {'eligible_non_price_evidence': [{'ref_id': 'business-ref', 'statement': 'Margins weakened'}],
           'accepted_fundamental_claims': [{'claim_ref': 'claim', 'polarity': 'NEGATIVE',
                                          'parent_source_refs': ['business-ref']}],
           'source_evidence_binding': {'validated_source_metadata_sha256': '8' * 64}}
    ctx = {'NEW': row}
    assert pass_a_leakage_scan(list(ctx.values()))['status'] == 'PASS'
    result, _ = project_context('A', ctx)
    assert pass_a_leakage_scan(list(result.values()))['status'] == 'PASS'
    assert result == {'NEW': {key: val for key, val in row.items() if key != 'source_evidence_binding'}}
