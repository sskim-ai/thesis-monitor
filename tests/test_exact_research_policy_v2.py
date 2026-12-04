"""New exact-research authority through real Source owners, without model I/O."""
import asyncio
from datetime import datetime
from pathlib import Path
import socket
import sqlite3

import pytest

from app.services import model_timeout_retry as retry, prospective_class_c_owner as registration
from app.services.model_execution_plan import compile_model_plan
from app.services.production_model_profile import SolHighCallBudget, SolHighWirePolicy
from app.services.production_model_transport import OfficialProductionModelTransport
from app.services.unified_snapshot_contract import digest
from app.services.vnext_execution_profile import SOL_HIGH_V1, SOL_HIGH_V2
from tests import exact_research_fixture
from tests.test_exact_research_runtime import transport
from tests.test_exact_research_source import CAPS


def test_exact_max15_source_owner_plan_and_ledger_reject_old_wire_profile(tmp_path, monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('no provider, model process or database may be contacted')

    for owner, name in ((socket.socket, 'connect'), (socket.socket, 'connect_ex'),
                        (sqlite3, 'connect'), (asyncio, 'create_subprocess_exec')):
        monkeypatch.setattr(owner, name, denied)

    # The existing Source fixture is frozen to the old policy. Parameterize its
    # configuration boundary only; Source owners, admission, cohort, plan and
    # both journals below remain the real implementation.
    monkeypatch.setattr(exact_research_fixture, 'ALL_MODEL_STAGE_ONE_RETRY_V1',
                        retry.ALL_MODEL_STAGE_TWO_RETRY_V2)
    monkeypatch.setattr(exact_research_fixture, 'roster_model_ceiling',
        lambda subjects: retry.roster_model_ceiling(subjects,
            retry_policy=retry.ALL_MODEL_STAGE_TWO_RETRY_V2))
    monkeypatch.setattr(exact_research_fixture, 'compile_model_plan',
        lambda cohort, **kwargs: compile_model_plan(cohort, execution_profile=SOL_HIGH_V2.contract, **kwargs))
    frame = transport('us', 'XACT')
    scope = frame['request_scope']
    scope.update(max_model_attempts=15, provider_caps=CAPS, max_http=sum(CAPS.values()),
                 kiwoom_lane_start_sequence=0)
    cutoff = datetime.fromisoformat(scope['analysis_as_of'])
    scope['execution_window']['completed_session'] = registration.completed_clock('us', cutoff)['target']
    child, proof, ledger, cleanup = exact_research_fixture.admitted_exact_child(
        tmp_path / 'source', 'us', 'XACT', cutoff=cutoff, transport=frame)
    try:
        child.verify()
        original_source = digest(child.owner.source('us'))
        assert not child.include_summary
        assert proof['research_scope']['scope']['max_model_attempts'] == 15
        assert child.plan.to_dict()['contract'] == 'dynamic-cohort-model-execution-plan-v2'
        assert child.plan.execution_profile == SOL_HIGH_V2.contract
        assert len(child.plan.slots) == 5
        assert {s.execution_profile for s in child.plan.slots} == {SOL_HIGH_V2.contract}
        assert ledger.identity['max_models'] == 15
        assert ledger.identity['b2_retry_policy'] == retry.ALL_MODEL_STAGE_TWO_RETRY_V2
        ledger.bind_model_plan(child)
        binding = ledger.state()['models']['us']['b2_retry_binding']
        assert binding['maximum'] == 15 and binding['base_slots'] == 5
        model_root = tmp_path / 'runtime'
        budget = SolHighCallBudget(plan=child.plan, approved_max_invocations=15,
            approved_plan_sha256=child.plan.sha256, run_ledger=ledger,
            b2_retry_policy=retry.ALL_MODEL_STAGE_TWO_RETRY_V2,
            journal_path=model_root / 'invocation-ledger' / child.plan.cohort.run_id / 'events.jsonl')
        wire = SolHighWirePolicy.for_profile(SOL_HIGH_V2)
        wire.validate()
        assert (wire.timeout_seconds, wire.max_calls, wire.retries) == (300, 1, 0)
        ledger_before = Path(ledger.path).read_bytes()
        journal_before = budget.journal.path.read_bytes()
        with pytest.raises(ValueError, match='production_model_execution_profile_plan_mismatch'):
            OfficialProductionModelTransport(binding={}, runtime_root=model_root,
                execution_profile=SOL_HIGH_V1, call_budget=budget, cohort_source_owner=child.owner)
        with pytest.raises(ValueError, match='model_retry_execution_profile_mismatch'):
            retry.b2_retry_binding(child.plan, retry.ALL_MODEL_STAGE_ONE_RETRY_V1)
        assert Path(ledger.path).read_bytes() == ledger_before
        assert budget.journal.path.read_bytes() == journal_before
        assert digest(child.owner.source('us')) == original_source
        assert budget.physical_calls == ledger.state()['model_total'] == 0
        assert ledger.state()['http_total'] == 0
    finally:
        cleanup()
