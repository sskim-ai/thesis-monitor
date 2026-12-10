"""New explanation views through actual request, wire and render boundaries."""
from copy import deepcopy
import json
import socket
from types import SimpleNamespace

import pytest

from app.services import new_buyer_base_contract as base
from app.services import new_buyer_compact_output as compact
from app.services import new_buyer_request_owner as owner
from app.services import new_buyer_v2_contract as contract
from app.services.canonical_subject_preflight import synthetic_shape_probe
from app.services.decision_comparison_guidance import MARKER, VERSION
from app.services.entry_candidate_basis import selected_entry_scenario
from app.services.entry_structure_comparison import build_context as compare_entries
from app.services.exact_research_holder_review import (
    COMPARISON_VERSION, build_context, validate_context,
)
from app.services.stock_bar_context import CONTRACT as BAR_VERSION
from app.services.unified_snapshot_contract import digest
from scripts.kis_eps_wire_calibration import sealed
from scripts.newbuyer_fper_prerequisite_scope import blocker_census
from tests.test_entry_structure_comparison import DAY, context_for, zone
from tests.test_exact_research_holder_review import reviewed_output
from tests.test_exact_research_runtime import transport
from tests.test_newbuyer_b2_v2 import inputs
from tests.test_stock_bar_context import reference


