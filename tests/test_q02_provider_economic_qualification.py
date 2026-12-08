"""Retained source replay, without a provider/model call or a new AI acceptance."""
from copy import deepcopy
import gzip
import json
from pathlib import Path

import pytest

from app.services.current_fresh_valuation import CurrentValuationView, official_current_bindings
from app.services.detailed_stock_message_service import _valuation_rows
from app.services.new_buyer_input_owner import qualified_facts
from app.services.provider_valuation_calibration_context import (
    calibration_context, context_prompt, require_direction_isolation,
    validate_calibration_output, with_axis_refs,
)
from app.services.provider_valuation_economic_qualification import (
    REFERENCE_ONLY, attach, decision_for, model_context, display_restricted_refs,
)
from app.services.unified_snapshot_contract import digest
from scripts import newbuyer_coverage_cells as cells
from scripts.m12ds_r2_schemas import obj


@pytest.fixture(scope='module')
def retained():
    path = Path(__file__).parent / 'fixtures/provider_valuation_q02_20261204.json.gz'
    return json.loads(gzip.decompress(path.read_bytes()))


@pytest.mark.parametrize('ticker', ['CORZ', 'TSLA', 'WULF', 'MU', 'SNDK'])
def test_retained_view_and_snapshot_bytes_are_unchanged(retained, ticker):
    original = retained[ticker]['valuation_view']
    view = CurrentValuationView.model_validate(original)
    assert view.model_dump(mode='json') == original
    assert digest(view.model_dump(mode='json')) == retained[ticker]['original_view_sha256']
    assert 'economic_qualification' not in view.model_dump(mode='json')
    new = attach(view)
    assert [m.model_dump(mode='json') for m in new.metrics] == original['metrics']
    assert new.provider_reference_context == original['provider_reference_context']
    assert new.official_per_share == original['official_per_share']


def test_corz_conflict_is_reference_only_without_inventing_a_corrected_pbr(retained):
    view = attach(CurrentValuationView.model_validate(retained['CORZ']['valuation_view']))
    decision = decision_for(view, 'PBR')
    assert decision['status'] == REFERENCE_ONLY
    assert decision['value'] == 0.37506 and decision['display_eligible']
    assert not decision['judgment_eligible']
    assert not decision['new_buyer_valuation_context_eligible']
    assert not decision['holder_valuation_context_eligible']
    reported = decision['diagnostics']['reported_equity']
    assert {r['value'] for r in reported} == {-1092078000}
    assert {r['period_end'] for r in reported} == {'2026-09-30'}
    comparison = decision['diagnostics']['quote_comparison'][0]
    assert comparison['reference_quote_quotient'] == pytest.approx(11.71 / 0.20023)
    assert comparison['arithmetic_error_proven'] is False
    assert comparison['replacement_ratio_authorized'] is False
    context = calibration_context(view)
    binding = context['facts'][decision['fact_ref']]
    assert binding['fact']['fields']['price_to_book'] == 0.37506
    assert binding['registry']['registered']
    assert binding['registry']['financial_quality_state'] == 'reference_only_unresolved_conflict'
    assert not binding['registry']['judgment_eligible']
    assert qualified_facts({'valuation_context': context}, view.ticker, view.run_id, valuation_view=view) == {}
    row = next(r for r in _valuation_rows(view) if r.row_id == 'valuation:PBR')
    assert '0.38배' in row.text and '참조 전용' in row.text and '판단에서 제외' in row.text
    assert '58.48배' not in row.text


