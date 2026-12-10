"""Compare logical contents without reporting derived views as model calls."""
import json

import pytest

from tests.test_quality_comparison_report import roots, stage, terminal, save, compare, rows_for, tree_hashes


def test_integrated_views_compare_to_legacy_with_actual_stage_provenance(tmp_path):
    old, new, output = roots(tmp_path)
    for root in (old, new):
        terminal(root)
    original = json.loads((new/'terminal.json').read_bytes())
    original['child_binding']['analysis_topology'] = 'INTEGRATED_ANALYSIS_V1'
    save(new, 'terminal.json', original)
    core = {'claims': [{'value': 'Margin recovery observed; persistence uncertain'}]}
    classification = {'tier': 'B', 'reason': 'Recovery needs a further quarter.'}
    company = {'overall': 'BUY', 'new_action': 'WAIT'}
    result = dict(status='PASS', execution_origin='INTEGRATED_ANALYSIS_V1',
        output={'economic': 'WAIT', 'holder': 'REVIEW'}, request_sha256='derived', output_sha256='output')
    stage(old, 'core', [dict(batch=1, subjects=['006400'], output={'cores': {'006400': core}})])
    stage(old, 'a', [dict(batch=1, subjects=['006400'], output={'classifications': {'006400': classification}})])
    stage(old, 'b', [dict(batch=1, subjects=['006400'], output={'decisions': {'006400': company}})])
    stage(old, 'b2', {'006400': {'result': result}})
    stage(new, 'business_core', [], derived_views={'006400': {'core': core, 'classification': classification}},
        actual_model_stage='BUSINESS_CORE', separate_classification_model_calls=0)
    stage(new, 'investment_decision', {'006400': {'result': result}},
        derived_company_decisions={'006400': company}, actual_model_stage='INVESTMENT_DECISION',
        separate_b2_model_calls=0)
    save(new, 'investment_decision/006400/accepted.json', result)
    before = (tree_hashes(old), tree_hashes(new))
    report = compare(tmp_path, old, new, output)
    for name in ('core', 'a', 'b', 'b2'):
        row, = rows_for(report, '006400', name)
        assert row['state'] == 'UNCHANGED'
        assert row['candidate_provenance']['derived_view'] is True
        assert row['candidate_provenance']['separate_model_call'] is False
    obs = report['observations']['candidate']
    assert tuple(obs['stage_statuses']) == ('market', 'business_core', 'investment_decision', 'validate', 'render')
    assert obs['logical_views_are_separate_model_calls'] is False
    assert report['quality_status'] == 'HUMAN_REVIEW_PENDING'
    assert (tree_hashes(old), tree_hashes(new)) == before


def test_integrated_artifact_directory_cannot_mix_fake_old_stage_success(tmp_path):
    old, new, output = roots(tmp_path)
    terminal(old)
    terminal(new)
    stage(new, 'business_core', [], derived_views={})
    stage(new, 'a', [])
    with pytest.raises(ValueError, match='mixed_model_topology_artifacts'):
        compare(tmp_path, old, new, output)