@pytest.fixture(autouse=True)
def no_external(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('decision comparison tests are offline')
    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.setattr(socket, 'getaddrinfo', denied)


def request_inputs(*, with_holder=True):
    args = inputs(legacy=False)
    source, technical = context_for([
        (zone(90, 95, 'older'), 85),
        (zone(110, 112, 'newer', confirmed='2026-12-08'), 109),
        (zone(113, 114, 'denied', confirmed='2026-12-09'), 112),
    ], [zone(120, 125, 'target', resistance=True)], denied=('denied',))
    subject = args['v1_request']['subject']
    subject.update(technical)
    subject['native_technical_context'] = dict(comparison_version=1, periods={})
    subject['technical_structure_context'] = []
    selected = next(row for row in subject['tactical_catalog']
                    if row['candidate_id'] == subject['selected_tactical_candidate'])
    subject['selected_entry_scenario'] = selected_entry_scenario(source, selected)
    subject['entry_structure_comparison'] = compare_entries(source, subject)
    subject['economic_context'] = dict(observations=[dict(ref_id='source:profit',
        kind='REPORTED_COMPARISON', observation=dict(metric='operating_income',
            current_value=12, prior_comparable_value=10, currency='USD'))], relationships=[])
    for fact in subject['facts'].values():
        fact.update(ticker=subject['ticker'], security_id=subject['security_id'])
    frozen = args['v1_request']
    frozen['output_schema'] = base.output_schema(subject)
    frozen['request_sha256'] = digest({k: v for k, v in frozen.items() if k != 'request_sha256'})
    row = {k: v for k, v in args['coverage']['rows'][0].items() if k != 'receipt_sha256'}
    row = sealed(dict(row, ticker=subject['ticker'], canonical_security_id=subject['security_id'],
                      source_generation=subject['source_generation_id']))
    coverage = {k: v for k, v in args['coverage'].items() if k != 'receipt_sha256'}
    args['coverage'] = sealed(dict(coverage, rows=[row]))
    args['census'] = blocker_census([row], expected_subjects=[subject['ticker']])
    args.update(coverage_sha=args['coverage']['receipt_sha256'], census_sha=args['census']['receipt_sha256'])
    frame = None
    if with_holder:
        frame = transport('us', subject['ticker'], with_holder=True)
        payload = frame['holder_context']['context']
        raw = reference()
        raw['instrument'] = frame['stock_reference']['handoff']['instrument']
        frame['stock_reference']['handoff'] = raw
        payload['analysis_as_of'] = '2026-12-10T05:16:00+00:00'
        payload['stock'].update(handoff_sha256=digest(raw), evidence_ids=['summary', 'daily-facts'])
        payload['independent_analysis']['summary'] = (
            '초기 회복, 확인 진입, 깊은 조정과 반복 저항의 선제 축소를 조건부로 비교한다.')
        frame['holder_context']['sha256'] = digest(payload)
        args['personal_holder_context'] = build_context(frame['holder_context'], frame['stock_reference'],
            ticker=subject['ticker'], completed_session=DAY, analysis_as_of=payload['analysis_as_of'])
    return args, frame


def wire_choice(request, *, action='HOLD', technical_ref='canonical:chart:support:newer'):
    semantic = owner.semantic_input(request)
    branch = next(row for row in request['output_schema']['anyOf']
                  if row['properties']['reason_class']['const'] == 'VALUATION_BURDENSOME')
    reduced, _ = compact.split_branch(branch)
    output = synthetic_shape_probe(reduced)
    output['technical_assessment'] = dict(state='MIXED', evidence_refs=[technical_ref],
        reason='최근 지지는 다른 무효화 조건을 가지므로 기존 구조를 대체하지 않습니다.')
    output['economic_reason'] = '실적 회복과 현재 가격의 기대 부담을 함께 비교합니다.'
    if 'personal_holder_context' in semantic:
        output['personal_holder_review'] = reviewed_output(semantic['personal_holder_context'], action)
    return dict(new_buyer_shadow=output)


def test_new_compact_request_delivers_owned_comparisons_without_mutating_sources():
    args, frame = request_inputs()
    before = deepcopy((args, frame))
    request = owner.build_request(**args, step2_quality=True, compact_wire=True)
    payload = owner.provider_payload(request, expected_request_sha256=request['request_sha256'])
    semantic = owner.semantic_input(request)
    assert payload['input'][MARKER] == VERSION
    assert payload['input']['entry_structure_comparison']['selected_candidate_id'] == 'older'
    assert [r['candidate_id'] for r in payload['input']['entry_structure_comparison']['candidates']] == ['older', 'newer']
    private = payload['input']['personal_holder_context']
    assert private['stock_bar_context_version'] == BAR_VERSION
    assert private['holder_comparison_version'] == COMPARISON_VERSION
    assert private['stock_reference']['bar_context']['bar_state'] == 'IN_PROGRESS'
    assert private['stock_reference']['bar_context']['completed_session'] is None
    assert semantic['personal_holder_context']['projection'] == args['personal_holder_context']['projection']
    wire = wire_choice(request)
    verdict, expanded, proof = owner.evaluate_wire_output(wire, request,
        expected_request_sha256=request['request_sha256'])
    assert verdict['status'] == 'PASS', verdict
    assert expanded['new_buyer_shadow']['timing_context'] == semantic['timing_context']
    assert proof['wire_output_sha256'] == digest(wire)
    assert (args, frame) == before


def test_eligible_alternative_refs_do_not_reselect_or_change_the_original_scenario():
    args, _ = request_inputs(with_holder=False)
    original = deepcopy(args['v1_request']['subject'])
    request = owner.build_request(**args, step2_quality=True, compact_wire=True)
    payload = owner.provider_payload(request, expected_request_sha256=request['request_sha256'])
    semantic = owner.semantic_input(request)
    refs = contract.technical_refs(semantic)
    assert 'canonical:chart:support:newer' in refs
    assert 'canonical:chart:support:denied' not in refs
    assert semantic['selected_entry_scenario'] == original['selected_entry_scenario']
    assert semantic['timing_context']['selected'] == original['selected_tactical_candidate']
    assert payload['input']['selected_entry_scenario']['current_target'] == 120
    assert payload['input']['selected_entry_scenario']['invalidation'] == 85
    wire = wire_choice(request)
    assert owner.validate_result(wire, request, expected_request_sha256=request['request_sha256'])['status'] == 'PASS'
    rejected = wire_choice(request, technical_ref='canonical:chart:support:denied')
    assert owner.validate_result(rejected, request, expected_request_sha256=request['request_sha256'])['status'] == 'FAIL'
    injected = deepcopy(wire)
    injected['new_buyer_shadow']['timing_context'] = dict(semantic['timing_context'], selected='newer')
    assert owner.validate_result(injected, request, expected_request_sha256=request['request_sha256'])['status'] == 'FAIL'
    assert args['v1_request']['subject'] == original


def test_unmarked_holder_and_request_keep_legacy_schema_and_repeatable_readback():
    args, _ = request_inputs()
    private_before = deepcopy(args['personal_holder_context'])
    request = owner.build_request(**args, compact_wire=True)
    frozen = json.dumps(request, sort_keys=True)
    first = owner.provider_payload(request, expected_request_sha256=request['request_sha256'])
    semantic = owner.semantic_input(request)
    assert MARKER not in semantic and 'entry_structure_comparison' not in semantic
    private = semantic['personal_holder_context']
    assert 'stock_bar_context_version' not in private and 'holder_comparison_version' not in private
    assert 'bar_context' not in private['stock_reference']
    assert validate_context(private) == private
    assert private['projection'] == private_before['projection']
    # Legacy technical refs contain the frozen selected structure, not alternatives.
    wire = wire_choice(request, technical_ref='canonical:chart:support:older')
    assert owner.validate_result(wire, request, expected_request_sha256=request['request_sha256'])['status'] == 'PASS'
    assert owner.provider_payload(request, expected_request_sha256=request['request_sha256']) == first
    assert json.dumps(request, sort_keys=True) == frozen


def test_private_reduce_can_coexist_with_business_hold_without_invented_positions(monkeypatch):
    from app.services import monitoring_summary
    from app.services.exact_research_holder import project_holder

    args, frame = request_inputs()
    request = owner.build_request(**args, step2_quality=True, compact_wire=True)
    wire = wire_choice(request, action='REDUCE')
    verdict, expanded, _ = owner.evaluate_wire_output(wire, request,
        expected_request_sha256=request['request_sha256'])
    assert verdict['status'] == 'PASS', verdict
    semantic = owner.semantic_input(request)
    private = semantic['personal_holder_context']
    assert private['projection']['context']['future_scenarios'] == []
    assert expanded['new_buyer_shadow']['personal_holder_review']['future_scenario_reviews'] == []
    assert private['projection']['context']['user_inputs'] == {'available_cash': {'status': 'UNKNOWN'}}
    monkeypatch.setattr(monitoring_summary, 'accepted_stock_summary', lambda *a: dict(
        holder='HOLD', economic='WAIT', technical='MIXED', action_class='WAIT', action='재평가 조건 확인'))
    plan = SimpleNamespace(base=SimpleNamespace(accepted_calibration=SimpleNamespace(
        decision={'holder_reason': '기존 사업 논지는 유지됩니다.'})), b2_result=dict(output=expanded),
        b2_request=request, acceptance_sha256='a' * 64)
    finding = project_holder(frame['holder_context'], frame['stock_reference'],
        packet=SimpleNamespace(ticker=semantic['ticker']), plan=plan,
        entry_context={}, company_text_sha256='b' * 64)
    assert finding['canonical']['holder'] == 'HOLD'
    assert finding['current']['action'] == 'REDUCE'
    assert finding['current']['actual_execution'] == 'ACTUAL_TRADE_PARAMETERS_NOT_SUPPLIED'
    assert finding['chart']['stock_completed_session'] is None
    assert finding['chart']['canonical_completed_session'] == DAY
    assert frame['holder_context']['context']['future_scenarios'] == []


@pytest.mark.parametrize('stage', ['core', 'pass-b'])
def test_capture_delivers_new_financial_guidance_as_an_isolated_prompt_view(tmp_path, stage):
    from app.services.production_monitoring_session import ProductionMonitoringSession

    original = {'EXAMPLE': dict(economic_context=dict(observations=[dict(ref_id='source:profit',
        kind='REPORTED_COMPARISON', observation=dict(metric='operating_income', current_value=12,
            prior_comparable_value=10, currency='USD'))], relationships=[]), valuation_context=None)}
    if stage == 'core':
        del original['EXAMPLE']['valuation_context']
    before = deepcopy(original)
    spec = dict(batch=1, market='us', subjects=['EXAMPLE'])
    session = SimpleNamespace(_verify_native_source=lambda: None, _manual_source_owner=None,
        _core_recovery_specs={}, batch_topology=lambda: [spec], decision_batch_topology=lambda: [spec],
        valuation_context=lambda ticker: None, market='us', requests=tmp_path,
        gen='synthetic-generation', source_gen='synthetic-source', compact_model_input=True)
    schema = dict(type='object', properties=dict(observed=dict(type='boolean')),
                  required=['observed'], additionalProperties=False)
    captured = ProductionMonitoringSession.capture(session, stage, spec, original, schema, 'Original stage prompt.')
    payload = captured['payload']
    assert payload['input']['EXAMPLE'][MARKER] == VERSION
    assert payload['input']['EXAMPLE']['economic_context'] == original['EXAMPLE']['economic_context']
    assert not base.validate_json_schema({'observed': True}, payload['response_schema'])
    assert payload['prompt'].startswith('Original stage prompt.')
    assert captured['payload_sha256'] == digest(payload)
    assert original == before
    assert MARKER not in original['EXAMPLE']


def test_alternative_context_cannot_attach_to_a_different_reference_price():
    args, _ = request_inputs(with_holder=False)
    frozen = args['v1_request']
    frozen['subject']['entry_structure_comparison']['reference_price']['value'] = 116
    frozen['output_schema'] = base.output_schema(frozen['subject'])
    frozen['request_sha256'] = digest({k: v for k, v in frozen.items() if k != 'request_sha256'})
    with pytest.raises(ValueError, match='v2_entry_structure_comparison_binding'):
        owner.build_request(**args, step2_quality=True, compact_wire=True)