def test_conflicted_ref_cannot_enter_either_axis_and_does_not_force_a_global_failure(retained):
    view = attach(CurrentValuationView.model_validate(retained['CORZ']['valuation_view']))
    context = calibration_context(view)
    schema = obj(dict(overall=obj({'overall_reason': {'type': 'string'}}),
        holder_axis={'anyOf': [obj({'holder_reason': {'type': 'string'}})]},
        new_buyer_axis={'anyOf': [obj({'new_buyer_reason': {'type': 'string'}})]}))
    bounded = with_axis_refs(schema, context)
    for axis in ('holder', 'new_buyer'):
        field = bounded['properties'][axis + '_axis']['anyOf'][0]['properties'][axis + '_valuation_refs']
        assert field['maxItems'] == 0
    output = dict(overall=dict(overall_reason='사업 근거 유지'),
        holder_axis=dict(holder_reason='PBR 산정 기준 상충으로 판단에서 제외', holder_valuation_refs=[]),
        new_buyer_axis=dict(new_buyer_reason='PBR 기준 미확인', new_buyer_valuation_refs=[]))
    assert validate_calibration_output(output, context)['status'] == 'PASS'
    for axis in ('holder', 'new_buyer'):
        bad = deepcopy(output)
        bad[axis + '_axis'][axis + '_valuation_refs'] = [decision_for(view, 'PBR')['fact_ref']]
        with pytest.raises(ValueError, match='valuation_axis_ref_not_owned'):
            validate_calibration_output(bad, context)
    with pytest.raises(ValueError, match='valuation_directional_input_leak'):
        require_direction_isolation({'valuation_context': context})


def test_coverage_denial_stays_metric_scoped_and_preserves_the_original_snapshot_permission(retained):
    view = attach(CurrentValuationView.model_validate(retained['CORZ']['valuation_view']))
    metric = next(m for m in view.metrics if m.metric == 'PBR')
    source = dict(valuation_view=view.model_dump(mode='json'), fresh_run_id=view.run_id)
    security = retained['CORZ']['security']
    rows = [cells.native_cell(req, view.ticker, decision_for(view, 'PBR')['fact_ref'], source,
        metric.native_snapshot.model_dump(mode='json'), security, validated_metric=metric)
        for req in cells.requirements('PBR', 'ATOMIC', security)]
    denied = [r for r in rows if r['owner_state'] == 'DENIED']
    assert len(denied) == 1 and denied[0]['category'] == 'VALUATION_SOURCE_QUALITY'
    assert denied[0]['scope_level'] == 'METRIC_SCOPED'
    assert denied[0]['coverage_disposition'] == 'PROVEN_APPLICABLE'
    assert not denied[0]['owner_field_eligibility']['new_buyer_valuation_context_eligible']
    assert denied[0]['owner_field_eligibility']['provider_snapshot_new_buyer_valuation_context_eligible']
    assert metric.native_snapshot.new_buyer_valuation_context_eligible


@pytest.mark.parametrize(('ticker', 'metric'), [('TSLA', 'PBR'), ('WULF', 'PBR'), ('MU', 'PER')])
def test_independently_owned_official_current_multiple_survives(retained, ticker, metric):
    old = CurrentValuationView.model_validate(retained[ticker]['valuation_view'])
    new = attach(old)
    before, after = official_current_bindings(old), official_current_bindings(new)
    assert before.keys() == after.keys()
    for name in before:
        assert before[name]['registry'] == after[name]['registry']
        assert {k: v for k, v in before[name]['fact'].items() if k != 'current_view_sha256'} == {
            k: v for k, v in after[name]['fact'].items() if k != 'current_view_sha256'}
    context = calibration_context(new)
    facts = qualified_facts({'valuation_context': context}, ticker, new.run_id, valuation_view=new)
    assert facts['official-current-valuation:' + new.security_id + ':' + metric]['source_kind'] == 'OFFICIAL_CURRENT_MULTIPLE'


def test_quote_quotient_difference_alone_is_not_a_threshold_or_arithmetic_verdict(retained):
    view = attach(CurrentValuationView.model_validate(retained['SNDK']['valuation_view']))
    decision = decision_for(view, 'PBR')
    assert decision['judgment_eligible']
    diagnostic = decision['diagnostics']['quote_comparison'][0]
    assert diagnostic['provider_multiple'] != diagnostic['reference_quote_quotient']
    assert not diagnostic['arithmetic_error_proven'] and not diagnostic['replacement_ratio_authorized']


