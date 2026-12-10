"""Exact entry contracts and archived receipts; no external model/Source calls."""
import asyncio
from copy import deepcopy
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.jobs import exact_research as exact
from app.services.analysis_topology import INTEGRATED
from app.services.exact_research_source import exact_scope, ExactResearchSourceRefusal
from app.services.exact_research_window import source_window
from app.services.prospective_class_c_owner import completed_clock
from app.services.vnext_execution_profile import SOL_62_HIGH_V1, exact_research_profile
from tests.test_exact_research_runtime import transport
from tests.test_sol62_runtime_policy import plan as new_plan


DECLARED = dict(execution_profile=SOL_62_HIGH_V1.contract, analysis_topology=INTEGRATED)


def frame():
    value = transport(with_holder=True)
    scope = value['request_scope']
    scope.update(max_model_attempts=9, **DECLARED)
    scope['execution_window']['completed_session'] = completed_clock(
        scope['market'], datetime.fromisoformat(scope['analysis_as_of']))['target']
    return value


def test_explicit_new_scope_and_window_preserve_old_serialized_contract():
    old = transport()
    old['request_scope']['execution_window']['completed_session'] = completed_clock(
        'us', datetime.fromisoformat(old['request_scope']['analysis_as_of']))['target']
    assert not set(DECLARED) & exact_scope(old).model_dump(mode='json').keys()
    new = frame()
    exact.verify_transport(new, configuration_sha256='c'*64)
    scope = exact_scope(new)
    assert {k: scope.model_dump(mode='json')[k] for k in DECLARED} == DECLARED
    budget = source_window(scope.ends_at, scope.market, now=scope.analysis_as_of,
        maximum_model_attempts=9, **DECLARED)
    assert budget['minimum_model_start_seconds'] == 330
    assert budget['automatic_window_extension'] is False
    assert exact_research_profile(10).model == exact_research_profile(15).model == 'gpt-6.1-sol'


@pytest.mark.parametrize('change', [
    {'analysis_topology': None}, {'execution_profile': None},
    {'execution_profile': 'SOL_61_HIGH_EXECUTION_V2'}, {'max_model_attempts': 15},
])
def test_new_scope_rejects_profile_topology_or_budget_drift(change):
    value = frame()
    value['request_scope'].update(change)
    with pytest.raises(ValueError):
        exact.verify_transport(value, configuration_sha256='c'*64)
    with pytest.raises(ValueError):
        exact_research_profile(9)


def test_normal_exact_entry_carries_declared_policy_and_private_hash_before_source(tmp_path, monkeypatch):
    value = frame()
    calls = []
    monkeypatch.setattr(exact, 'runtime_code_identity', lambda: 'isolated-test-code')
    async def source(**kwargs):
        assert {k: kwargs['transport']['request_scope'][k] for k in DECLARED} == DECLARED
        assert 'holder_context' not in kwargs['transport']
        assert kwargs['transport']['request_scope']['context_sha256'] == value['holder_context']['sha256']
        calls.append('SOURCE_ENTRY')
        raise ExactResearchSourceRefusal('EXACT_RESEARCH_OFFICIAL_IDENTITY_MISSING')
    def model(**kwargs):
        pytest.fail('missing Source cannot create a model adapter')
    result = asyncio.run(exact.run_exact_research(value, policy={}, configuration_sha256='c'*64,
        directory=tmp_path/'common', settings=Settings(_env_file=None), source_factory=source, adapter_factory=model))
    assert calls == ['SOURCE_ENTRY'] and result['status'] == 'PARTIAL'
    assert result['accounting']['model_invocations'] == result['accounting']['financial_http'] == 0


def test_normal_adapter_uses_same_new_plan_binding_and_actual_cap(tmp_path, monkeypatch):
    plan = new_plan(1, 'us')
    seen = {}
    def binding(config):
        assert config.execution_profile == plan.execution_profile
        assert config.analysis_topology == INTEGRATED
        return {'checked': True}
    monkeypatch.setattr(exact, '_local_model_binding', binding)
    monkeypatch.setattr(exact, '_local_model_runtime', lambda _: tmp_path/'runtime')
    monkeypatch.setattr(exact, 'load_adapter', lambda settings, **kw: seen.update(kw) or 'adapter')
    ledger = SimpleNamespace(path=tmp_path/'campaign.jsonl')
    result = exact._adapter(settings=None, child=SimpleNamespace(plan=plan),
        policy={'model_binding': {'path':str(tmp_path/'binding.json'), 'sha256':'a'*64}},
        artifact_root=tmp_path, ledger=ledger)
    assert result == 'adapter' and seen['approved_max_invocations'] == 9
    assert seen['approved_plan_sha256'] == plan.sha256


def test_actual_sol62_full_five_receipts_reuse_exact_proof_reader(tmp_path):
    location = os.environ.get('TM_SOL62_FULL_EVIDENCE')
    if not location:
        pytest.skip('requires the sealed actual FULL archive, not a fabricated substitute')
    original = Path(location)/'trial/stages'
    terminal = json.loads((original/'terminal.json').read_bytes())
    before = (original/'terminal.json').read_bytes()
    first = json.loads((original/'market/request.json').read_bytes())
    if not (original/first['snapshot_ref']).is_file():
        pytest.skip('actual FULL export omits the original large Source snapshot; Mac custody required')
    run_id = terminal['child_binding']['run_id']
    shutil.copytree(original, tmp_path/exact.RUNTIME_RUNS/run_id)
    stages, rendered, _ = exact._proofs(tmp_path, terminal)
    assert list(stages) == ['MARKET', 'BUSINESS_CORE', 'INVESTMENT_DECISION', 'VALIDATE', 'RENDER']
    assert len(rendered['messages']) == 9
    assert terminal['status'] == 'RENDER_VERIFIED_PARTIAL_NO_SEND'
    assert (original/'terminal.json').read_bytes() == before


def test_five_receipt_proofs_with_synthetic_complete_integrated_chain(tmp_path, monkeypatch):
    from tests import test_integrated_readback as cold
    monkeypatch.setattr(cold, 'SOL_HIGH_V2', SOL_62_HIGH_V1)
    write = cold._write
    def exact_fixture_count(path, value):
        if isinstance(value, dict) and value.get('stage') == 'VALIDATE' and 'output' in value:
            value['output']['message_count'] = 2
        return write(path, value)
    monkeypatch.setattr(cold, '_write', exact_fixture_count)
    cycle, plan, journal, ticker = cold.cold_fixture(monkeypatch, tmp_path/'fixture')
    root = tmp_path/'proofs'
    target = root/exact.RUNTIME_RUNS/plan.cohort.run_id
    shutil.copytree(cycle, target)
    terminal = json.loads((target/'terminal.json').read_bytes())
    stages, rendered, _ = exact._proofs(root, terminal)
    assert list(stages) == ['MARKET','BUSINESS_CORE','INVESTMENT_DECISION','VALIDATE','RENDER']
    assert len(rendered['messages']) == 2
