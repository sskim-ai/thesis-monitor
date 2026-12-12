"""Fresh integrated choices must not inherit a template's selected status.

The retained fixture contains only owned comparison/scenario projections, never
execution authority.  No accepted response is repaired or reaccepted here.
"""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from app.services import integrated_decision_guidance as guidance
from app.services import integrated_investment_decision as integrated
from app.services.entry_structure_comparison import GUIDANCE as FROZEN_GUIDANCE
from app.services.integrated_tactical_comparison import project_unselected_comparison
from tests.test_c58_native_model_delivery import b2_with_native, bound_b_input, native_case
from tests.test_integrated_investment_decision import decision_fixture


CASES = json.loads((Path(__file__).parent / 'fixtures' /
                   'f05_retained_tactical_comparisons.json').read_text())['cases']


def resolve(value, pointer):
    for key in pointer.lstrip('/').split('/'):
        value = value[int(key)] if isinstance(value, list) else value[key]
    return value


def without_descriptions(value):
    if isinstance(value, dict):
        return {key: without_descriptions(row) for key, row in value.items() if key != 'description'}
    if isinstance(value, list):
        return [without_descriptions(row) for row in value]
    return value


@pytest.mark.parametrize('case', CASES, ids=lambda case: case['ticker'])
def test_retained_candidates_repoint_to_their_own_unselected_option(case):
    original = deepcopy(case['input'])
    fresh = deepcopy(original)
    project_unselected_comparison(fresh)
    assert case['input'] == original
    assert fresh['tactical_options'] == original['tactical_options']
    comparison = fresh['entry_structure_comparison']
    assert comparison['scope'] == 'UNSELECTED_INTEGRATED_ENTRY_ALTERNATIVES'
    assert not {'selected_candidate_id', 'selection_reason', 'selection_basis'} & comparison.keys()
    assert comparison['excluded_candidates'] == original['entry_structure_comparison']['excluded_candidates']
    before_candidates = original['entry_structure_comparison']['candidates']
    assert [row['candidate_id'] for row in comparison['candidates']] == [
        row['candidate_id'] for row in before_candidates]
    resolved = 0
    for before, after in zip(before_candidates, comparison['candidates']):
        # Every scenario number, anchor, basis, role, ref and timestamp survives.
        assert {key: row for key, row in before.items() if key not in {'selection', 'scenario_path'}} == {
            key: row for key, row in after.items() if key != 'scenario_path'}
        if 'scenario_path' in after:
            scenario = resolve(fresh, after['scenario_path'])
            assert scenario['candidate_id'] == after['candidate_id']
            assert scenario['evidence_ref'] in after['evidence_refs']
            assert scenario['low'] == after['low'] and scenario['high'] == after['high']
            resolved += 1
        if 'price_context_path' in after:
            assert resolve(fresh, after['price_context_path']) == comparison['reference_price']
    assert resolved == 1


def test_missing_matching_scenario_is_not_replaced_with_another_candidate():
    fresh = deepcopy(CASES[0]['input'])
    before_options = deepcopy(fresh['tactical_options'])
    missing = fresh['entry_structure_comparison']['candidates'][0]
    missing['candidate_id'] = 'no-matching-owned-option'
    project_unselected_comparison(fresh)
    assert 'scenario_path' not in missing and 'scenario' not in missing
    assert missing['scenario_state'] == 'NOT_SUPPLIED_WITH_THIS_ELIGIBLE_CANDIDATE'
    assert fresh['tactical_options'] == before_options


def test_legacy_b2_prompt_is_only_rescoped_inside_the_integrated_builder():
    old_prompt = 'Existing unrelated axis rule.\n' + FROZEN_GUIDANCE
    fresh = integrated._integrated_prompt(old_prompt)
    assert FROZEN_GUIDANCE not in fresh
    assert 'Existing unrelated axis rule.' in fresh
    assert old_prompt.endswith(FROZEN_GUIDANCE)
    assert 'Pass B selection is fixed' in FROZEN_GUIDANCE


def test_combined_request_uses_existing_reason_without_new_output_constraints(monkeypatch):
    session, ticker = decision_fixture(monkeypatch)
    request = integrated.build(session, ticker)
    assert guidance.TACTICAL_REASON in request['prompt']
    assert FROZEN_GUIDANCE not in request['prompt']
    schema = request['schema']
    before = deepcopy(schema)
    annotated = guidance.with_reason_descriptions(schema)
    assert schema == before
    assert without_descriptions(annotated) == without_descriptions(before)
    for branch in annotated['properties']['new_buyer_shadow']['anyOf']:
        technical = branch['properties'].get('technical_assessment')
        if technical is None:
            continue
        for shape in technical.get('anyOf', [technical]):
            reason = shape['properties']['reason']
            if reason.get('type') == 'string':
                assert guidance.TACTICAL_REASON in reason['description']
            else:
                assert reason['const'] == '활용 가능한 원본 지표가 없어 기술 해석을 보류합니다.'
    # The existing shape/semantics still accept an ordinary same-response view.
    raw = integrated._schema_sample(schema)
    result = integrated.accept(session, ticker, raw, request)
    assert integrated.verify_derivation(raw, request, result)['status'] == 'PASS'


def test_existing_technical_reason_gets_choice_guidance_without_schema_growth():
    context, _, _ = bound_b_input(native_case('kr'))
    frozen = b2_with_native(context)
    before = deepcopy(frozen)
    schema = {'properties': {'decision': {'properties': {}},
        'new_buyer_shadow': deepcopy(frozen['output_schema'])}}
    annotated = guidance.with_reason_descriptions(schema)
    assert frozen == before
    assert without_descriptions(annotated) == without_descriptions(schema)
    for branch in annotated['properties']['new_buyer_shadow']['anyOf']:
        technical = branch['properties']['technical_assessment']
        for shape in technical.get('anyOf', [technical]):
            assert guidance.TACTICAL_REASON in shape['properties']['reason']['description']