def test_rehashing_a_forged_permission_cannot_override_the_source_bound_decision(retained):
    view = attach(CurrentValuationView.model_validate(retained['CORZ']['valuation_view']))
    bad = view.model_dump(mode='json')
    receipt = bad['economic_qualification']
    decision = next(r for r in receipt['decisions'] if r['metric'] == 'PBR')
    decision.update(judgment_eligible=True, new_buyer_valuation_context_eligible=True,
                    holder_valuation_context_eligible=True, status='JUDGMENT_ELIGIBLE', reason_codes=[])
    decision['decision_sha256'] = digest({k: v for k, v in decision.items() if k != 'decision_sha256'})
    receipt['receipt_sha256'] = digest({k: v for k, v in receipt.items() if k != 'receipt_sha256'})
    with pytest.raises(ValueError, match='valuation_economic_qualification_binding'):
        CurrentValuationView.model_validate(bad)


def test_new_guidance_is_not_injected_into_retained_calibration_context(retained):
    old = CurrentValuationView.model_validate(retained['CORZ']['valuation_view'])
    old_context = calibration_context(old)
    new_context = calibration_context(attach(old))
    assert 'REFERENCE_ONLY_UNRESOLVED_CONFLICT' not in context_prompt({'CORZ': {'valuation_context': old_context}})
    assert 'REFERENCE_ONLY_UNRESOLVED_CONFLICT' in context_prompt({'CORZ': {'valuation_context': new_context}})


def test_source_use_restriction_cannot_reappear_through_nested_diagnostics(retained):
    view = attach(CurrentValuationView.model_validate(retained['CORZ']['valuation_view']))
    receipt = view.economic_qualification
    before = deepcopy(receipt)
    decision = decision_for(view, 'PBR')
    direct = decision['diagnostics']['provider_direct'][0]['ref_id']
    evidence = decision['diagnostics']['reported_equity'][0]['source_sha256']
    reference = model_context(receipt)
    retained_pbr = next(r for r in reference['decisions'] if r['metric'] == 'PBR')
    assert retained_pbr['value'] == 0.37506 and retained_pbr['status'] == REFERENCE_ONLY
    denied = model_context(receipt, blocked_refs=[decision['fact_ref'], direct, evidence])
    denied_pbr = next(r for r in denied['decisions'] if r['metric'] == 'PBR')
    assert denied_pbr['value'] is None and denied_pbr['diagnostics'] == {}
    assert denied_pbr['status'] == 'SOURCE_USE_RESTRICTED'
    assert not denied_pbr['display_eligible'] and not denied_pbr['judgment_eligible']
    assert set(denied['display_restricted_refs']) >= {decision['fact_ref'], direct, evidence}
    direct_denied = model_context(receipt, blocked_refs=[direct, evidence])
    pbr = next(r for r in direct_denied['decisions'] if r['metric'] == 'PBR')
    assert pbr['value'] == 0.37506 and pbr['diagnostics']['provider_direct'] == []
    assert not pbr['diagnostics']['quote_comparison'] and not pbr['diagnostics']['reported_equity']
    assert 'POSITIVE_PROVIDER_PBR_WITH_NONPOSITIVE_REPORTED_EQUITY' not in pbr['reason_codes']
    own_role = dict(owner_contract=decision['contract'], owner_ref=decision['decision_sha256'],
        scope='METRIC_SCOPED', affected_metric_refs=[decision['fact_ref']], reason_codes=decision['reason_codes'])
    assert display_restricted_refs([own_role], receipt) == set()
    other_role = dict(own_role, owner_contract='EXPLICIT_DISPLAY_DENIAL')
    assert display_restricted_refs([own_role, other_role], receipt) == {decision['fact_ref']}
    assert receipt == before


