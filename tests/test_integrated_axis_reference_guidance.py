"""Fresh generation guidance and the preserved Sol 6.2 reference failure.

The correction below is an in-memory regression fixture, never a repair of a
recorded response.  No provider/model calls or new acceptance rules are used.
"""
from copy import deepcopy
import json
import os
from pathlib import Path
import socket
import sqlite3

from jsonschema import Draft202012Validator
import pytest

from app.services import integrated_decision_guidance as guidance
from app.services import integrated_investment_decision as integrated
from app.services.kr_forward_valuation_context import calibration_context, validate_output
from app.services.unified_snapshot_contract import digest
from tests.test_integrated_investment_decision import decision_fixture
from tests.test_kr_forward_valuation_integration import output as synthetic_output, view


@pytest.fixture(autouse=True)
def no_external_work(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('quality regression forbids network and operating databases')
    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.setattr(sqlite3, 'connect', denied)


def preserved():
    # Real private analysis stays outside version control.  A missing explicit
    # fixture is reported as a skip, never confused with a completed replay.
    path = os.environ.get('TM_AXIS_REJECTION_FIXTURE')
    if not path:
        pytest.skip('private preserved evidence requires TM_AXIS_REJECTION_FIXTURE')
    return json.loads(Path(path).read_text())


@pytest.mark.parametrize('metric', ['현재가 fPER', 'EPS'])
def test_fictional_axis_reference_omission_remains_rejected(metric):
    context = calibration_context(view())
    output = synthetic_output(context)
    key = 'CURRENT_FY1_FPER' if metric == '현재가 fPER' else 'FY1_EPS'
    own_ref = next(row['fact_ref'] for row in context['metric_states'] if row['metric'] == key)
    output['new_buyer_axis']['new_buyer_reason'] = metric + '의 의미를 제공된 이익과 현금 근거로 검토한다.'
    output['new_buyer_axis']['new_buyer_valuation_refs'] = []
    original = deepcopy(output)
    with pytest.raises(ValueError, match='^kr_valuation_reason_requires_axis_ref$'):
        validate_output(output, context)
    corrected = deepcopy(output)
    corrected['new_buyer_axis']['new_buyer_valuation_refs'] = [own_ref]
    assert validate_output(corrected, context)['status'] == 'PASS'
    assert output == original


def without_descriptions(value):
    if isinstance(value, dict):
        return {key: without_descriptions(item) for key, item in value.items()
                if key != 'description'}
    if isinstance(value, list):
        return [without_descriptions(item) for item in value]
    return value


def test_actual_rejection_is_reproduced_and_same_axis_fixture_only_can_pass():
    fixture = preserved()
    original = fixture['original_decision']
    original_hash = digest(original)
    assert original_hash == fixture['original_decision_sha256']
    expected = fixture['correction_fixture_only']['expected_original_error']
    assert fixture['recorded_validation']['rejected']['000660']['errors'] == [expected]
    assert original['new_buyer_axis']['new_buyer_valuation_refs'] == []
    correct_ref = fixture['correction_fixture_only']['ref']
    assert correct_ref in original['holder_axis']['holder_valuation_refs']
    # Provider shape allowed an empty list; semantic use requires an own-axis
    # reference.  The successful Holder selection cannot satisfy NewBuyer.
    ref_schema = fixture['original_axis_ref_schema']
    Draft202012Validator(ref_schema).validate([])
    with pytest.raises(ValueError, match='^' + expected + '$'):
        validate_output(original, fixture['valuation_context'])
    corrected = deepcopy(original)
    corrected['new_buyer_axis']['new_buyer_valuation_refs'] = [correct_ref]
    Draft202012Validator(ref_schema).validate([correct_ref])
    receipt = validate_output(corrected, fixture['valuation_context'])
    assert receipt['status'] == 'PASS'
    assert receipt['selected_refs']['new_buyer'] == [correct_ref]
    assert receipt['business_capabilities_modified'] is False
    assert receipt['overall_direction_use'] is False
    # This proves exactly the reference defect, not a new model or full-run PASS.
    corrected['new_buyer_axis']['new_buyer_valuation_refs'] = []
    assert corrected == original and digest(original) == original_hash
    assert preserved()['original_decision'] == original


@pytest.mark.parametrize('metric', ['PER', 'PBR', 'EPS', '현재가 fPER'])
def test_each_metric_needs_its_own_eligible_axis_reference(metric):
    fixture = preserved()
    output = deepcopy(fixture['original_decision'])
    axis = output['new_buyer_axis']
    axis['new_buyer_reason'] = metric + '의 의미를 제공된 이익과 현금 근거에 한정해 검토한다.'
    mapping = {'PER': 'PER', 'PBR': 'PBR', 'EPS': 'FY1_EPS',
               '현재가 fPER': 'CURRENT_FY1_FPER'}
    matching_ref = next(row['fact_ref'] for row in fixture['valuation_context']['metric_states']
                        if row['metric'] == mapping[metric])
    # Even a valid, differently typed reference is insufficient for this reason.
    wrong_ref = next(row['fact_ref'] for row in fixture['valuation_context']['metric_states']
                     if row['fact_ref'] and row['fact_ref'] != matching_ref)
    axis['new_buyer_valuation_refs'] = [wrong_ref]
    with pytest.raises(ValueError, match='^kr_valuation_reason_requires_axis_ref$'):
        validate_output(output, fixture['valuation_context'])
    axis['new_buyer_valuation_refs'] = [matching_ref]
    assert validate_output(output, fixture['valuation_context'])['status'] == 'PASS'


def test_guidance_describes_own_axis_refs_without_changing_schema_or_enums():
    def axis(name):
        return {'type': 'object', 'properties': {
            name + '_reason': {'type': 'string', 'maxLength': 500},
            name + '_valuation_refs': {'type': 'array', 'minItems': 0, 'maxItems': 4,
                                      'items': {'type': 'string', 'enum': ['owned:PER', 'owned:PBR']}}}}
    schema = {'properties': {
        'decision': {'properties': {
            'new_buyer_axis': {'anyOf': [axis('new_buyer')]},
            'holder_axis': {'anyOf': [axis('holder')]}}},
        'new_buyer_shadow': {'anyOf': [{'properties': {
            'economic_reason': {'type': 'string'},
            'valuation_context': {'anyOf': [{'properties': {
                'valuation_evidence_refs': {'type': 'array', 'items': {'enum': ['owned:PER']}}}}]},
            'technical_assessment': {'anyOf': [{'properties': {
                'reason': {'type': 'string'},
                'state': {'enum': ['SUPPORTIVE', 'MIXED', 'WEAK']},
                'change': {'enum': ['IMPROVING', 'DETERIORATING', 'UNCHANGED']}}}]}}}]}}}
    before = deepcopy(schema)
    annotated = guidance.with_reason_descriptions(schema)
    assert schema == before
    assert without_descriptions(annotated) == without_descriptions(before)
    for name in ('new_buyer', 'holder'):
        props = annotated['properties']['decision']['properties'][name + '_axis']['anyOf'][0]['properties']
        assert guidance.AXIS_VALUATION_REFS in props[name + '_reason']['description']
        assert guidance.AXIS_VALUATION_REFS in props[name + '_valuation_refs']['description']
    shadow = annotated['properties']['new_buyer_shadow']['anyOf'][0]['properties']
    assert guidance.NATIVE_INTERPRETATION in shadow['technical_assessment']['anyOf'][0]['properties']['reason']['description']
    assert guidance.SHADOW_VALUATION_REFS in shadow['valuation_context']['anyOf'][0]['properties']['valuation_evidence_refs']['description']


def test_fresh_guidance_keeps_export_only_market_out_of_company_input(monkeypatch):
    session, ticker = decision_fixture(monkeypatch)
    first = integrated.build(session, ticker)
    session.projected = {'us': {'context': {
        'export_only': True, 'stock_feedback': False,
        'macro_context': {'market:dated-rate:fictional': {
            'observation_date': '2026-02-09', 'publication_state': 'LATEST_PUBLISHED',
            'scope': 'DATED_FINANCIAL_CONDITIONS_NOT_SESSION_DIRECTION',
            'values': {'level': {'value': 3.5, 'unit': 'percent'}}}}}}}
    session.markets = {'us': {'market': 'US', 'regime': 'BROAD_RISK_ON'}}
    second = integrated.build(session, ticker)
    # No current contract authorizes importing the export-only market judgment.
    # An audit-only context block would not establish actual economic usage.
    assert second['context'] == first['context']
    assert 'market:dated-rate:fictional' not in json.dumps(second['context'])
    assert guidance.AXIS_VALUATION_REFS in second['prompt']
    assert guidance.NATIVE_INTERPRETATION in second['prompt']
    raw = integrated._schema_sample(second['schema'])
    result = integrated.accept(session, ticker, raw, second)
    assert integrated.verify_derivation(raw, second, result)['status'] == 'PASS'
