"""The common V7 selector keeps exact single-company research summary-free."""
from types import SimpleNamespace

import pytest

from app.services.analysis_topology import INTEGRATED
from app.services.model_execution_plan import FrozenCohort
from app.services.vnext_execution_profile import SOL_62_HIGH_V1
from tests.test_core_singleton_plan import plan_for


@pytest.mark.parametrize('independent', [False, True])
def test_common_preparation_preserves_exact_single_summary_scope(tmp_path, monkeypatch, independent):
    from app.services import selected_source_preparation as preparation
    from app.services import canonical_source_inputs, canonical_source_composition, scoped_monitoring_research
    from app.services.exact_research_admission import PURPOSE
    from app.services.monitoring_summary import REGULAR_ACTION_SUMMARY_V7

    cohort = plan_for(1, 'us').cohort
    owner = SimpleNamespace(close=lambda: None)
    stock_inputs = {ticker: {'fresh_financial_binding': {'financial_inputs': {},
        'technical_inputs': {'local_seed': {}}}} for ticker in cohort.market_subjects['us']}
    monkeypatch.setattr(canonical_source_inputs, 'build_source_replay_inputs',
                        lambda *a, **k: {'stock_inputs': stock_inputs})
    monkeypatch.setattr(canonical_source_composition, 'compose_source_owners',
                        lambda **k: {'packets': {'us': {'stocks': {}}}})
    monkeypatch.setattr(preparation, 'coverage_and_forward',
                        lambda **k: ({'contexts': {}, 'coverage': {}, 'census': {}}, {}))
    monkeypatch.setattr(scoped_monitoring_research, 'prepare_scoped_research_source',
                        lambda **k: ({}, owner, cohort))
    monkeypatch.setattr(scoped_monitoring_research, 'prepare_exact_research_source',
                        lambda **k: ({}, owner, cohort))
    monkeypatch.setattr(FrozenCohort, 'verify_source_owner', lambda self, supplied:
                        None if supplied is owner else pytest.fail('wrong fixture owner'))
    frozen = {'selected_market': 'us', 'generation_id': 'fixture-source'}
    if independent:
        frozen['execution_purpose'] = PURPOSE
    child, _ = preparation.prepare_child(root=tmp_path, frozen=frozen, outcome={}, policy=None,
        registration_owner=owner, enabled=True, batch_local_dependencies=True,
        core_timeout_retry_mode='SPLIT_SINGLETON_V2', execution_profile=SOL_62_HIGH_V1.contract,
        analysis_topology=INTEGRATED)
    assert child.include_summary is not independent
    assert child.summary_presentation_version == (None if independent else REGULAR_ACTION_SUMMARY_V7)