def test_fresh_source_coverage_and_b2_continue_with_independent_usable_metrics(tmp_path):
    from app.services.fresh_financial_stock_owner import assemble_fresh_stock
    from app.services.current_source_coverage import SourceOwners
    from app.services.unified_source_policy import UnifiedSourcePolicy
    from app.services.unified_snapshot_contract import encoded
    from app.services.unified_run_artifacts import sha256_bytes
    from tests.rev8_source_fixtures import POLICY, fresh_inputs
    from tests.rev28_native_fixtures import native_input
    from app.services import new_buyer_input_owner as base_owner
    from app.services import new_buyer_request_owner as request_owner
    from tests.test_newbuyer_b2_shadow import inputs as base_inputs
    from tests.test_newbuyer_b2_v2 import outputs, validate
    from tests.test_newbuyer_b2_v2_coverage import compose

    policy = UnifiedSourcePolicy(POLICY.allowed_providers | frozenset({'finnhub', 'kiwoom_rest'}))
    inputs = fresh_inputs(tmp_path, 'IBM', verified_identity=True, policy=policy)
    financial = inputs['financial_inputs']
    security = financial['plan']['security']
    plan = inputs['technical_inputs']['plan']
    inputs['valuation_inputs'] = native_input(security, start=plan.frozen_at,
        run=plan.run_id, policy=policy)
    path = tmp_path / financial['acquisition']['companyfacts_artifact']
    body = json.loads(path.read_bytes())
    reported = body['facts']['us-gaap']['Revenues']['units']['USD'][0]
    equity = {k: v for k, v in reported.items() if k != 'start'}
    equity['val'] = -100
    body['facts']['us-gaap']['StockholdersEquity'] = {'units': {'USD': [equity]}}
    raw = encoded(body)
    path.write_bytes(raw)
    next(r for r in financial['receipts'] if r['stage'] == 'companyfacts')['raw_sha256'] = sha256_bytes(raw)
    stock = assemble_fresh_stock(**inputs)
    assert stock['status'] == 'PASS'
    owner = SourceOwners(generation=plan.run_id, stock=stock, security=security,
        collection_receipt_sha256=digest('OFFLINE_SYNTHETIC_CONFLICT'))
    result = compose(owner)
    assert result['coverage']['coverage_complete']
    states = {r['metric']: r['state'] for r in result['resolutions']['IBM']['metrics']}
    assert states['PBR'] == 'UNUSABLE_TYPED_DENIAL'
    assert states['PER'] == states['FORWARD_PE'] == 'USABLE'
    assert result['resolutions']['IBM']['evaluability']['evaluability_state'] == 'EVALUABLE'
    args = base_inputs(calibration_context(stock['valuation_view']))
    core = args['core']
    core['atomic_claims'][0]['claim'] = dict(text='Fictional supplied business observation', evidence_refs=['source:business'])
    core['binding_sha256'] = digest(dict(atomic=core['atomic_claims'], effects=core['effects']))
    args['context']['r2_policy_capability']['core_binding_sha256'] = core['binding_sha256']
    base = base_owner.build_request(**args, valuation_view=stock['valuation_view'])
    request = request_owner.build_request(enabled=True, v1_request=base,
        coverage=result['coverage'], census=result['census'], coverage_sha=result['coverage']['receipt_sha256'],
        census_sha=result['census']['receipt_sha256'], legacy_records=[])
    model = request['provider_request']['input']
    assert {r['metric'] for r in model['qualified_usable_valuation_facts'].values()} == {'PER', 'FORWARD_PE'}
    projected = model['provider_valuation_economic_qualification']
    pbr = next(r for r in projected['decisions'] if r['metric'] == 'PBR')
    assert pbr['status'] == REFERENCE_ONLY and pbr['value'] == 1.5
    assert not pbr['judgment_eligible'] and pbr['display_eligible']
    request_owner.provider_payload(request, expected_request_sha256=request['request_sha256'])
    assert all(validate(row, request)['status'] == 'PASS' for row in outputs(request))
    original = stock['valuation_view']['economic_qualification']
    per = next(r for r in original['decisions'] if r['metric'] == 'PER')
    assert 'direct_sign_caution' in per['diagnostics']
    restricted = model_context(original, blocked_refs=[per['diagnostics']['provider_direct'][0]['ref_id']])
    per = next(r for r in restricted['decisions'] if r['metric'] == 'PER')
    assert 'direct_sign_caution' not in per['diagnostics']
