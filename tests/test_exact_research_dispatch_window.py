"""An exact request cannot spend the next slot after its model window closes."""

import asyncio

import pytest

from app.services import research_no_send_run as research
from app.services.exact_research_window import ExactResearchModelWindowInsufficient
from app.services.model_invocation_journal import read_invocation_journal
from app.services.unified_run_artifacts import sha256_bytes
from app.services.vnext_execution_profile import SOL_HIGH_V1
from tests import test_c22bf_timeout as worker_fixture
from tests.test_c22bf_timeout import no_external_io
from tests.test_c41_combined_retry import payload_for
from tests.test_c59_all_stage_retry import admitted


@pytest.mark.parametrize('exact_request', [True, False], ids=['exact', 'regular_unchanged'])
def test_success_then_insufficient_next_window_charges_only_dispatched_calls(
        tmp_path, monkeypatch, exact_request):
    plan, budget, runtime = admitted(tmp_path, 'us', ('AAA',), batch_local=True)
    physical = []
    model = worker_fixture.transport(tmp_path, monkeypatch, budget, runtime,
                                     iter((b'{}', b'{}')), physical)
    if exact_request:
        model.exact_research_model_window = True
    workers = []
    factory = model.worker_factory

    async def observed_factory(*args, **kwargs):
        workers.append(kwargs['start_new_session'])
        return await factory(*args, **kwargs)

    model.worker_factory = observed_factory

    async def invoke(slot, seconds):
        row = payload_for(plan, slot)
        scope = budget.bind_stage(slot.stage, row)
        deadline = research._split_stage_deadline(research.stage_deadline(plan, slot.stage), 600)
        loop = asyncio.get_running_loop()
        timer = research._StageTimer(deadline, loop, loop.time() + seconds, deadline['planned_calls'])
        token = research._stage_timer.set(timer)
        try:
            async with timer.timeout:
                result = await model.request(row['payload'], stage=slot.stage, slot_scope=scope,
                    model=SOL_HIGH_V1.model, effort='high', timeout=600)
                budget.record_acceptance(slot.slot_id, payload_sha256=row['payload_sha256'],
                                         output_sha256=sha256_bytes(result))
                assert result == b'{}'
        finally:
            research._stage_timer.reset(token)

    async def exercise():
        market, = (slot for slot in plan.slots if slot.stage == 'MARKET')
        core, = (slot for slot in plan.slots if slot.stage == 'CORE')
        await invoke(market, 900)
        assert budget.accepted == {market.slot_id: sha256_bytes(b'{}')}
        assert model.total == budget.physical_calls == budget.run_ledger.state()['model_total'] == 1
        if exact_request:
            with pytest.raises(ExactResearchModelWindowInsufficient,
                               match='EXACT_RESEARCH_MODEL_WINDOW_INSUFFICIENT'):
                await invoke(core, 629)
            assert core.slot_id not in budget.attempts
            assert core.slot_id not in budget.accepted
        else:
            await invoke(core, 629)
            assert budget.accepted[core.slot_id] == sha256_bytes(b'{}')

    asyncio.run(exercise())
    expected = 1 if exact_request else 2
    journal = read_invocation_journal(budget.journal.path.read_bytes(), budget.journal.identity)
    ledger = budget.run_ledger.state()
    assert len(physical) == len(workers) == model.total == expected
    assert budget.physical_calls == journal['physical_calls'] == ledger['model_total'] == expected
    assert sum(model.counts.values()) == expected
    assert len(list(runtime.glob('*/production-authorization.json'))) == expected
    assert len(list(runtime.glob('*/parent-exit.json'))) == expected
    assert ledger['pending'] is None
    assert ledger['http_total'] == 0
    assert budget.retry_used == journal['retry_used'] == 0
