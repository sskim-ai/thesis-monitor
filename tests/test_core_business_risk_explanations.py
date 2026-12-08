"""The materiality owner is independent of DB/runtime/provider dependencies."""
from copy import deepcopy

import pytest

from app.services.core_business_risk_explanations import (
    bounded_business_assessment_error, selected_adverse_materiality, validate_business_assessment,
)


def context(active=True):
    observed = {'risk': {'source_ref': 'parent'}, 'other': {'source_ref': 'other-parent'}}
    adverse = {'risk': 'ACTIVE_MATERIAL_RISK' if active else 'CONTEXT_ONLY'}
    allowed = {'parent', 'profit', 'sales', 'cost', 'cash', 'capex', 'balance', 'other-parent'}
    classes = {ref: 'REPORTED_RESULT' for ref in allowed}
    level = 'CURRENT_MATERIAL' if active else 'ORDINARY_BURDEN'
    assessment = {'facets': [{'facet': 'PROFIT_ENGINE', 'reason': '실적이 줄었다.', 'evidence_refs': ['profit']}],
        'risk_materiality': [
            {'observation_id': 'risk', 'assessment': level, 'reason': '수익력 부담이 있다.',
             'evidence_refs': ['parent', 'profit', 'sales', 'cost']},
            {'observation_id': 'risk', 'assessment': level, 'reason': '현금과 투자 부담도 점검한다.',
             'evidence_refs': ['parent', 'cash', 'capex', 'balance']},
        ]}
    return assessment, dict(observed=observed, adverse=adverse, allowed=allowed, classes=classes)


def test_distinct_explanations_same_risk_are_preserved_without_mutation():
    a, args = context()
    original = deepcopy(a)
    result = validate_business_assessment(a, **args)
    assert result == original == a
    assert len({r['observation_id'] for r in result['risk_materiality']}) == 1
    assert len(result['risk_materiality']) == 2
    assert len(set().union(*(set(r['evidence_refs']) for r in result['risk_materiality']))) == 7
    result['risk_materiality'][0]['reason'] = '변경'
    assert a == original


def test_exact_repetition_and_reference_order_only_are_projected_once():
    a, args = context()
    row = deepcopy(a['risk_materiality'][0])
    a['risk_materiality'].append(deepcopy(row))
    row['evidence_refs'].reverse()
    a['risk_materiality'].append(row)
    assert validate_business_assessment(a, **args)['risk_materiality'] == a['risk_materiality'][:2]
    assert len(a['risk_materiality']) == 4


@pytest.mark.parametrize('fault,code', [
    ('missing', 'core_business_risk_coverage'), ('extra', 'core_business_risk_coverage'),
    ('parent', 'core_business_risk_parent_or_materiality'), ('level', 'core_business_risk_parent_or_materiality'),
    ('unknown_ref', 'core_business_context_ref'), ('duplicate_ref', 'core_business_context_ref'),
    ('over_limit', 'core_business_context_ref'), ('numeric', 'core_business_reason_needs_qualitative_text'),
    ('duplicate_facet', 'core_business_facet_duplicate_or_unknown'),
])
def test_every_row_remains_subject_to_original_guards(fault, code):
    a, args = context()
    row = a['risk_materiality'][1]
    if fault == 'missing': a['risk_materiality'].clear()
    elif fault == 'extra': row['observation_id'] = 'other'
    elif fault == 'parent': row['evidence_refs'][0] = 'sales'
    elif fault == 'level': row['assessment'] = 'ORDINARY_BURDEN'
    elif fault == 'unknown_ref': row['evidence_refs'][1] = 'foreign'
    elif fault == 'duplicate_ref': row['evidence_refs'][1] = 'parent'
    elif fault == 'over_limit': row['evidence_refs'].append('profit')
    elif fault == 'numeric': row['reason'] = '임의 수치 123원이다.'
    elif fault == 'duplicate_facet': a['facets'].append(deepcopy(a['facets'][0]))
    with pytest.raises(ValueError, match=code):
        validate_business_assessment(a, **args)


def test_conflicting_ordinary_and_unresolved_is_not_last_wins():
    a, args = context(False)
    a['risk_materiality'][1]['assessment'] = 'UNRESOLVED'
    with pytest.raises(ValueError, match='core_business_risk_assessment_conflict'):
        validate_business_assessment(a, **args)


def test_management_only_mitigation_is_still_rejected_on_second_row():
    a, args = context(False)
    for ref in ('cash', 'capex', 'balance'):
        args['classes'][ref] = 'MANAGEMENT_OUTLOOK_OR_ESTIMATE'
    with pytest.raises(ValueError, match='management_only_risk_mitigation'):
        validate_business_assessment(a, **args)


def test_overlapping_claim_materiality_conflict_is_rejected():
    rows = [dict(effect='ADVERSE', observation_ids=['risk'], materiality='CONTEXT_ONLY'),
            dict(effect='ADVERSE', observation_ids=['risk'], materiality='ACTIVE_MATERIAL_RISK')]
    with pytest.raises(ValueError, match='core_business_risk_claim_materiality_conflict'):
        selected_adverse_materiality(rows, {'ADVERSE'})
    rows[1]['materiality'] = 'CONTEXT_ONLY'
    assert selected_adverse_materiality(rows, {'ADVERSE'}) == {'risk': 'CONTEXT_ONLY'}


def test_diagnostic_only_exports_fixed_error_code():
    err = ValueError('wrapper')
    err.__cause__ = ValueError('core_business_risk_coverage')
    assert bounded_business_assessment_error(err) == 'core_business_risk_coverage'
    err.__cause__ = ValueError('private arbitrary reason')
    assert bounded_business_assessment_error(err) is None


def test_diagnostic_cycle_is_bounded():
    err = ValueError('wrapper')
    err.__cause__ = err
    assert bounded_business_assessment_error(err) is None
