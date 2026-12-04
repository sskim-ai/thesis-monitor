"""Current entry quality reaches B2 and presentation through the same owner."""
from copy import deepcopy

import pytest

from app.services import new_buyer_base_contract as base
from app.services import new_buyer_request_owner as owner
from app.services.detailed_stock_message_v2 import _entry_assessment, _entry_lines, final_entry_action
from app.services.entry_candidate_basis import selected_entry_scenario
from app.services.entry_execution_context import bind_subject
from app.services.new_buyer_input_owner import tactical_catalog
from app.services.unified_snapshot_contract import digest
from tests.test_b2_compact_output import _wire
from tests.test_c43_offline import fixture
from tests.test_newbuyer_b2_v2 import inputs


def request_for(context):
    data = inputs(legacy=False)
    frozen, subject = data['v1_request'], data['v1_request']['subject']
    context = deepcopy(context)
    context['ticker'] = subject['ticker']
    context['source_evidence_binding']['source_generation_id'] = subject['source_generation_id']
    subject.update(current_price=deepcopy(context['current_price']), selected_tactical_candidate='watch',
        tactical_catalog=tactical_catalog(context, subject['ticker'], subject['security_id'],
            source_generation_id=subject['source_generation_id']))
    subject['frozen_authority']['context'] = digest(context)
    selected = next(row for row in subject['tactical_catalog'] if row['candidate_id'] == 'watch')
    scenario = selected_entry_scenario(context, selected)
    if scenario:
        subject['selected_entry_scenario'] = scenario
    subject['entry_execution_context'] = bind_subject(subject, context)
    frozen['output_schema'] = base.output_schema(subject)
    frozen['request_sha256'] = digest({key: value for key, value in frozen.items() if key != 'request_sha256'})
    request = owner.build_request(**data, compact_wire=True)
    branch = next(row for row in request['output_schema']['anyOf']
                  if row['properties']['new_buyer']['const'] == 'ATTRACTIVE')
    verdict, expanded, _ = owner.evaluate_wire_output(_wire(branch), request,
        expected_request_sha256=request['request_sha256'])
    assert verdict['status'] == 'PASS', verdict
    return request, expanded['new_buyer_shadow'], context


@pytest.mark.parametrize('condition,quality,state', [
    ('favorable', 'SUPPORTED', 'FAVORABLE_NOW'),
    ('poor_rr', 'CAUTION', 'WAIT_FOR_CONFIRMATION'),
    ('overlap', 'CAUTION', 'WAIT_FOR_CONFIRMATION'),
    ('invalidated', 'BLOCKED', 'WAIT_FOR_CONFIRMATION'),
    ('rr_reference_only', 'INSUFFICIENT_EVIDENCE', 'WAIT_FOR_CONFIRMATION'),
])
def test_location_is_independent_of_entry_readiness_in_actual_b2_wire(condition, quality, state):
    context = fixture()
    if condition == 'poor_rr':
        context['decision_evidence'][-1]['statement'].update(ratio=0.7, target=11.4, classification='poor_chase')
    elif condition == 'overlap':
        row = dict(ref_id='canonical:chart:structure:nearest_resistance:1', as_of='2026-11-23',
            label='chart_resistance_zone', statement=dict(currency='USD', timeframe='daily', zone_low=10, zone_high=12))
        context['decision_evidence'].append(row)
        context['source_use_projection']['source_permissions'].append(dict(ref_id=row['ref_id'], allowed_uses=['ENTRY']))
    elif condition == 'invalidated':
        context['decision_evidence'][3]['statement']['status'] = 'hard_invalid'
    elif condition == 'rr_reference_only':
        context['source_use_projection']['source_permissions'][-1]['allowed_uses'] = ['DISPLAY']
    before = deepcopy(context)
    request, output, bound = request_for(context)
    semantic = owner.semantic_input(request)
    timing = output['timing_context']
    assert (timing['relation'], timing['state'], timing['execution_quality']) == ('INSIDE', state, quality)
    assert request['provider_request']['input']['timing_context']['state'] == state
    assert request['provider_request']['input']['entry_execution_context']['quality'] == quality
    result = _entry_assessment(semantic, timing, bound, 'us', '2026-11-23')
    assert result.quality == quality and output['new_buyer'] == 'ATTRACTIVE'
    lines, _ = _entry_lines(output, semantic, bound, 'us', '2026-11-23', assessment=result)
    assert '지지 구간 안' in '\n'.join(lines)
    assert lines[-1] == '최종 신규매수 행동: ' + final_entry_action(output, semantic, result)
    assert ('신규 매수 검토 가능' in lines[-1]) == (quality == 'SUPPORTED')
    assert context == before


def test_selected_scenario_current_rr_does_not_use_hypothetical_or_other_candidate_rr():
    context = fixture()
    scenario = dict(chart_only=True, reference_price=10, invalidation=8, current_target=11.4,
        current_rr=0.7, classification='poor_chase', band_target=16, band_rr=4,
        rr2_intersection='EMPTY', current_recovery='not_reclaimed', status='wick_only_review',
        active_obstacle=False, band_overlap=False,
        observed_support_reclaim=dict(break_date='2026-11-19', reclaim_date='2026-11-20'))
    context['decision_evidence'][2]['statement']['entry_scenario'] = scenario
    # The global current RR is favorable for a different support; the selected
    # source scenario above is the only applicable risk/reward owner.
    request, output, bound = request_for(context)
    semantic = owner.semantic_input(request)
    assert output['timing_context']['state'] == 'WAIT_FOR_CONFIRMATION'
    result = _entry_assessment(semantic, output['timing_context'], bound, 'us', '2026-11-23')
    assert result.scenario['current_rr'] == 0.7 and result.quality == 'CAUTION'
    action = final_entry_action(output, semantic, result)
    assert '손익비 불리' in action and '손익비 2배 구간 없음' in action
    assert '신규 매수 검토 가능' not in action
    assert semantic['selected_entry_scenario']['current_recovery'] == 'not_reclaimed'
    assert semantic['selected_entry_scenario']['observed_support_reclaim'] == scenario['observed_support_reclaim']


def test_frozen_assessment_is_rechecked_at_render_and_cannot_be_tampered():
    request, output, context = request_for(fixture())
    semantic = deepcopy(owner.semantic_input(request))
    semantic['entry_execution_context']['quality'] = 'BLOCKED'
    with pytest.raises(ValueError, match='entry_execution_assessment_drift'):
        _entry_assessment(semantic, output['timing_context'], context, 'us', '2026-11-23')


def test_legacy_subject_keeps_its_original_location_contract():
    subject = inputs()['v1_request']['subject']
    assert 'entry_execution_context' not in subject
    result = base.timing(subject)
    assert result['state'] == 'FAVORABLE_NOW' and 'execution_quality' not in result
